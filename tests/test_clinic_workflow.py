from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from regulations import clinic_workflow
from regulations.clinic_workflow import (
    DEMO_ACT_ID,
    DEMO_DOCUMENT_TEXT,
    ProposalConflictError,
    create_document_proposals,
    decide_document_proposal,
    seed_demo_data,
)
from regulations.infrastructure import document_processing
from regulations.infrastructure.docx_files import extract_docx_text
from regulations.infrastructure.models import (
    ClinicDocumentRow,
    ClinicDocumentVersionRow,
    DocumentChangeProposalRow,
    PublicationRow,
)

LIVE_659_FIXTURE = Path(__file__).parent / "fixtures" / "llm" / "routerai_live_659.json"


def _publication(session):
    quote = (
        "2. Правила предоставления медицинскими организациями платных медицинских услуг, "
        "утвержденные указанным постановлением, признать утратившими силу."
    )
    row = PublicationRow(
        id=uuid4(),
        source_name="pravo_rss",
        external_id="0001202606010083",
        dedup_key="id:0001202606010083",
        kind="amendment",
        link_state="needs_review",
        affected_act_id=None,
        source_url="http://publication.pravo.gov.ru/document/0001202606010083",
        published_on=None,
        effective_on=None,
        artifact_sha256="a" * 64,
        artifact_path="data/test.pdf",
        detected_at=datetime.now(UTC),
        processing_state="needs_review",
        source_metadata={
            "official_title": "Постановление Правительства РФ № 659",
            "change_analysis": {
                "affected_act_external_id": DEMO_ACT_ID,
                "affected_act_title": "Постановление Правительства РФ № 736",
                "change_nature": "amendment",
                "summary": "Изменяется порядок оказания платных услуг.",
                "change_basis": "Пункт 2 приложения прямо отменяет утверждённые Правила.",
                "source_facts": [
                    {
                        "kind": "repealed_provision",
                        "fact": "В цитате прямо указано признание Правил утратившими силу.",
                        "quote": quote,
                        "page": 18,
                        "publication_url": "http://publication.pravo.gov.ru/document/0001202606010083",
                    }
                ],
                "historical_comparison": {"complete": False},
                "status": "needs_review",
                "publication_url": "http://publication.pravo.gov.ru/document/0001202606010083",
                "source_quotes": [
                    {
                        "quote": quote,
                        "page": 18,
                        "publication_url": "http://publication.pravo.gov.ru/document/0001202606010083",
                    }
                ],
            },
        },
    )
    session.add(row)
    session.flush()
    return row


def _proposal_result():
    return {
        "change_status": "requires_change",
        "change_basis_type": "confirmed_contradiction",
        "impact_summary": "Документ описывает процесс, изменённый нормативным актом.",
        "needs_review": True,
        "before_text": (
            "До начала обслуживания администратор знакомит потребителя с правилами "
            "оказания платных медицинских услуг и фиксирует факт ознакомления."
        ),
        "proposed_text": (
            "До начала обслуживания администратор знакомит потребителя с действующими "
            "правилами оказания платных медицинских услуг, фиксирует факт ознакомления "
            "и использует актуальную форму договора."
        ),
        "rationale": (
            "Привести внутренний порядок в соответствие с изменением правил; проверьте "
            "актуальную форму договора по первоисточнику."
        ),
        "source_quote_indexes": [0],
        "source_fact_indexes": [0],
    }


