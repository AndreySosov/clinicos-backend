from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from api.app import create_app
from api.authentication import Principal
from api.routes.dashboard import get_dashboard_overview
from api.routes.impact_reviews import list_publication_impact_reviews, save_impact_review
from api.schemas import DocumentImpactReviewRequest
from regulations.infrastructure.models import (
    AuthSessionRow,
    Base,
    ClinicDocumentRow,
    ClinicDocumentVersionRow,
    LegalActRow,
    OrganizationRow,
    PublicationRow,
    UserRow,
)


def test_impact_review_history_tenant_isolation_and_dashboard_lifecycle():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    token_a, token_b = "impact-review-a", "impact-review-b"
    organization_a, organization_b = uuid4(), uuid4()
    user_a, user_b = uuid4(), uuid4()
    now = datetime.now(UTC)
    with Session(engine) as session:
        session.add_all(
            [
                OrganizationRow(id=organization_a, name="Клиника 156 A", created_at=now),
                OrganizationRow(id=organization_b, name="Клиника 156 B", created_at=now),
                UserRow(
                    id=user_a,
                    organization_id=organization_a,
                    email="156-a@example.test",
                    password_hash="unused",
                    is_active=True,
                    created_at=now,
                ),
                UserRow(
                    id=user_b,
                    organization_id=organization_b,
                    email="156-b@example.test",
                    password_hash="unused",
                    is_active=True,
                    created_at=now,
                ),
            ]
        )
        for token, user_id in ((token_a, user_a), (token_b, user_b)):
            session.add(
                AuthSessionRow(
                    id=uuid4(),
                    user_id=user_id,
                    token_sha256=hashlib.sha256(token.encode()).hexdigest(),
                    expires_at=None,
                    revoked_at=None,
                    created_at=now,
                )
            )
        act = LegalActRow(
            id=uuid4(),
            external_id="156-ФЗ",
            title="Синтетический тестовый акт № 156-ФЗ",
            categories=["personal_data"],
        )
        session.add(act)
        session.flush()
        documents = []
        for suffix in ("A", "B"):
            document = ClinicDocumentRow(
                id=uuid4(),
                organization_id=organization_a,
                external_key=f"impact-156-{suffix}",
                title=f"Синтетический документ {suffix}",
                document_kind="internal",
                source_url=None,
                topic_tags=["personal_data"],
                regulatory_act_external_ids=[act.external_id],
                created_at=now,
            )
            session.add(document)
            session.flush()
            version = ClinicDocumentVersionRow(
                id=uuid4(),
                document_id=document.id,
                version_number=1,
                content=f"Синтетические условия {suffix}",
                content_sha256=("a" if suffix == "A" else "b") * 64,
                docx_path=None,
                docx_sha256=None,
                regulatory_analysis_status="completed_rules_only",
                regulatory_analysis_error=None,
                regulatory_analysis_result=None,
                created_at=now,
                change_reason="synthetic test",
            )
            session.add(version)
            session.flush()
            documents.append((document, version))
        publication = PublicationRow(
            id=uuid4(),
            source_name="synthetic_156_test",
            external_id="156-FZ-change",
            dedup_key="id:156-FZ-change",
            kind="amendment",
            link_state="needs_review",
            affected_act_id=act.id,
            source_url="https://example.test/156-fz-publication",
            published_on=None,
            effective_on=None,
            artifact_sha256="c" * 64,
            artifact_path="/tmp/synthetic-156.pdf",
            detected_at=now,
            processing_state="needs_review",
            source_metadata={
                "official_title": "Синтетическая публикация об изменениях к № 156-ФЗ",
                "analysis_status": "completed",
                "change_analysis": {
                    "classification": "change_detected",
                    "affected_act_external_id": act.external_id,
                },
                "document_impacts": [
                    {
                        "document_id": str(document.id),
                        "document_external_key": document.external_key,
                        "document_title": document.title,
                        "document_version_id": str(version.id),
                        "impact_status": "needs_review",
                        "change_status": "potentially_affected",
                        "impact_summary": "Нужно проверить способ получения согласия.",
                        "uncertainty_reason": "Нужен образ фактической формы согласия.",
                        "needs_review": True,
                        "publication_url": "https://example.test/156-fz-publication",
                        "source_facts": [],
                    }
                    for document, version in documents
                ],
            },
        )
        session.add(publication)
        session.commit()
        publication_id = publication.id
        document_ids = [document.id for document, _ in documents]

    app = create_app(engine)
    paths = app.openapi()["paths"]
    assert "/api/impact-reviews/publications/{publication_id}" in paths
    assert (
        "/api/impact-reviews/publications/{publication_id}/{analysis_result_id}"
        in paths
    )
    session = Session(engine)
    principal_a = Principal(user_a, organization_a, "156-a@example.test", uuid4())
    principal_b = Principal(user_b, organization_b, "156-b@example.test", uuid4())
    records = list_publication_impact_reviews(publication_id, session, principal_a)
    assert len(records) == 2
    result_by_document = {record["document_id"]: record for record in records}

    first_result = result_by_document[str(document_ids[0])]["analysis_result_id"]
    first_payload = DocumentImpactReviewRequest(
        decision="no_issue_found",
        rationale="По проверенным условиям несоответствие не подтверждено.",
        evidence_description="Проверена синтетическая форма согласия.",
        evidence_links=["https://example.test/consent-form"],
    )
    saved_first = save_impact_review(
        publication_id, UUID(first_result), first_payload, session, principal_a
    )
    first_history = saved_first["history"]
    assert len(first_history) == 1
    assert first_history[0]["reviewer_user_id"] == str(user_a)
    assert first_history[0]["decided_at"]
    assert first_history[0]["evidence_links"] == first_payload.evidence_links
    assert save_impact_review(
        publication_id, UUID(first_result), first_payload, session, principal_a
    )["history"] == first_history
    stored_publication = session.get(PublicationRow, publication_id)
    stored_publication.source_metadata = {
        **stored_publication.source_metadata,
        "document_impacts": [
            impact
            for impact in stored_publication.source_metadata["document_impacts"]
            if impact["document_id"] != str(document_ids[0])
        ],
    }
    session.commit()
    historical = list_publication_impact_reviews(publication_id, session, principal_a)
    retained_first = next(
        item for item in historical if item["document_id"] == str(document_ids[0])
    )
    assert retained_first["impact"] is None
    assert retained_first["history"] == first_history

    second_result = result_by_document[str(document_ids[1])]["analysis_result_id"]
    process_payload = DocumentImpactReviewRequest(
        decision="process_change_required",
        rationale="Нужно изменить фактический порядок выдачи согласия.",
        evidence_links=[],
    )
    save_impact_review(
        publication_id, UUID(second_result), process_payload, session, principal_a
    )
    overview = get_dashboard_overview(session, principal_a, limit=50, offset=0)
    assert overview.attention.total == 1
    assert overview.attention.items[0].document_ids == [document_ids[1]]

    assert list_publication_impact_reviews(publication_id, session, principal_b) == []
    try:
        save_impact_review(
            publication_id, UUID(second_result), process_payload, session, principal_b
        )
    except LookupError as exc:
        assert str(exc) == "Результат влияния не найден"
    else:
        raise AssertionError("Cross-organization decision should be denied")

    closed_response = save_impact_review(
        publication_id,
        UUID(second_result),
        DocumentImpactReviewRequest(
            decision="no_issue_found",
            rationale="После проверки документов процесса несоответствие не подтверждено.",
            evidence_links=[],
        ),
        session,
        principal_a,
    )
    assert len(closed_response["history"]) == 2
    assert get_dashboard_overview(session, principal_a, limit=50, offset=0).attention.total == 0
    session.close()
    engine.dispose()
