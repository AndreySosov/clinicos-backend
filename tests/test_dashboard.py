from __future__ import annotations

import json
import socket
import threading
import time
from datetime import UTC, datetime, timedelta
from urllib.request import Request, urlopen
from uuid import uuid4

import uvicorn
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from api.app import create_app
from api.authentication import Principal, create_access_session
from api.routes.dashboard import get_dashboard_overview
from regulations.infrastructure.models import (
    Base,
    ClinicDocumentRegulatoryLinkRow,
    ClinicDocumentRow,
    ClinicDocumentVersionRow,
    DocumentChangeProposalRow,
    LegalActRow,
    OrganizationRow,
    PublicationRow,
    SourceCheckRow,
    UserRow,
)

ACT_ID = "2023-05-11-736"


def _organization(session, name: str) -> OrganizationRow:
    row = OrganizationRow(id=uuid4(), name=name, created_at=datetime.now(UTC))
    session.add(row)
    session.flush()
    return row


def _act(session) -> LegalActRow:
    row = LegalActRow(
        id=uuid4(),
        external_id=ACT_ID,
        title="Постановление Правительства РФ от 11.05.2023 № 736",
        categories=["medical_general", "consumer_protection"],
    )
    session.add(row)
    session.flush()
    return row


def _document(session, organization_id, act_external_id: str, suffix: str, created_at):
    document = ClinicDocumentRow(
        id=uuid4(),
        organization_id=organization_id,
        external_key=f"dashboard-{suffix}",
        title=f"Синтетический документ {suffix}",
        document_kind="internal",
        source_url=None,
        topic_tags=["medical_general"],
        regulatory_act_external_ids=[act_external_id],
        created_at=created_at,
    )
    session.add(document)
    session.flush()
    version = ClinicDocumentVersionRow(
        id=uuid4(),
        document_id=document.id,
        version_number=1,
        content=f"Тестовый текст документа {suffix}.",
        content_sha256=(suffix[:1].lower() or "a") * 64,
        docx_path=None,
        docx_sha256=None,
        regulatory_analysis_status="completed_rules_only",
        regulatory_analysis_error=None,
        regulatory_analysis_result=None,
        created_at=created_at,
        change_reason="test fixture",
    )
    session.add(version)
    session.flush()
    return document, version


def _publication(session, act, external_id: str, metadata: dict, detected_at):
    row = PublicationRow(
        id=uuid4(),
        source_name="dashboard_fixture",
        external_id=external_id,
        dedup_key=f"id:{external_id}",
        kind="amendment",
        link_state="needs_review",
        affected_act_id=act.id,
        source_url=f"https://example.test/publications/{external_id}",
        published_on=None,
        effective_on=None,
        artifact_sha256="a" * 64,
        artifact_path=f"/tmp/{external_id}.pdf",
        detected_at=detected_at,
        processing_state="needs_review",
        source_metadata=metadata,
    )
    session.add(row)
    session.flush()
    return row


def _proposal(session, publication, document, version, created_at, *, status="pending"):
    row = DocumentChangeProposalRow(
        id=uuid4(),
        publication_id=publication.id,
        document_id=document.id,
        base_version_id=version.id,
        before_text="before",
        proposed_text="after",
        rationale="Synthetic dashboard test basis.",
        source_excerpt=[],
        prepared_docx_path="/tmp/prepared.docx",
        prepared_docx_sha256="b" * 64,
        additional_outputs=None,
        status=status,
        created_at=created_at,
        decided_at=created_at if status != "pending" else None,
        decided_by_user_id=None,
        decision_note=None,
    )
    session.add(row)
    session.flush()
    return row


def _principal(organization_id) -> Principal:
    return Principal(
        user_id=uuid4(),
        organization_id=organization_id,
        email="dashboard@example.test",
        session_id=uuid4(),
    )


