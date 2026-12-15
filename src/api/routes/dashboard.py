from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select

from api.authentication import CurrentPrincipalDep, get_current_principal
from api.dependencies import SessionDep
from api.impact_reviews import impact_result_id
from api.schemas import (
    DashboardActivity30d,
    DashboardAttention,
    DashboardAttentionItem,
    DashboardCompliance,
    DashboardCoverageArea,
    DashboardLinks,
    DashboardOverview,
    DashboardPeriod,
    DashboardRelatedLink,
)
from regulations.infrastructure.models import (
    ClinicDocumentRegulatoryLinkRow,
    ClinicDocumentRow,
    ClinicDocumentVersionRow,
    DocumentChangeProposalRow,
    DocumentImpactReviewRow,
    LegalActRow,
    PublicationRow,
    SourceCheckRow,
)

router = APIRouter(
    prefix="/api/dashboard",
    tags=["Главная"],
    dependencies=[Depends(get_current_principal)],
)

_CATEGORY_LABELS = {
    "advertising_and_consumer_protection": "Реклама и защита прав потребителей",
    "business_general": "Общие требования к деятельности клиники",
    "cosmetology": "Косметология",
    "consumer_protection": "Защита прав потребителей",
    "employment": "Трудовые отношения",
    "fire_safety": "Пожарная безопасность",
    "medical_documents": "Медицинская документация",
    "medical_equipment_and_drugs": "Лекарства и медицинские изделия",
    "medical_general": "Медицинская деятельность",
    "personal_data": "Персональные данные",
    "sanitary": "Санитарные требования",
}


