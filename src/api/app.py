from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api.errors import register_exception_handlers
from api.routes.auth import router as auth_router
from api.routes.dashboard import router as dashboard_router
from api.routes.documents import router as documents_router
from api.routes.impact_reviews import router as impact_reviews_router
from api.routes.legal_acts import router as legal_acts_router
from api.routes.proposals import router as proposals_router
from api.routes.publications import router as publications_router
from api.routes.source_checks import router as source_checks_router
from api.routes.source_checks import run_source_check_job, running_source_check_ids
from config import get_settings
from regulations.domain import CheckStatus
from regulations.infrastructure.legal_import import import_catalog, load_catalog
from regulations.infrastructure.models import LegalActRow, SourceCheckRow
from regulations.infrastructure.repositories import (
    SourceCheckAlreadyRunning,
    SqlRegulationsRepository,
    source_check_connection,
)
from regulations.infrastructure.source_pravo import MOSCOW_TZ, PravoPublicationSource
from regulations.infrastructure.storage import FileArtifactStore

logger = logging.getLogger(__name__)
AUTOMATIC_UPDATE_INTERVAL = timedelta(days=7)
MAX_AUTOMATIC_CHECK_DAYS = 31


def _catalog_path() -> Path:
    return Path(__file__).resolve().parents[1] / "regulations" / "legal_act_catalog.json"


def _synchronize_catalog(engine, artifact_store: FileArtifactStore, *, fetch_sources: bool) -> dict:
    catalog = load_catalog(_catalog_path())
    with Session(engine) as session:
        report = import_catalog(
            session,
            catalog,
            artifact_store,
            fetch_sources=fetch_sources,
        )
    logger.info(
        "Legal catalog sync complete: selected=%s created=%s versions=%s errors=%s",
        report["selected"],
        report["acts_created"],
        report["versions_created"],
        len(report["errors"]),
    )
    return report


def _bootstrap_catalog(engine, artifact_store: FileArtifactStore) -> tuple[list[dict], list[str]]:
    catalog = load_catalog(_catalog_path())
    with Session(engine) as session:
        existing = {
            (act.number, act.adopted_on): (act.official_source_url, act.last_checked_at)
            for act in session.scalars(select(LegalActRow))
        }
        catalog_rows = [
            (
                item,
                existing.get(
                    (
                        item.get("number"),
                        date.fromisoformat(item["adopted_on"])
                        if item.get("adopted_on")
                        else None,
                    )
                ),
            )
            for item in catalog
        ]
        source_ids_to_fetch = [
            item["id"]
            for item, current in catalog_rows
            if item.get("source_url")
            and (current is None or not current[0] or current[1] is None)
        ]
    _synchronize_catalog(engine, artifact_store, fetch_sources=False)
    return catalog, source_ids_to_fetch


def _fetch_initial_catalog_sources(
    engine, artifact_store: FileArtifactStore, catalog: list[dict], act_ids: list[str]
) -> None:
    for act_id in act_ids:
        with Session(engine) as session:
            report = import_catalog(
                session,
                catalog,
                artifact_store,
                act_id=act_id,
                fetch_sources=True,
            )
        logger.info(
            "Initial legal text fetch complete for %s: versions=%s errors=%s",
            act_id,
            report["versions_created"],
            len(report["errors"]),
        )


def _seconds_until_automatic_update(engine) -> float:
    now = datetime.now(UTC)
    with Session(engine) as session:
        latest = session.scalar(
            select(SourceCheckRow)
            .where(SourceCheckRow.source_name == PravoPublicationSource.name)
            .order_by(SourceCheckRow.started_at.desc())
            .limit(1)
        )
        if latest is None:
            return 0
        if latest.status == CheckStatus.RUNNING.value:
            return 60
        if latest.status in {
            CheckStatus.FAILED.value,
            CheckStatus.INCOMPLETE_COVERAGE.value,
        }:
            due_at = (latest.finished_at or latest.started_at) + AUTOMATIC_UPDATE_INTERVAL
        elif latest.coverage_through is not None:
            today = now.astimezone(MOSCOW_TZ).date()
            if latest.coverage_through < today - timedelta(days=1):
                return 0
            due_at = (latest.finished_at or latest.started_at) + AUTOMATIC_UPDATE_INTERVAL
        else:
            due_at = (latest.finished_at or latest.started_at) + AUTOMATIC_UPDATE_INTERVAL
    return max(0, (due_at - now).total_seconds())


