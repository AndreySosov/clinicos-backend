from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI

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
from regulations.infrastructure.storage import FileArtifactStore


def create_app(engine) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.source_check_tasks = set()
        artifact_store = FileArtifactStore(get_settings().data_dir / "artifacts")
        for check_id in running_source_check_ids(engine):
            task = asyncio.create_task(
                asyncio.to_thread(run_source_check_job, engine, artifact_store, check_id)
            )
            app.state.source_check_tasks.add(task)
            task.add_done_callback(app.state.source_check_tasks.discard)
        yield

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
