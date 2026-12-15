from __future__ import annotations

from datetime import UTC, datetime
from urllib.parse import urlparse
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends
from sqlalchemy import select

from api.authentication import CurrentPrincipalDep, get_current_principal
from api.dependencies import SessionDep
from api.impact_reviews import impact_result_id
from api.schemas import DocumentImpactReviewRequest
from regulations.infrastructure.models import (
    ClinicDocumentRow,
    ClinicDocumentVersionRow,
    DocumentImpactReviewRow,
    PublicationRow,
)

router = APIRouter(
    prefix="/api/impact-reviews",
    tags=["Экспертная проверка"],
    dependencies=[Depends(get_current_principal)],
)


@router.get("/publications/{publication_id}", summary="Решения по результатам влияния")
def list_publication_impact_reviews(
    publication_id: UUID,
    session: SessionDep,
    principal: CurrentPrincipalDep,
) -> list[dict]:
    publication = session.get(PublicationRow, publication_id)
    if publication is None:
        raise LookupError("Публикация не найдена")
    org_documents = {
        document.id: document
        for document in session.scalars(
            select(ClinicDocumentRow).where(
                ClinicDocumentRow.organization_id == principal.organization_id
            )
        )
    }
    results = []
    seen_result_ids = set()
    for impact in (publication.source_metadata or {}).get("document_impacts", []):
        try:
            document_id = UUID(str(impact.get("document_id", "")))
            version_id = UUID(str(impact.get("document_version_id", "")))
        except (AttributeError, ValueError):
            continue
        document = org_documents.get(document_id)
        version = session.get(ClinicDocumentVersionRow, version_id)
        if document is None or version is None or version.document_id != document.id:
            continue
        result_id = impact_result_id(publication.id, document.id, version.id)
        seen_result_ids.add(result_id)
        history = _history(session, result_id, principal.organization_id)
        results.append(
            {
                "analysis_result_id": str(result_id),
                "publication_id": str(publication.id),
                "document_id": str(document.id),
                "document_version_id": str(version.id),
                "document_version_number": version.version_number,
                "document_title": document.title,
                "impact": impact,
                "current": history[-1] if history else None,
                "history": history,
            }
        )
    prior_reviews = session.scalars(
        select(DocumentImpactReviewRow)
        .where(
            DocumentImpactReviewRow.publication_id == publication.id,
            DocumentImpactReviewRow.organization_id == principal.organization_id,
        )
        .order_by(DocumentImpactReviewRow.created_at, DocumentImpactReviewRow.id)
    )
    for row in prior_reviews:
        if row.analysis_result_id in seen_result_ids:
            continue
        document = org_documents.get(row.document_id)
        version = session.get(ClinicDocumentVersionRow, row.document_version_id)
        if document is None or version is None or version.document_id != document.id:
            continue
        seen_result_ids.add(row.analysis_result_id)
        history = _history(session, row.analysis_result_id, principal.organization_id)
        results.append(
            {
                "analysis_result_id": str(row.analysis_result_id),
                "publication_id": str(publication.id),
                "document_id": str(document.id),
                "document_version_id": str(version.id),
                "document_version_number": version.version_number,
                "document_title": document.title,
                "impact": None,
                "current": history[-1] if history else None,
                "history": history,
            }
        )
    return results


@router.post(
    "/publications/{publication_id}/{analysis_result_id}",
    summary="Сохранить экспертное решение",
)
def save_impact_review(
    publication_id: UUID,
    analysis_result_id: UUID,
    payload: DocumentImpactReviewRequest,
    session: SessionDep,
    principal: CurrentPrincipalDep,
) -> dict:
    publication = session.get(PublicationRow, publication_id)
    if publication is None:
        raise LookupError("Результат влияния не найден")
    impact, document, version = _resolve_impact(
        session, publication, analysis_result_id, principal.organization_id
    )
    history = _history(session, analysis_result_id, principal.organization_id)
    normalized_links = [url.strip() for url in payload.evidence_links if url.strip()]
    if any(
        urlparse(url).scheme not in {"http", "https"} or not urlparse(url).netloc
        for url in normalized_links
    ):
        raise ValueError("Ссылки на доказательства должны использовать HTTP или HTTPS")
    latest = history[-1] if history else None
    if latest and all(
        latest[key] == value
        for key, value in {
            "decision": payload.decision,
            "rationale": payload.rationale.strip(),
            "evidence_description": payload.evidence_description,
            "evidence_links": normalized_links,
        }.items()
    ):
        return {"current": latest, "history": history, "impact": impact}

    row = DocumentImpactReviewRow(
        id=uuid4(),
        analysis_result_id=analysis_result_id,
        publication_id=publication.id,
        organization_id=principal.organization_id,
        document_id=document.id,
        document_version_id=version.id,
        decision=payload.decision,
        rationale=payload.rationale.strip(),
        reviewer_user_id=principal.user_id,
        created_at=datetime.now(UTC),
        evidence_description=payload.evidence_description,
        evidence_links=normalized_links,
    )
    session.add(row)
    session.commit()
    history = _history(session, analysis_result_id, principal.organization_id)
    return {"current": history[-1], "history": history, "impact": impact}


def _resolve_impact(session, publication, result_id: UUID, organization_id: UUID):
    for impact in (publication.source_metadata or {}).get("document_impacts", []):
        if not isinstance(impact, dict):
            continue
        try:
            document_id = UUID(str(impact.get("document_id", "")))
            version_id = UUID(str(impact.get("document_version_id", "")))
        except ValueError:
            continue
        document = session.scalar(
            select(ClinicDocumentRow).where(
                ClinicDocumentRow.id == document_id,
                ClinicDocumentRow.organization_id == organization_id,
            )
        )
        version = session.get(ClinicDocumentVersionRow, version_id)
        if (
            document is None
            or version is None
            or version.document_id != document.id
            or impact_result_id(publication.id, document.id, version.id) != result_id
        ):
            continue
        return impact, document, version
    raise LookupError("Результат влияния не найден")


def _history(session, result_id: UUID, organization_id: UUID) -> list[dict]:
    rows = session.scalars(
        select(DocumentImpactReviewRow)
        .where(
            DocumentImpactReviewRow.analysis_result_id == result_id,
            DocumentImpactReviewRow.organization_id == organization_id,
        )
        .order_by(DocumentImpactReviewRow.created_at, DocumentImpactReviewRow.id)
    )
    return [
        {
            "id": str(row.id),
            "analysis_result_id": str(row.analysis_result_id),
            "document_id": str(row.document_id),
            "document_version_id": str(row.document_version_id),
            "decision": row.decision,
            "rationale": row.rationale,
            "reviewer_user_id": str(row.reviewer_user_id),
            "decided_at": row.created_at.isoformat(),
            "evidence_description": row.evidence_description,
            "evidence_links": row.evidence_links or [],
        }
        for row in rows
    ]
