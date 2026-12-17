from __future__ import annotations

import time
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api.authentication import get_current_principal
from api.dependencies import ArtifactStoreDep, SessionDep
from api.schemas import SourceCheckRequest
from regulations.application import check_source
from regulations.clinic_workflow import prepare_proposals_after_source_analysis
from regulations.domain import CheckStatus
from regulations.infrastructure.models import PublicationRow, SourceCheckRow
from regulations.infrastructure.repositories import (
    SourceCheckAlreadyRunning,
    SqlRegulationsRepository,
    source_check_connection,
)
from regulations.infrastructure.source_pravo import (
    INITIAL_LOOKBACK_DAYS,
    MOSCOW_TZ,
    PravoPublicationSource,
)
from regulations.infrastructure.storage import FileArtifactStore

MAX_SOURCE_CHECK_DAYS = 31

router = APIRouter(
    prefix="/api/source-checks",
    tags=["Проверки источника"],
    dependencies=[Depends(get_current_principal)],
)


def _serialize_check(check: SourceCheckRow) -> dict:
    cancelled = check.error_code == "CancelledForDemo"
    status = "cancelled" if cancelled else check.status
    if cancelled:
        public_error = None
        public_coverage = "Запуск остановлен; его результаты не учитываются."
        publication_count = 0
    elif check.status == CheckStatus.FAILED.value:
        public_error = "Не удалось завершить проверку официального источника. Попробуйте позже."
        public_coverage = "Проверка завершилась раньше окончания запрошенного периода."
        publication_count = check.publication_count
    elif check.status == CheckStatus.RUNNING.value:
        public_error = None
        public_coverage = "Проверка выполняется; результаты обновляются."
        publication_count = check.publication_count
    elif check.coverage_state == "incomplete":
        public_error = None
        public_coverage = _public_incomplete_coverage_message(check)
        publication_count = check.publication_count
    elif check.status in {"checked_no_changes", "publications_found"}:
        public_error = None
        public_coverage = "Запрошенный период обработан; полнота архива отдельно не подтверждена."
        publication_count = check.publication_count
    else:
        public_error = None
        public_coverage = None
        publication_count = check.publication_count

    return {
        "id": str(check.id),
        "status": status,
        "publication_count": publication_count,
        "error_message": public_error,
        "coverage_start": check.coverage_start.isoformat() if check.coverage_start else None,
        "coverage_through": (
            check.coverage_through.isoformat() if check.coverage_through else None
        ),
        "coverage_state": check.coverage_state,
        "coverage_message": public_coverage,
        "requested_from": check.requested_from.isoformat() if check.requested_from else None,
        "requested_through": (
            check.requested_through.isoformat() if check.requested_through else None
        ),
        "processed_through": (
            check.processed_through.isoformat() if check.processed_through else None
        ),
        "started_at": check.started_at.isoformat(),
        "finished_at": check.finished_at.isoformat() if check.finished_at else None,
    }


def _public_incomplete_coverage_message(check: SourceCheckRow) -> str:
    internal_message = check.coverage_message or ""
    page_incomplete = any(
        marker in internal_message
        for marker in ("Счётчик архива изменился", "Неполная пагинация", "Неполный дневной охват")
    )
    started_at = check.started_at
    started_on = (
        started_at.astimezone(MOSCOW_TZ).date()
        if started_at.tzinfo is not None
        else started_at.date()
    )
    current_day_is_provisional = (
        not page_incomplete
        and check.requested_through == started_on
        and check.processed_through == check.requested_through
    )
    if current_day_is_provisional:
        day = check.requested_through.strftime("%d.%m.%Y")
        return (
            f"За {day} архив проверен предварительно: список публикаций за текущий день "
            "ещё может измениться. Система перепроверит этот день автоматически."
        )
    if check.coverage_through is not None and check.processed_through is not None:
        checked_through = check.coverage_through.strftime("%d.%m.%Y")
        incomplete_day = check.processed_through.strftime("%d.%m.%Y")
        return (
            f"Архив подтвердил публикации по {checked_through}, но не подтвердил полный "
            f"список за {incomplete_day}. Результат за этот день может пополниться после "
            "автоматической перепроверки."
        )
    return (
        "Архив не подтвердил полный список публикаций за запрошенный период. "
        "Результат может пополниться после автоматической перепроверки."
    )


