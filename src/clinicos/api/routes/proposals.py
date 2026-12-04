from __future__ import annotations

from typing import Literal
from uuid import UUID

from fastapi import APIRouter
from sqlalchemy import select

from clinicos.api.dependencies import SessionDep
from clinicos.api.presenters import docx_response, proposal_json
from clinicos.api.schemas import ProposalDecisionRequest
from clinicos.regulations.clinic_workflow import decide_document_proposal
from clinicos.regulations.infrastructure.models import DocumentChangeProposalRow

router = APIRouter(prefix="/api/proposals", tags=["Предложения"])


@router.get("", summary="Список предложений")
def list_proposals(session: SessionDep) -> list[dict]:
    rows = session.scalars(
        select(DocumentChangeProposalRow)
        .order_by(DocumentChangeProposalRow.created_at.desc())
        .limit(100)
    )
    return [proposal_json(session, row) for row in rows]


@router.get("/{proposal_id}", summary="Карточка предложения")
def get_proposal(proposal_id: UUID, session: SessionDep) -> dict:
    proposal = session.get(DocumentChangeProposalRow, proposal_id)
    if proposal is None:
        raise LookupError("Предложение не найдено")
    return proposal_json(session, proposal)


@router.get("/{proposal_id}/docx", summary="Скачать подготовленный DOCX")
def get_prepared_docx(proposal_id: UUID, session: SessionDep):
    proposal = session.get(DocumentChangeProposalRow, proposal_id)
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
) -> dict:
    decide_document_proposal(
        session,
        proposal_id,
        accept=action == "accept",
        decision_note=payload.decision_note,
    )
    session.commit()
    proposal = session.get(DocumentChangeProposalRow, proposal_id)
    if proposal is None:
        raise LookupError("Предложение не найдено")
    return proposal_json(session, proposal)