@router.get("/overview", response_model=DashboardOverview, summary="Сводка руководителя клиники")
def get_dashboard_overview(
    session: SessionDep,
    principal: CurrentPrincipalDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> DashboardOverview:
    now = datetime.now(UTC)
    start = now - timedelta(days=30)
    organization_id = principal.organization_id

    documents = list(
        session.scalars(
            select(ClinicDocumentRow).where(
                ClinicDocumentRow.organization_id == organization_id,
                ClinicDocumentRow.archived_at.is_(None),
            )
        )
    )
    documents_by_id = {document.id: document for document in documents}
    clinic_act_external_ids = {
        external_id
        for document in documents
        for external_id in (document.regulatory_act_external_ids or [])
    }
    documents_by_act: dict[str, set[UUID]] = {}
    for document in documents:
        for external_id in document.regulatory_act_external_ids or []:
            documents_by_act.setdefault(external_id, set()).add(document.id)
    relation_pairs = list(
        session.execute(
            select(
                ClinicDocumentRegulatoryLinkRow.act_id,
                ClinicDocumentRegulatoryLinkRow.document_id,
            ).where(
                ClinicDocumentRegulatoryLinkRow.organization_id == organization_id,
                ClinicDocumentRegulatoryLinkRow.act_id.is_not(None),
                ClinicDocumentRegulatoryLinkRow.status.notin_(
                    {"manual_rejected", "rejected"}
                ),
            )
        )
    )
    linked_act_ids = {act_id for act_id, _ in relation_pairs}
    document_ids_by_linked_act: dict[UUID, set[UUID]] = {}
    for act_id, document_id in relation_pairs:
        if document_id in documents_by_id:
            document_ids_by_linked_act.setdefault(act_id, set()).add(document_id)
    if linked_act_ids:
        linked_acts = list(
            session.scalars(select(LegalActRow).where(LegalActRow.id.in_(linked_act_ids)))
        )
        clinic_act_external_ids.update(act.external_id for act in linked_acts)
        for act in linked_acts:
            documents_by_act.setdefault(act.external_id, set()).update(
                document_ids_by_linked_act.get(act.id, set())
            )

    organization_proposal_pairs = list(
        session.execute(
            select(DocumentChangeProposalRow, ClinicDocumentRow)
            .join(ClinicDocumentRow, ClinicDocumentRow.id == DocumentChangeProposalRow.document_id)
            .where(
                ClinicDocumentRow.organization_id == organization_id,
                ClinicDocumentRow.archived_at.is_(None),
            )
            .order_by(DocumentChangeProposalRow.created_at.desc())
        )
    )
    proposals_by_publication: dict[UUID, list[tuple[DocumentChangeProposalRow, ClinicDocumentRow]]]
    proposals_by_publication = {}
    for proposal, document in organization_proposal_pairs:
        proposals_by_publication.setdefault(proposal.publication_id, []).append(
            (proposal, document)
        )
    pending_by_publication = {
        publication_id: [
            (proposal, document)
            for proposal, document in proposals
            if proposal.status == "pending"
        ]
        for publication_id, proposals in proposals_by_publication.items()
    }
    review_rows = list(
        session.scalars(
            select(DocumentImpactReviewRow)
            .where(DocumentImpactReviewRow.organization_id == organization_id)
            .order_by(DocumentImpactReviewRow.created_at, DocumentImpactReviewRow.id)
        )
    )
    latest_reviews: dict[UUID, DocumentImpactReviewRow] = {}
    for review in review_rows:
        latest_reviews[review.analysis_result_id] = review

    publications = list(session.scalars(select(PublicationRow)))
    attention_by_publication: dict[UUID, DashboardAttentionItem] = {}
    for publication in publications:
        metadata = publication.source_metadata or {}
        analysis = metadata.get("change_analysis") or {}
        all_organization_proposals = proposals_by_publication.get(publication.id, [])
        pending = pending_by_publication.get(publication.id, [])
        document_ids = {document.id for _, document in pending}
        potential_documents: dict[UUID, ClinicDocumentRow] = {}
        has_organization_impacts = False
        for impact in metadata.get("document_impacts", []):
            if not isinstance(impact, dict):
                continue
            try:
                document_id = UUID(str(impact.get("document_id", "")))
            except ValueError:
                continue
            document = documents_by_id.get(document_id)
            if document is None:
                continue
            has_organization_impacts = True
            if impact.get("impact_status") != "needs_review" and impact.get(
                "change_status"
            ) != "potentially_affected":
                continue
            version_id_raw = impact.get("document_version_id")
            try:
                version_id = UUID(str(version_id_raw))
            except ValueError:
                version_id = None
            result_id = (
                impact_result_id(publication.id, document_id, version_id)
                if version_id is not None
                else None
            )
            review = latest_reviews.get(result_id) if result_id else None
            if review is None or review.decision != "no_issue_found":
                # A decision to change a process or request more information leaves an
                # unfinished operational question. Document edits close only after DOCX approval.
                if review and review.decision == "document_change_required":
                    accepted = any(
                        proposal.status == "accepted"
                        and proposal.document_id == document_id
                        and proposal.base_version_id == version_id
                        for proposal, _ in all_organization_proposals
                    )
                    if accepted:
                        continue
                potential_documents[document_id] = document

        related_act_ids = set(metadata.get("candidate_act_external_ids") or [])
        related_act_ids.update(metadata.get("prefilter_candidate_act_external_ids") or [])
        affected_act_external_id = analysis.get("affected_act_external_id")
        if affected_act_external_id:
            related_act_ids.add(affected_act_external_id)
        for mention in metadata.get("detected_act_mentions", []):
            if isinstance(mention, dict) and mention.get("relation_role") in {
                "amendment_target",
                "uncertain_reference",
            }:
                external_id = mention.get("act_external_id")
                if external_id:
                    related_act_ids.add(external_id)
        if publication.affected_act_id:
            related_act = session.get(LegalActRow, publication.affected_act_id)
            if related_act:
                related_act_ids.add(related_act.external_id)

        classification = analysis.get("classification")
        relevant_publication_review = bool(
            clinic_act_external_ids.intersection(related_act_ids)
            and classification != "not_relevant"
            and (
                metadata.get("analysis_status") != "completed"
                or classification == "insufficient_information"
                or (
                    classification == "change_detected"
                    and not all_organization_proposals
                    and not has_organization_impacts
                )
                or metadata.get("document_proposal_error")
            )
        )
        if not pending and not potential_documents and not relevant_publication_review:
            continue

        document_ids.update(potential_documents)
        if relevant_publication_review:
            for external_id in clinic_act_external_ids.intersection(related_act_ids):
                document_ids.update(documents_by_act.get(external_id, set()))
        pending_document_ids = {document.id for _, document in pending}
        selected_documents = [
            documents_by_id[item] for item in document_ids if item in documents_by_id
        ]
        selected_documents.sort(key=lambda document: document.title.casefold())
        selected_proposals = [proposal for proposal, _ in pending]
        detected_at = max(
            [_as_utc(publication.detected_at)]
            + [_as_utc(proposal.created_at) for proposal in selected_proposals]
        )
        action_parts = []
        if selected_proposals:
            action_parts.append(
                f"Проверьте и решите по предложениям: {len(selected_proposals)}."
            )
        if potential_documents:
            action_parts.append(
                f"Оцените потенциальную применимость для документов: "
                f"{len(potential_documents)}. Это не подтверждённое нарушение."
            )
        if relevant_publication_review:
            action_parts.append("Проверьте нормативный анализ публикации.")
        title = (
            metadata.get("official_title")
            or publication.external_id
            or "Нормативная публикация"
        )
        attention_by_publication[publication.id] = DashboardAttentionItem(
            id=f"publication:{publication.id}",
            type="regulatory_event",
            title=title,
            action=" ".join(action_parts),
            status="pending_review" if selected_proposals else "needs_review",
            detected_at=detected_at,
            priority=None,
            publication_id=publication.id,
            document_ids=[document.id for document in selected_documents],
            proposal_ids=[proposal.id for proposal in selected_proposals],
            links=DashboardLinks(
                publication=DashboardRelatedLink(
                    id=publication.id,
                    title=title,
                    href=f"/api/publications/{publication.id}",
                ),
                documents=[
                    DashboardRelatedLink(
                        id=document.id,
                        title=document.title,
                        href=f"/api/documents/{document.id}",
                        status=(
                            "proposal_pending"
                            if document.id in pending_document_ids
                            else "potentially_affected"
                            if document.id in potential_documents
                            else "linked_to_changed_act"
                        ),
                        description=(
                            "Есть предложение, ожидающее решения человека."
                            if document.id in pending_document_ids
                            else "Потенциальная применимость не означает подтверждённое нарушение."
                            if document.id in potential_documents
                            else "Документ связан с актом, затронутым публикацией."
                        ),
                    )
                    for document in selected_documents
                ],
                proposals=[
                    DashboardRelatedLink(
                        id=proposal.id,
                        title=f"Предложение: {document.title}",
                        href=f"/api/proposals/{proposal.id}",
                    )
                    for proposal, document in pending
                ],
            ),
        )

    attention_items = sorted(
        attention_by_publication.values(),
        key=lambda item: _as_utc(item.detected_at),
        reverse=True,
    )

    category_counts: Counter[str] = Counter()
    for act in session.scalars(select(LegalActRow)):
        category_counts.update(set(act.categories or []))
    available_areas = [
        DashboardCoverageArea(
            id=category,
            label=_CATEGORY_LABELS.get(category, "Другие требования"),
            act_count=count,
        )
        for category, count in sorted(category_counts.items())
    ]

    source_checks_completed = len(
        list(
            session.scalars(
                select(SourceCheckRow.id).where(
                    SourceCheckRow.finished_at.is_not(None),
                    SourceCheckRow.finished_at >= start,
                    SourceCheckRow.finished_at < now,
                )
            )
        )
    )

    recent_publications = list(
        session.scalars(
            select(PublicationRow).where(
                PublicationRow.detected_at >= start,
                PublicationRow.detected_at < now,
            )
        )
    )
    unique_publications = {
        (publication.source_name, publication.external_id or publication.dedup_key): publication
        for publication in recent_publications
    }
    potentially_applicable_changes = {
        (publication.source_name, publication.external_id or publication.dedup_key)
        for publication in unique_publications.values()
        if (publication.source_metadata or {}).get("analysis_status") == "completed"
        and ((publication.source_metadata or {}).get("change_analysis") or {}).get(
            "classification"
        )
        == "change_detected"
        and ((publication.source_metadata or {}).get("change_analysis") or {}).get(
            "affected_act_external_id"
        )
    }

    proposals_prepared = len(
        list(
            session.scalars(
                select(DocumentChangeProposalRow.id)
                .join(
                    ClinicDocumentRow,
                    ClinicDocumentRow.id == DocumentChangeProposalRow.document_id,
                )
                .where(
                    ClinicDocumentRow.organization_id == organization_id,
                    DocumentChangeProposalRow.created_at >= start,
                    DocumentChangeProposalRow.created_at < now,
                )
            )
        )
    )
    proposals_approved = len(
        list(
            session.scalars(
                select(DocumentChangeProposalRow.id)
                .join(
                    ClinicDocumentRow,
                    ClinicDocumentRow.id == DocumentChangeProposalRow.document_id,
                )
                .where(
                    ClinicDocumentRow.organization_id == organization_id,
                    DocumentChangeProposalRow.status == "accepted",
                    DocumentChangeProposalRow.decided_at >= start,
                    DocumentChangeProposalRow.decided_at < now,
                )
            )
        )
    )
    document_versions_created = len(
        list(
            session.scalars(
                select(ClinicDocumentVersionRow.id)
                .join(
                    ClinicDocumentRow,
                    ClinicDocumentRow.id == ClinicDocumentVersionRow.document_id,
                )
                .where(
                    ClinicDocumentRow.organization_id == organization_id,
                    ClinicDocumentVersionRow.created_at >= start,
                    ClinicDocumentVersionRow.created_at < now,
                )
            )
        )
    )

    return DashboardOverview(
        generated_at=now,
        attention=DashboardAttention(
            items=attention_items[offset : offset + limit],
            total=len(attention_items),
            limit=limit,
            offset=offset,
        ),
        compliance=DashboardCompliance(
            status="not_assessed",
            message=(
                "Общая готовность клиники к проверке пока не оценивается. "
                "Ниже перечислены направления, за изменениями в которых следит система."
            ),
            available_areas=available_areas,
        ),
        activity_30d=DashboardActivity30d(
            period=DashboardPeriod(start=start, end=now),
            source_checks_completed=source_checks_completed,
            publications_processed=len(unique_publications),
            potentially_applicable_changes=len(potentially_applicable_changes),
            proposals_prepared=proposals_prepared,
            proposals_approved=proposals_approved,
            document_versions_created=document_versions_created,
        ),
    )


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
