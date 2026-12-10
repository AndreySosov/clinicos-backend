from __future__ import annotations

import hashlib
from pathlib import Path
from uuid import UUID

from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from regulations.infrastructure.models import (
    ClinicDocumentRow,
    ClinicDocumentVersionRow,
    DocumentChangeProposalRow,
    PublicationRow,
)


def proposal_json(session: Session, proposal: DocumentChangeProposalRow) -> dict:
    document = session.get(ClinicDocumentRow, proposal.document_id)
    publication = session.get(PublicationRow, proposal.publication_id)
    metadata = publication.source_metadata if publication else {}
    analysis = metadata.get("change_analysis") or {}
    document_impact = next(
        (
            item
            for item in metadata.get("document_impacts", [])
            if document and item.get("document_external_key") == document.external_key
        ),
        None,
    )
    return {
        "id": str(proposal.id),
        "status": proposal.status,
        "document": {"id": str(document.id), "title": document.title} if document else None,
        "publication": {
            "id": str(publication.id),
            "title": metadata.get("official_title") or publication.external_id,
            "external_id": publication.external_id,
            "source_url": publication.source_url,
        }
        if publication
        else None,
        "before_text": proposal.before_text,
        "proposed_text": proposal.proposed_text,
        "rationale": proposal.rationale,
        "source_excerpt": proposal.source_excerpt,
        "analysis_summary": analysis.get("summary"),
        "analysis_change_basis": analysis.get("change_basis"),
        "known_limitations": analysis.get("known_limitations", []),
        "document_impact": document_impact,
        "decision_note": proposal.decision_note,
        "decided_at": proposal.decided_at.isoformat() if proposal.decided_at else None,
        "prepared_docx_available": bool(
            proposal.prepared_docx_path and proposal.prepared_docx_sha256
        ),
        "prepared_docx_url": (
            f"/api/proposals/{proposal.id}/docx" if proposal.prepared_docx_path else None
        ),
    }


def publication_json(
    session: Session,
    publication: PublicationRow,
    organization_id: UUID,
) -> dict:
    metadata = publication.source_metadata
    analysis = metadata.get("change_analysis") or {}
    extraction = metadata.get("text_extraction") or {}
    analysis_error = metadata.get("analysis_error") or {}
    document_keys = set(
        session.scalars(
            select(ClinicDocumentRow.external_key).where(
                ClinicDocumentRow.organization_id == organization_id
            )
        )
    )
    return {
        "id": str(publication.id),
        "external_id": publication.external_id,
        "title": metadata.get("official_title") or publication.external_id,
        "source_url": publication.source_url,
        "published_on": publication.published_on.isoformat() if publication.published_on else None,
        "effective_on": publication.effective_on.isoformat() if publication.effective_on else None,
        "detected_at": publication.detected_at.isoformat(),
        "processing_state": publication.processing_state,
        "link_state": publication.link_state,
        "analysis_status": metadata.get("analysis_status"),
        "analysis": {
            "summary": analysis.get("summary"),
            "change_basis": analysis.get("change_basis"),
            "change_nature": analysis.get("change_nature"),
            "affected_act_external_id": analysis.get("affected_act_external_id"),
            "affected_act_title": analysis.get("affected_act_title"),
            "source_quotes": analysis.get("source_quotes", []),
            "known_limitations": analysis.get("known_limitations", []),
        }
        if analysis
        else None,
        "document_impacts": [
            impact
            for impact in metadata.get("document_impacts", [])
            if impact.get("document_external_key") in document_keys
        ],
        "text_extraction_status": extraction.get("status"),
        "analysis_error_code": analysis_error.get("code"),
        "analysis_error_message": analysis_error.get("message"),
        "proposal_error_code": (metadata.get("document_proposal_error") or {}).get("code"),
        "proposal_error_message": (metadata.get("document_proposal_error") or {}).get("message"),
    }


def document_json(
    session: Session, document: ClinicDocumentRow, *, include_versions: bool = True
) -> dict:
    versions = list(
        session.scalars(
            select(ClinicDocumentVersionRow)
            .where(ClinicDocumentVersionRow.document_id == document.id)
            .order_by(ClinicDocumentVersionRow.version_number.desc())
        )
    )
    return {
        "id": str(document.id),
        "external_key": document.external_key,
        "title": document.title,
        "regulatory_act_external_ids": document.regulatory_act_external_ids,
        "archived_at": document.archived_at.isoformat() if document.archived_at else None,
        "current_version": versions[0].version_number if versions else None,
        "versions": [
            {
                "version_number": version.version_number,
                "content": version.content,
                "content_sha256": version.content_sha256,
                "docx_sha256": version.docx_sha256,
                "created_at": version.created_at.isoformat(),
                "change_reason": version.change_reason,
                "docx_url": (
                    f"/api/documents/{document.id}/versions/{version.version_number}/docx"
                    if version.docx_path
                    else None
                ),
            }
            for version in versions
        ]
        if include_versions
        else None,
    }


def docx_response(artifact_path: str, expected_sha256: str | None, filename: str) -> Response:
    if not expected_sha256:
        raise LookupError("Для DOCX не сохранён SHA-256")
    try:
        data = Path(artifact_path).read_bytes()
    except OSError as exc:
        raise LookupError("Файл DOCX недоступен") from exc
    if hashlib.sha256(data).hexdigest() != expected_sha256:
        raise RuntimeError("Контрольная сумма DOCX не совпадает; скачивание отменено")
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
