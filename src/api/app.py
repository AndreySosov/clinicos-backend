from __future__ import annotations

from fastapi import FastAPI

from api.errors import register_exception_handlers
from api.routes.auth import router as auth_router
from api.routes.documents import router as documents_router
from api.routes.proposals import router as proposals_router
from api.routes.publications import router as publications_router
from api.routes.source_checks import router as source_checks_router


def create_app(engine) -> FastAPI:
    app = FastAPI(
        title="ClinicOS API",
        version="0.1.0",
        description="API для мониторинга нормативных публикаций и проверки изменений человеком.",
    )
    app.state.engine = engine
    register_exception_handlers(app)
    app.include_router(auth_router)
    app.include_router(source_checks_router)
    app.include_router(publications_router)
    app.include_router(proposals_router)
    app.include_router(documents_router)

    @app.get("/", include_in_schema=False)
    def api_root() -> dict[str, str]:
        return {"service": "ClinicOS API", "openapi": "/openapi.json", "docs": "/docs"}

    @app.get("/health", tags=["Служебное"], summary="Проверка доступности API")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return app