def _create_automatic_source_check(engine) -> UUID | None:
    source = PravoPublicationSource()
    today = datetime.now(UTC).astimezone(MOSCOW_TZ).date()
    try:
        with source_check_connection(engine, source.name):
            with Session(engine) as session:
                active = session.scalar(
                    select(SourceCheckRow.id).where(
                        SourceCheckRow.source_name == source.name,
                        SourceCheckRow.status == CheckStatus.RUNNING.value,
                    )
                )
                if active is not None:
                    return None
                last_coverage = SqlRegulationsRepository(session).last_coverage_through(
                    source.name
                )
                if last_coverage and last_coverage >= today - timedelta(days=30):
                    start = last_coverage - timedelta(days=1)
                else:
                    start = today - timedelta(days=6)
                if start > today:
                    start = today - timedelta(days=6)
                through = min(today, start + timedelta(days=MAX_AUTOMATIC_CHECK_DAYS - 1))
                check = SourceCheckRow(
                    id=uuid4(),
                    source_name=source.name,
                    status=CheckStatus.RUNNING.value,
                    started_at=datetime.now(UTC),
                    finished_at=None,
                    publication_count=0,
                    coverage_start=start,
                    coverage_through=None,
                    coverage_state="running",
                    coverage_message="Автоматическая еженедельная проверка официального источника.",
                    requested_from=start,
                    requested_through=through,
                    processed_through=None,
                )
                session.add(check)
                session.commit()
                return check.id
    except (SourceCheckAlreadyRunning, IntegrityError):
        return None


async def _automatic_update_loop(
    engine,
    artifact_store: FileArtifactStore,
    initial_fetch_task: asyncio.Task,
) -> None:
    while True:
        try:
            await initial_fetch_task
            delay = await asyncio.to_thread(_seconds_until_automatic_update, engine)
            if delay:
                await asyncio.sleep(min(delay, 3600))
                continue
            await asyncio.to_thread(
                _synchronize_catalog,
                engine,
                artifact_store,
                fetch_sources=True,
            )
            check_id = await asyncio.to_thread(_create_automatic_source_check, engine)
            if check_id is not None:
                await asyncio.to_thread(
                    run_source_check_job,
                    engine,
                    artifact_store,
                    check_id,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Automatic weekly legal update failed")
            await asyncio.sleep(3600)


def create_app(engine) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.source_check_tasks = set()
        artifact_store = FileArtifactStore(get_settings().data_dir / "artifacts")
        catalog, initial_fetch_ids = await asyncio.to_thread(
            _bootstrap_catalog,
            engine,
            artifact_store,
        )
        initial_fetch_task = asyncio.create_task(
            asyncio.to_thread(
                _fetch_initial_catalog_sources,
                engine,
                artifact_store,
                catalog,
                initial_fetch_ids,
            )
        )
        app.state.source_check_tasks.add(initial_fetch_task)
        initial_fetch_task.add_done_callback(app.state.source_check_tasks.discard)
        for check_id in running_source_check_ids(engine):
            task = asyncio.create_task(
                asyncio.to_thread(run_source_check_job, engine, artifact_store, check_id)
            )
            app.state.source_check_tasks.add(task)
            task.add_done_callback(app.state.source_check_tasks.discard)
        automatic_task = asyncio.create_task(
            _automatic_update_loop(engine, artifact_store, initial_fetch_task)
        )
        app.state.source_check_tasks.add(automatic_task)
        automatic_task.add_done_callback(app.state.source_check_tasks.discard)
        yield
        automatic_task.cancel()
        await asyncio.gather(automatic_task, return_exceptions=True)

    app = FastAPI(
        title="ClinicOS API",
        version="0.1.0",
        description="API для мониторинга нормативных публикаций и проверки изменений человеком.",
        lifespan=lifespan,
    )
    app.state.engine = engine
    register_exception_handlers(app)
    app.include_router(auth_router)
    app.include_router(dashboard_router)
    app.include_router(legal_acts_router)
    app.include_router(source_checks_router)
    app.include_router(publications_router)
    app.include_router(proposals_router)
    app.include_router(documents_router)
    app.include_router(impact_reviews_router)

    @app.get("/", include_in_schema=False)
    def api_root() -> dict[str, str]:
        return {"service": "ClinicOS API", "openapi": "/openapi.json", "docs": "/docs"}

    @app.get("/health", tags=["Служебное"], summary="Проверка доступности API")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return app
