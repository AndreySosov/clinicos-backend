from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from clinicos.regulations.clinic_workflow import ProposalConflictError


class ProposalPreparationError(RuntimeError):
    """Proposal generation failed; internal exception details stay private."""


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(ProposalConflictError)
    async def proposal_conflict(request: Request, exc: ProposalConflictError):
        return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.exception_handler(ProposalPreparationError)
    async def proposal_preparation(request: Request, exc: ProposalPreparationError):
        return JSONResponse(
            status_code=422,
            content={
                "error": "Предложение не подготовлено; проверьте состояние публикации и документа"
            },
        )

    @app.exception_handler(LookupError)
    async def not_found(request: Request, exc: LookupError):
        return JSONResponse(status_code=404, content={"error": str(exc)})

    @app.exception_handler(ValueError)
    async def invalid_input(request: Request, exc: ValueError):
        return JSONResponse(status_code=400, content={"error": str(exc)})

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError):
        return JSONResponse(
            status_code=422,
            content=jsonable_encoder(
                {"error": "Некорректные данные запроса", "details": exc.errors()}
            ),
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        return JSONResponse(status_code=exc.status_code, content={"error": str(exc.detail)})

    @app.exception_handler(Exception)
    async def internal_error(request: Request, exc: Exception):
        return JSONResponse(
            status_code=500,
            content={"error": "Не удалось выполнить запрос"},
        )