def _resolve_range(
    session: Session, source: PravoPublicationSource, payload: SourceCheckRequest
) -> tuple[date, date]:
    today = datetime.now(UTC).astimezone(MOSCOW_TZ).date()
    through = payload.through_date or today
    if through > today:
        raise HTTPException(status_code=422, detail="Дата окончания не может быть в будущем")
    if payload.from_date is not None:
        start = payload.from_date
    else:
        last_coverage = SqlRegulationsRepository(session).last_coverage_through(source.name)
        start = (
            last_coverage - timedelta(days=1)
            if last_coverage is not None
            else today - timedelta(days=INITIAL_LOOKBACK_DAYS - 1)
        )
    if start > through:
        raise HTTPException(status_code=422, detail="Дата начала позже даты окончания")
    if (through - start).days + 1 > MAX_SOURCE_CHECK_DAYS:
        raise HTTPException(
            status_code=422,
            detail=(
                "Период одной проверки ограничен "
                f"{MAX_SOURCE_CHECK_DAYS} календарными днями. "
                "Разбейте исторический период на несколько запусков."
            ),
        )
    return start, through


def _fail_check(engine, check_id: UUID, error: Exception) -> None:
    with Session(engine) as session:
        row = session.get(SourceCheckRow, check_id)
        if row is None or row.status != CheckStatus.RUNNING.value:
            return
        row.status = CheckStatus.FAILED.value
        row.finished_at = datetime.now(UTC)
        row.error_code = type(error).__name__
        row.error_message = str(error)[:1000]
        row.coverage_state = "unavailable"
        session.commit()


def run_source_check_job(engine, artifact_store: FileArtifactStore, check_id: UUID) -> None:
    """Process a persisted request one archive day at a time and commit each day."""
    source = PravoPublicationSource()
    try:
        # A second API process may discover the same persisted job on startup.
        # Wait for the process holding the source lock, then resume from its cursor.
        while True:
            try:
                with source_check_connection(engine, source.name):
                    _process_locked_job(engine, artifact_store, source, check_id)
                return
            except SourceCheckAlreadyRunning:
                with Session(engine) as session:
                    row = session.get(SourceCheckRow, check_id)
                    if row is None or row.status != CheckStatus.RUNNING.value:
                        return
                time.sleep(5)
    except Exception as exc:
        _fail_check(engine, check_id, exc)


