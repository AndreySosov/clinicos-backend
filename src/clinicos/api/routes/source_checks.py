from __future__ import annotations

from fastapi import APIRouter, Request

from clinicos.api.dependencies import ArtifactStoreDep, SessionDep
from clinicos.api.schemas import SourceCheckRequest
from clinicos.regulations.application import check_source
from clinicos.regulations.infrastructure.document_processing import process_candidate_document
from clinicos.regulations.infrastructure.repositories import (
    SqlRegulationsRepository,
    source_check_connection,
)
from clinicos.regulations.infrastructure.source_pravo import PravoPublicationSource

router = APIRouter(prefix="/api/source-checks", tags=["Проверки источника"])


@router.post("", status_code=201, summary="Запустить проверку официального источника")
def create_source_check(
    payload: SourceCheckRequest,
    request: Request,
    session: SessionDep,
    artifact_store: ArtifactStoreDep,
) -> dict:
    source = PravoPublicationSource()
    repository = SqlRegulationsRepository(session)
    with source_check_connection(request.app.state.engine, source.name):
        result = check_source(
            repository,
            source,
            artifact_store,
            from_date=payload.from_date,
            through_date=payload.through_date,
            candidate_processor=process_candidate_document,
        )
        session.commit()
    return result.model_dump(mode="json")