def test_seeded_document_proposal_accepts_into_new_immutable_version(runtime, monkeypatch):
    session, _, artifact_store = runtime
    _, document = seed_demo_data(session, artifact_store)
    publication = _publication(session)
    calls = []

    def fake_openrouter(system, payload):
        calls.append(payload)
        return _proposal_result()

    monkeypatch.setattr(clinic_workflow, "openai_compatible_json", fake_openrouter)
    proposals = create_document_proposals(session, publication, artifact_store)
    session.commit()

    assert len(proposals) == 1
    proposal = proposals[0]
    assert proposal.status == "pending"
    assert proposal.before_text in DEMO_DOCUMENT_TEXT
    assert proposal.source_excerpt[0]["page"] == 18
    assert calls[0]["publication"]["id"] == publication.external_id
    assert calls[0]["document_text"]
    assert calls[0]["source_quotes"][0]["publication_url"].endswith(publication.external_id)
    assert calls[0]["known_limitations"]
    impact = publication.source_metadata["document_impacts"][0]
    assert impact["impact_status"] == "affected"
    assert impact["change_status"] == "requires_change"
    assert create_document_proposals(session, publication, artifact_store)[0].id == proposal.id
    assert len(calls) == 1

    version = decide_document_proposal(session, proposal.id, accept=True, decision_note="Проверено")
    session.commit()
    versions = list(
        session.scalars(
            select(ClinicDocumentVersionRow)
            .where(ClinicDocumentVersionRow.document_id == document.id)
            .order_by(ClinicDocumentVersionRow.version_number)
        )
    )

    assert proposal.status == "accepted"
    assert proposal.decision_note == "Проверено"
    assert version.version_number == 2
    original_docx = Path(versions[0].docx_path).read_bytes()
    assert versions[0].content == extract_docx_text(original_docx)
    assert versions[0].docx_sha256 == hashlib.sha256(original_docx).hexdigest()
    approved_docx = Path(versions[1].docx_path).read_bytes()
    assert versions[1].docx_sha256 == hashlib.sha256(approved_docx).hexdigest()
    assert versions[1].content_sha256 == hashlib.sha256(versions[1].content.encode()).hexdigest()
    assert "действующими правилами" in versions[1].content
    with pytest.raises(ProposalConflictError):
        decide_document_proposal(session, proposal.id, accept=True)


def test_rejection_keeps_document_version_unchanged(runtime, monkeypatch):
    session, _, artifact_store = runtime
    _, document = seed_demo_data(session, artifact_store)
    publication = _publication(session)
    monkeypatch.setattr(
        clinic_workflow,
        "openai_compatible_json",
        lambda system, payload: _proposal_result(),
    )
    proposal = create_document_proposals(session, publication, artifact_store)[0]

    assert (
        decide_document_proposal(
            session, proposal.id, accept=False, decision_note="Нужно заключение юриста"
        )
        is None
    )
    session.commit()

    versions = list(
        session.scalars(
            select(ClinicDocumentVersionRow).where(
                ClinicDocumentVersionRow.document_id == document.id
            )
        )
    )
    assert proposal.status == "rejected"
    assert proposal.decided_at is not None
    assert proposal.decision_note == "Нужно заключение юриста"
    assert len(versions) == 1
    source_docx = Path(versions[0].docx_path).read_bytes()
    assert versions[0].content == extract_docx_text(source_docx)
    assert versions[0].docx_sha256 == hashlib.sha256(source_docx).hexdigest()


def test_model_can_report_no_applicable_change_without_creating_proposal(runtime, monkeypatch):
    session, _, artifact_store = runtime
    seed_demo_data(session, artifact_store)
    publication = _publication(session)
    monkeypatch.setattr(
        clinic_workflow,
        "openai_compatible_json",
        lambda system, payload: {
            "impact_status": "not_affected",
            "impact_summary": "Изменённый пункт не относится к процедурам этого документа.",
            "needs_review": True,
            "before_text": "",
            "proposed_text": "",
        },
    )

    assert create_document_proposals(session, publication, artifact_store) == []
    assert publication.source_metadata["document_impacts"][0]["impact_status"] == "not_affected"
    assert publication.source_metadata["document_impacts"][0]["needs_review"] is True


def test_proposal_failure_saves_safe_provider_diagnostic(runtime, monkeypatch):
    session, _, artifact_store = runtime
    seed_demo_data(session, artifact_store)
    publication = _publication(session)
    publication.source_metadata = {
        **publication.source_metadata,
        "analysis_status": "completed",
    }

    def payment_error(system, payload):
        raise RuntimeError("LLM request failed with HTTP 402")

    monkeypatch.setattr(clinic_workflow, "openai_compatible_json", payment_error)
    proposals = clinic_workflow.prepare_proposals_after_source_analysis(
        session, publication, artifact_store
    )

    assert proposals == []
    assert publication.source_metadata["document_proposal_error"] == {
        "code": "LLM_HTTP_402",
        "message": (
            "LLM-провайдер отклонил запрос (HTTP 402). Проверьте оплату, лимит "
            "и доступ API-ключа."
        ),
    }