def test_overview_groups_event_and_keeps_tenant_data_separate(runtime):
    session, _, _ = runtime
    now = datetime.now(UTC)
    event_time = now - timedelta(days=2)
    organization = _organization(session, "Dashboard clinic A")
    other_organization = _organization(session, "Dashboard clinic B")
    act = _act(session)
    first_doc, first_version = _document(session, organization.id, ACT_ID, "A", event_time)
    second_doc, second_version = _document(session, organization.id, ACT_ID, "B", event_time)
    other_doc, other_version = _document(
        session, other_organization.id, ACT_ID, "C", event_time
    )
    for document, version in (
        (first_doc, first_version),
        (second_doc, second_version),
        (other_doc, other_version),
    ):
        session.add(
            ClinicDocumentRegulatoryLinkRow(
                id=uuid4(),
                organization_id=document.organization_id,
                document_id=document.id,
                document_version_id=version.id,
                act_id=act.id,
                legal_act_version_id=None,
                status="explicit_reference",
                method="rules",
                reference_text="Постановление № 736",
                article_refs=[],
                document_excerpt=version.content,
                legal_basis=None,
                explanation="Synthetic explicit link.",
                uncertainty=None,
                dedupe_key=(str(document.id).replace("-", "") + "0")[:64],
                created_at=event_time,
            )
        )
    publication = _publication(
        session,
        act,
        "event-659",
        {
            "official_title": "Постановление № 659",
            "analysis_status": "completed",
            "change_analysis": {
                "classification": "change_detected",
                "affected_act_external_id": ACT_ID,
            },
            "document_impacts": [
                {
                    "document_id": str(first_doc.id),
                    "impact_status": "affected",
                    "change_status": "requires_change",
                },
                {
                    "document_id": str(second_doc.id),
                    "impact_status": "needs_review",
                    "change_status": "potentially_affected",
                },
                {
                    "document_id": str(other_doc.id),
                    "impact_status": "needs_review",
                    "change_status": "potentially_affected",
                },
            ],
        },
        event_time,
    )
    first_proposal = _proposal(
        session, publication, first_doc, first_version, event_time
    )
    other_proposal = _proposal(
        session, publication, other_doc, other_version, event_time
    )
    session.flush()

    overview = get_dashboard_overview(session, _principal(organization.id), limit=50, offset=0)
    assert overview.attention.total == 1
    item = overview.attention.items[0]
    assert item.publication_id == publication.id
    assert set(item.document_ids) == {first_doc.id, second_doc.id}
    assert item.proposal_ids == [first_proposal.id]
    assert other_proposal.id not in item.proposal_ids
    assert "не подтверждённое нарушение" in item.action
    assert all(link.id != other_doc.id for link in item.links.documents)

    other_overview = get_dashboard_overview(
        session, _principal(other_organization.id), limit=50, offset=0
    )
    assert other_overview.attention.total == 1
    assert other_overview.attention.items[0].document_ids == [other_doc.id]
    assert other_overview.attention.items[0].proposal_ids == [other_proposal.id]


def test_accepted_proposal_leaves_active_attention(runtime):
    session, _, _ = runtime
    now = datetime.now(UTC)
    organization = _organization(session, "Dashboard decision clinic")
    act = _act(session)
    document, version = _document(session, organization.id, ACT_ID, "decision", now)
    publication = _publication(
        session,
        act,
        "decision-event",
        {
            "official_title": "Decision event",
            "analysis_status": "completed",
            "change_analysis": {
                "classification": "change_detected",
                "affected_act_external_id": ACT_ID,
            },
            "document_impacts": [],
        },
        now,
    )
    proposal = _proposal(session, publication, document, version, now)
    session.flush()
    assert (
        get_dashboard_overview(
            session, _principal(organization.id), limit=50, offset=0
        ).attention.total
        == 1
    )

    proposal.status = "accepted"
    proposal.decided_at = datetime.now(UTC)
    session.flush()
    accepted = get_dashboard_overview(
        session, _principal(organization.id), limit=50, offset=0
    )
    assert accepted.attention.total == 0


