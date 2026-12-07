from __future__ import annotations

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy import select

from api.authentication import CurrentPrincipalDep, get_current_principal
from api.dependencies import SessionDep
from api.presenters import docx_response, proposal_json
from api.schemas import ProposalDecisionRequest
from regulations.clinic_workflow import decide_document_proposal
from regulations.infrastructure.models import ClinicDocumentRow, DocumentChangeProposalRow

router = APIRouter(
    prefix="/api/proposals",
    tags=["Предложения"],
    dependencies=[Depends(get_current_principal)],
)


@router.get("", summary="Список предложений")
def list_proposals(session: SessionDep, principal: CurrentPrincipalDep) -> list[dict]:
    rows = session.scalars(
        select(DocumentChangeProposalRow)
        .join(ClinicDocumentRow, ClinicDocumentRow.id == DocumentChangeProposalRow.document_id)
        .where(ClinicDocumentRow.organization_id == principal.organization_id)
        .order_by(DocumentChangeProposalRow.created_at.desc())
        .limit(100)
    )
    return [proposal_json(session, row) for row in rows]


@router.get("/{proposal_id}", summary="Карточка предложения")
def get_proposal(
    proposal_id: UUID,
    session: SessionDep,
    principal: CurrentPrincipalDep,
) -> dict:
    proposal = _organization_proposal(session, proposal_id, principal.organization_id)
    if proposal is None:
        raise LookupError("Предложение не найдено")
    return proposal_json(session, proposal)


@router.get("/{proposal_id}/docx", summary="Скачать подготовленный DOCX")
def get_prepared_docx(
    proposal_id: UUID,
    session: SessionDep,
    principal: CurrentPrincipalDep,
):
    proposal = _organization_proposal(session, proposal_id, principal.organization_id)
    if proposal is None or not proposal.prepared_docx_path:
        raise LookupError("Подготовленный DOCX не найден")
    return docx_response(
        proposal.prepared_docx_path,
        proposal.prepared_docx_sha256,
        "ClinicOS-prepared.docx",
    )


@router.post("/{proposal_id}/{action}", summary="Принять или отклонить предложение")
def decide_proposal(
    proposal_id: UUID,
    action: Literal["accept", "reject"],
    payload: ProposalDecisionRequest,
    session: SessionDep,
    principal: CurrentPrincipalDep,
) -> dict:
    proposal = _organization_proposal(session, proposal_id, principal.organization_id)
    if proposal is None:
        raise LookupError("Предложение не найдено")
    decide_document_proposal(
        session,
        proposal_id,
        accept=action == "accept",
        decision_note=payload.decision_note,
    )
    session.commit()
    proposal = _organization_proposal(session, proposal_id, principal.organization_id)
    if proposal is None:
        raise LookupError("Предложение не найдено")
    return proposal_json(session, proposal)


def _organization_proposal(session: SessionDep, proposal_id: UUID, organization_id: UUID):
    return session.scalar(
        select(DocumentChangeProposalRow)
        .join(ClinicDocumentRow, ClinicDocumentRow.id == DocumentChangeProposalRow.document_id)
        .where(
            DocumentChangeProposalRow.id == proposal_id,
            ClinicDocumentRow.organization_id == organization_id,
        )
    )