def test_saved_routerai_general_rules_reference_is_only_potentially_affected(
    runtime, monkeypatch
):
    fixture = json.loads(LIVE_659_FIXTURE.read_text(encoding="utf-8"))
    session, _, artifact_store = runtime
    _, document = seed_demo_data(session, artifact_store)
    publication = _publication(session)
    monkeypatch.setattr(
        document_processing,
        "openai_compatible_json",
        lambda system, payload: fixture["analysis_response"],
    )
    analysis = document_processing.analyze_with_llm(
        publication_title=fixture["publication"]["title"],
        publication_url=fixture["publication"]["url"],
        publication_id=fixture["publication"]["id"],
        candidate_acts=fixture["candidate_acts"],
        text=fixture["ocr_text"],
        mentions=fixture["detected_number_mentions"],
        known_limitations=fixture["known_limitations"],
    )
    publication.source_metadata = {
        **publication.source_metadata,
        "change_analysis": analysis,
    }
    second_stage_payloads = []

    def replay_saved_proposal(system, payload):
        second_stage_payloads.append(payload)
        return fixture["proposal_response"]

    monkeypatch.setattr(clinic_workflow, "openai_compatible_json", replay_saved_proposal)
    base_version = session.scalar(
        select(ClinicDocumentVersionRow).where(
            ClinicDocumentVersionRow.document_id == document.id
        )
    )
    original_docx = Path(base_version.docx_path).read_bytes()
    original_digest = hashlib.sha256(original_docx).hexdigest()

    assert "№ 736" not in base_version.content
    assert create_document_proposals(session, publication, artifact_store) == []

    impact = publication.source_metadata["document_impacts"][0]
    assert impact["impact_status"] == "affected"
    assert impact["change_status"] == "potentially_affected"
    assert impact["needs_review"] is True
    assert "не доказывает, что эта общая формулировка устарела" in impact["impact_summary"]
    forwarded_facts = second_stage_payloads[0]["source_facts"]
    assert forwarded_facts == analysis["source_facts"]
    assert {fact.get("date") for fact in forwarded_facts} >= {"2026-09-01", "2031-09-01"}
    assert second_stage_payloads[0]["historical_comparison"]["complete"] is False
    assert Path(base_version.docx_path).read_bytes() == original_docx
    assert hashlib.sha256(Path(base_version.docx_path).read_bytes()).hexdigest() == original_digest
    assert (
        session.scalar(
            select(DocumentChangeProposalRow).where(
                DocumentChangeProposalRow.publication_id == publication.id
            )
        )
        is None
    )


def test_general_rule_reference_cannot_qualify_as_explicit_obsolete_citation(runtime, monkeypatch):
    session, _, artifact_store = runtime
    seed_demo_data(session, artifact_store)
    publication = _publication(session)
    result = _proposal_result()
    result["change_basis_type"] = "explicit_repealed_reference"
    monkeypatch.setattr(clinic_workflow, "openai_compatible_json", lambda system, payload: result)

    assert create_document_proposals(session, publication, artifact_store) == []
    impact = publication.source_metadata["document_impacts"][0]
    assert impact["impact_status"] == "affected"
    assert impact["change_status"] == "potentially_affected"
    assert "прямой ссылки" in impact["impact_summary"]


def test_missing_prepared_file_does_not_create_approved_version(runtime, monkeypatch):
    session, _, artifact_store = runtime
    _, document = seed_demo_data(session, artifact_store)
    publication = _publication(session)
    monkeypatch.setattr(
        clinic_workflow,
        "openai_compatible_json",
        lambda system, payload: _proposal_result(),
    )
    proposal = create_document_proposals(session, publication, artifact_store)[0]
    Path(proposal.prepared_docx_path).unlink()

    with pytest.raises(ValueError, match="не утверждена"):
        decide_document_proposal(session, proposal.id, accept=True)

    assert proposal.status == "pending"
    assert list(
        session.scalars(
            select(ClinicDocumentVersionRow).where(
                ClinicDocumentVersionRow.document_id == document.id
            )
        )
    ) == [session.get(ClinicDocumentVersionRow, proposal.base_version_id)]


def test_demo_seed_is_idempotent(runtime):
    session, _, artifact_store = runtime
    seed_demo_data(session, artifact_store)
    session.commit()
    seed_demo_data(session, artifact_store)
    session.commit()
    assert session.scalar(select(ClinicDocumentRow.id)) is not None
    assert session.scalar(select(ClinicDocumentVersionRow.version_number)) == 1
    assert session.scalar(select(DocumentChangeProposalRow.id)) is None
