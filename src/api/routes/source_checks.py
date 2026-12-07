from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Request

from api.authentication import get_current_principal
from api.dependencies import ArtifactStoreDep, SessionDep
from api.schemas import SourceCheckRequest
from regulations.application import check_source
from regulations.clinic_workflow import prepare_proposals_after_source_analysis
from regulations.infrastructure.document_processing import process_candidate_document
from regulations.infrastructure.models import PublicationRow
from regulations.infrastructure.repositories import (
    SqlRegulationsRepository,
    source_check_connection,
)
from regulations.infrastructure.source_pravo import PravoPublicationSource

router = APIRouter(
    prefix="/api/source-checks",
    tags=["Проверки источника"],
    dependencies=[Depends(get_current_principal)],
)


@router.post("", status_code=201, summary="Запустить проверку официального источника")
def create_source_check(
    payload: SourceCheckRequest,
    request: Request,
    session: SessionDep,
    artifact_store: ArtifactStoreDep,
) -> dict:
    source = PravoPublicationSource()
    repository = SqlRegulationsRepository(session)

    def prepare_linked_documents(publication_id: UUID) -> None:
        publication = session.get(PublicationRow, publication_id)
        if publication is not None:
            prepare_proposals_after_source_analysis(session, publication, artifact_store)

    with source_check_connection(request.app.state.engine, source.name):
        result = check_source(
            repository,
            source,
            artifact_store,
            from_date=payload.from_date,
            through_date=payload.through_date,
            candidate_processor=process_candidate_document,
            publication_handler=prepare_linked_documents,
        )
        session.commit()
    return result.model_dump(mode="json")