def test_activity_metrics_use_rolling_30_days_and_unique_records(runtime):
    session, _, _ = runtime
    now = datetime.now(UTC)
    organization = _organization(session, "Dashboard activity clinic")
    act = _act(session)
    document, version = _document(
        session, organization.id, ACT_ID, "activity", now - timedelta(days=10)
    )
    current_publication = _publication(
        session,
        act,
        "recent-659",
        {
            "analysis_status": "completed",
            "change_analysis": {
                "classification": "change_detected",
                "affected_act_external_id": ACT_ID,
            },
        },
        now - timedelta(days=5),
    )
    _publication(
        session,
        act,
        "old-659",
        {"analysis_status": "completed"},
        now - timedelta(days=31),
    )
    session.add(
        SourceCheckRow(
            id=uuid4(),
            source_name="dashboard_fixture",
            status="checked_no_changes",
            started_at=now - timedelta(days=3, minutes=5),
            finished_at=now - timedelta(days=3),
            publication_count=0,
            coverage_state="complete",
        )
    )
    session.add(
        SourceCheckRow(
            id=uuid4(),
            source_name="dashboard_fixture",
            status="failed",
            started_at=now - timedelta(days=35),
            finished_at=now - timedelta(days=35),
            publication_count=0,
            coverage_state="unavailable",
        )
    )
    proposal = _proposal(
        session,
        current_publication,
        document,
        version,
        now - timedelta(days=4),
        status="accepted",
    )
    proposal.decided_at = now - timedelta(days=2)
    session.flush()

    overview = get_dashboard_overview(
        session, _principal(organization.id), limit=50, offset=0
    )
    metrics = overview.activity_30d
    assert metrics.source_checks_completed == 1
    assert metrics.publications_processed == 1
    assert metrics.potentially_applicable_changes == 1
    assert metrics.proposals_prepared == 1
    assert metrics.proposals_approved == 1
    assert metrics.document_versions_created == 1
    assert metrics.period.rule == "rolling_30_days_start_inclusive_end_exclusive"


def test_empty_dashboard_and_registered_openapi_route(runtime):
    session, _, _ = runtime
    organization = _organization(session, "Empty dashboard clinic")
    overview = get_dashboard_overview(
        session, _principal(organization.id), limit=50, offset=0
    )
    assert overview.attention.items == []
    assert overview.attention.total == 0
    assert overview.compliance.status == "not_assessed"
    assert overview.activity_30d.publications_processed == 0

    app: FastAPI = create_app(session.get_bind())
    path = app.openapi()["paths"]["/api/dashboard/overview"]["get"]
    assert path["responses"]["200"]["content"]["application/json"]["schema"]


def test_dashboard_coverage_areas_include_user_facing_labels(runtime):
    session, _, _ = runtime
    organization = _organization(session, "Coverage labels clinic")
    _act(session)

    overview = get_dashboard_overview(
        session, _principal(organization.id), limit=50, offset=0
    )

    labels = {area.id: area.label for area in overview.compliance.available_areas}
    assert labels["medical_general"] == "Медицинская деятельность"
    assert labels["consumer_protection"] == "Защита прав потребителей"
    assert "backend" not in overview.compliance.message.casefold()


def test_dashboard_overview_http_contract(tmp_path, monkeypatch):
    monkeypatch.setenv("CLINICOS_DATA_DIR", str(tmp_path))
    engine = create_engine(f"sqlite:///{tmp_path / 'dashboard-http.sqlite3'}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        organization = _organization(session, "Dashboard HTTP clinic")
        user = UserRow(
            id=uuid4(),
            organization_id=organization.id,
            email="dashboard-http@example.test",
            password_hash="unused-test-hash",
            is_active=True,
            created_at=datetime.now(UTC),
        )
        session.add(user)
        session.flush()
        token = create_access_session(session, user)
        session.commit()

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(engine),
            host="127.0.0.1",
            port=port,
            log_level="critical",
            access_log=False,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started
        request = Request(
            f"http://127.0.0.1:{port}/api/dashboard/overview",
            headers={"Authorization": f"Bearer {token}"},
        )
        with urlopen(request, timeout=5) as response:
            body = json.loads(response.read())
            assert response.status == 200
        assert body["attention"]["items"] == []
        assert body["compliance"]["status"] == "not_assessed"
        assert body["activity_30d"]["publications_processed"] == 0
    finally:
        server.should_exit = True
        thread.join(timeout=3)
        engine.dispose()
