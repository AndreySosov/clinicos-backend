from __future__ import annotations

from pathlib import Path
from uuid import UUID

from fastapi import APIRouter
from sqlalchemy import select
from sqlalchemy.orm import Session

from clinicos.api.dependencies import ArtifactStoreDep, SessionDep, get_artifact_store
from clinicos.api.errors import ProposalPreparationError
from clinicos.api.presenters import proposal_json, publication_json
from clinicos.regulations.clinic_workflow import create_document_proposals
from clinicos.regulations.domain import LegalAct
from clinicos.regulations.infrastructure.document_processing import process_candidate_document
from clinicos.regulations.infrastructure.models import (
    DocumentChangeProposalRow,
    LegalActRow,
    PublicationRow,
    WatchlistRow,
)

router = APIRouter(prefix="/api/publications", tags=["Публикации"])


@router.get("", summary="Список нормативных публикаций")
def list_publications(session: SessionDep) -> list[dict]:
    rows = session.scalars(
        select(PublicationRow).order_by(PublicationRow.detected_at.desc()).limit(100)
    )
    return [publication_json(row) for row in rows]


@router.get("/{publication_id}/proposals", summary="Предложения по публикации")
def publication_proposals(publication_id: UUID, session: SessionDep) -> list[dict]:
    publication = session.get(PublicationRow, publication_id)
    if publication is None:
        raise LookupError("Публикация не найдена")
    proposals = session.scalars(
        select(DocumentChangeProposalRow).where(
            DocumentChangeProposalRow.publication_id == publication.id
        )
    )
    return [proposal_json(session, proposal) for proposal in proposals]


@router.get("/{publication_id}", summary="Карточка нормативной публикации")
def get_publication(publication_id: UUID, session: SessionDep) -> dict:
    publication = session.get(PublicationRow, publication_id)
    if publication is None:
        raise LookupError("Публикация не найдена")
    return publication_json(publication)


@router.post("/{publication_id}/retry", summary="Повторить анализ публикации")
def retry_publication(publication_id: UUID, session: SessionDep) -> dict:
    _retry_publication(session, publication_id)
    publication = session.get(PublicationRow, publication_id)
    if publication is None:
        raise LookupError("Публикация не найдена")
    return publication_json(publication)


@router.post("/{publication_id}/proposals", status_code=201, summary="Подготовить предложения")
def prepare_proposals(
    publication_id: UUID,
    session: SessionDep,
    artifact_store: ArtifactStoreDep,
) -> list[dict]:
    publication = session.get(PublicationRow, publication_id)
    if publication is None:
        raise LookupError("Публикация не найдена")
    try:
        create_document_proposals(session, publication, artifact_store)
        metadata = dict(publication.source_metadata)
        metadata.pop("document_proposal_error", None)
        publication.source_metadata = metadata
        session.commit()
    except Exception as exc:
        session.rollback()
        publication = session.get(PublicationRow, publication_id)
        if publication is not None:
            metadata = dict(publication.source_metadata)
            metadata["document_proposal_error"] = {"code": type(exc).__name__}
            publication.source_metadata = metadata
            session.commit()
        raise ProposalPreparationError from exc
    proposals = session.scalars(
        select(DocumentChangeProposalRow).where(
            DocumentChangeProposalRow.publication_id == publication_id
        )
    )
    return [proposal_json(session, proposal) for proposal in proposals]


def _retry_publication(session: Session, publication_id: UUID) -> None:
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
        try:
            create_document_proposals(session, publication, get_artifact_store())
            metadata = dict(publication.source_metadata)
            metadata.pop("document_proposal_error", None)
            publication.source_metadata = metadata
        except Exception as exc:
            metadata = dict(publication.source_metadata)
            metadata["document_proposal_error"] = {"code": type(exc).__name__}
            publication.source_metadata = metadata
    session.commit()
