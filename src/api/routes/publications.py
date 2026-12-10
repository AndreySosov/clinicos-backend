from __future__ import annotations

from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.authentication import CurrentPrincipalDep, get_current_principal
from api.dependencies import ArtifactStoreDep, SessionDep, get_artifact_store
from api.errors import ProposalPreparationError
from api.presenters import proposal_json, publication_json
from regulations.clinic_workflow import prepare_proposals_after_source_analysis
from regulations.domain import LegalAct
from regulations.infrastructure.document_processing import (
    process_candidate_document,
    safe_processing_error,
)
from regulations.infrastructure.models import (
    ClinicDocumentRow,
    DocumentChangeProposalRow,
    LegalActRow,
    PublicationRow,
    WatchlistRow,
)

router = APIRouter(
    prefix="/api/publications",
    tags=["Публикации"],
    dependencies=[Depends(get_current_principal)],
)


@router.get("", summary="Список нормативных публикаций")
def list_publications(session: SessionDep, principal: CurrentPrincipalDep) -> list[dict]:
    rows = session.scalars(
        select(PublicationRow).order_by(PublicationRow.detected_at.desc()).limit(100)
    )
    return [publication_json(session, row, principal.organization_id) for row in rows]


@router.get("/{publication_id}/proposals", summary="Предложения по публикации")
def publication_proposals(
    publication_id: UUID,
    session: SessionDep,
    principal: CurrentPrincipalDep,
) -> list[dict]:
    publication = session.get(PublicationRow, publication_id)
    if publication is None:
        raise LookupError("Публикация не найдена")
    proposals = session.scalars(
        select(DocumentChangeProposalRow)
        .join(ClinicDocumentRow, ClinicDocumentRow.id == DocumentChangeProposalRow.document_id)
        .where(
            DocumentChangeProposalRow.publication_id == publication.id,
            ClinicDocumentRow.organization_id == principal.organization_id,
        )
    )
    return [proposal_json(session, proposal) for proposal in proposals]


@router.get("/{publication_id}", summary="Карточка нормативной публикации")
def get_publication(
    publication_id: UUID,
    session: SessionDep,
    principal: CurrentPrincipalDep,
) -> dict:
    publication = session.get(PublicationRow, publication_id)
    if publication is None:
        raise LookupError("Публикация не найдена")
    return publication_json(session, publication, principal.organization_id)


@router.post("/{publication_id}/retry", summary="Повторить анализ публикации")
def retry_publication(
    publication_id: UUID,
    session: SessionDep,
    principal: CurrentPrincipalDep,
) -> dict:
    _retry_publication(session, publication_id, principal.organization_id)
    publication = session.get(PublicationRow, publication_id)
    if publication is None:
        raise LookupError("Публикация не найдена")
    return publication_json(session, publication, principal.organization_id)


@router.post("/{publication_id}/proposals", status_code=201, summary="Подготовить предложения")
def prepare_proposals(
    publication_id: UUID,
    session: SessionDep,
    artifact_store: ArtifactStoreDep,
    principal: CurrentPrincipalDep,
) -> list[dict]:
    publication = session.get(PublicationRow, publication_id)
    if publication is None:
        raise LookupError("Публикация не найдена")
    try:
        prepare_proposals_after_source_analysis(
            session,
            publication,
            artifact_store,
            organization_id=principal.organization_id,
        )
        session.commit()
    except Exception as exc:
        session.rollback()
        publication = session.get(PublicationRow, publication_id)
        if publication is not None:
            metadata = dict(publication.source_metadata)
            metadata["document_proposal_error"] = safe_processing_error(exc)
            publication.source_metadata = metadata
            session.commit()
        raise ProposalPreparationError from exc
    proposals = session.scalars(
        select(DocumentChangeProposalRow)
        .join(ClinicDocumentRow, ClinicDocumentRow.id == DocumentChangeProposalRow.document_id)
        .where(
            DocumentChangeProposalRow.publication_id == publication_id,
            ClinicDocumentRow.organization_id == principal.organization_id,
        )
    )
    return [proposal_json(session, proposal) for proposal in proposals]


def _retry_publication(session: Session, publication_id: UUID, organization_id: UUID) -> None:
    publication = session.get(PublicationRow, publication_id)
    if publication is None:
        raise LookupError("Публикация не найдена")
    act_rows = session.scalars(
        select(LegalActRow).join(WatchlistRow).where(WatchlistRow.enabled.is_(True))
    )
    watched = [
        LegalAct(id=row.id, external_id=row.external_id, title=row.title) for row in act_rows
    ]
    metadata, state = process_candidate_document(
        path=Path(publication.artifact_path),
        source_metadata=publication.source_metadata,
        watched_acts=watched,
        publication_id=publication.external_id or "",
        publication_url=publication.source_url or "",
    )
    publication.source_metadata = metadata
    publication.processing_state = state
    if metadata.get("analysis_status") == "completed":
        prepare_proposals_after_source_analysis(
            session,
            publication,
            get_artifact_store(),
            organization_id=organization_id,
        )
    session.commit()