def _process_locked_job(engine, artifact_store, source, check_id: UUID) -> None:
    while True:
        with Session(engine) as session:
            row = session.get(SourceCheckRow, check_id)
            if row is None or row.status != CheckStatus.RUNNING.value:
                return
            if row.requested_from is None or row.requested_through is None:
                raise ValueError("У проверки не сохранён запрошенный период")
            next_day = (
                row.processed_through + timedelta(days=1)
                if row.processed_through is not None
                else row.requested_from
            )
            if next_day > row.requested_through:
                row.status = (
                    CheckStatus.PUBLICATIONS_FOUND.value
                    if row.publication_count
                    else CheckStatus.CHECKED_NO_CHANGES.value
                )
                row.finished_at = datetime.now(UTC)
                session.commit()
                return

            row.coverage_message = f"Обрабатывается архив за {next_day.isoformat()}."
            session.commit()

            repository = SqlRegulationsRepository(session)

            def prepare_linked_documents(publication_id: UUID) -> None:
                publication = session.get(PublicationRow, publication_id)
                if publication is not None:
                    prepare_proposals_after_source_analysis(session, publication, artifact_store)

            result = check_source(
                repository,
                source,
                artifact_store,
                from_date=next_day,
                through_date=next_day,
                publication_handler=prepare_linked_documents,
                record_check=False,
            )
            row = session.get(SourceCheckRow, check_id)
            if row is None:
                return
            row.publication_count += result.publication_count
            row.coverage_message = result.coverage_message
            if result.status == CheckStatus.FAILED:
                row.status = CheckStatus.FAILED.value
                row.finished_at = datetime.now(UTC)
                row.error_message = result.error_message
                row.error_code = "SourceCheckFailed"
                row.coverage_state = "unavailable"
                session.commit()
                return

            if result.coverage_state != "source_reported_complete":
                row.processed_through = next_day
                row.status = CheckStatus.INCOMPLETE_COVERAGE.value
                row.finished_at = datetime.now(UTC)
                row.coverage_state = result.coverage_state
                if result.coverage_through is not None:
                    row.coverage_through = result.coverage_through
                session.commit()
                return

            row.processed_through = next_day
            row.coverage_through = result.coverage_through
            row.coverage_state = result.coverage_state
            if next_day == row.requested_through:
                row.status = (
                    CheckStatus.PUBLICATIONS_FOUND.value
                    if row.publication_count
                    else CheckStatus.CHECKED_NO_CHANGES.value
                )
                row.finished_at = datetime.now(UTC)
            session.commit()
            if row.finished_at is not None:
                return


def running_source_check_ids(engine) -> list[UUID]:
    with Session(engine) as session:
        return list(
            session.scalars(
                select(SourceCheckRow.id).where(
                    SourceCheckRow.status == CheckStatus.RUNNING.value
                )
            )
        )


@router.get("/current", summary="Получить текущую проверку источника")
def get_current_source_check(session: SessionDep) -> dict:
    check = session.scalar(
        select(SourceCheckRow)
        .where(SourceCheckRow.status == CheckStatus.RUNNING.value)
        .order_by(SourceCheckRow.started_at.desc())
        .limit(1)
    )
    if check is None:
        raise HTTPException(status_code=404, detail="Активной проверки нет")
    return _serialize_check(check)


@router.get("", summary="Получить историю проверок источника")
def list_source_checks(
    session: SessionDep,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict:
    total = session.scalar(select(func.count()).select_from(SourceCheckRow)) or 0
    checks = session.scalars(
        select(SourceCheckRow)
        .order_by(SourceCheckRow.started_at.desc())
        .offset(offset)
        .limit(limit)
    )
    return {
        "items": [_serialize_check(check) for check in checks],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.post(
    "",
    status_code=202,
    summary="Запустить фоновую проверку официального источника",
)
def create_source_check(
    payload: SourceCheckRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    session: SessionDep,
    artifact_store: ArtifactStoreDep,
) -> dict:
    source = PravoPublicationSource()
    start, through = _resolve_range(session, source, payload)
    try:
        with source_check_connection(request.app.state.engine, source.name):
            pass
    except SourceCheckAlreadyRunning as exc:
        raise HTTPException(
            status_code=409,
            detail="Проверка источника уже выполняется. Дождитесь её завершения.",
        ) from exc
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
        coverage_message="Проверка поставлена в очередь; обработка идёт по дням.",
        requested_from=start,
        requested_through=through,
        processed_through=None,
    )
    session.add(check)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(
            status_code=409,
            detail="Проверка этого источника уже выполняется. Дождитесь её завершения.",
        ) from exc

    background_tasks.add_task(
        run_source_check_job,
        request.app.state.engine,
        artifact_store,
        check.id,
    )
    return _serialize_check(check)


@router.get("/{check_id}", summary="Получить состояние фоновой проверки")
def get_source_check(check_id: UUID, session: SessionDep) -> dict:
    check = session.get(SourceCheckRow, check_id)
    if check is None:
        raise HTTPException(status_code=404, detail="Проверка не найдена")
    return _serialize_check(check)
