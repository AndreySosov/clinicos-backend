from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from api.authentication import Principal
from api.routes.proposals import get_additional_output_docx
from regulations.clinic_workflow import (
    ProposalConflictError,
    _analysis_for_document_prompt,
    _save_document_link,
    analyze_document_regulatory_links,
    assess_document_impacts,
    create_document_proposals,
    decide_document_proposal,
    import_clinic_document,
    prepare_proposals_after_source_analysis,
)
from regulations.infrastructure.docx_files import (
    build_demo_docx,
    extract_docx_text,
)
from regulations.infrastructure.models import (
    ClinicDocumentRegulatoryLinkRow,
    ClinicDocumentRow,
    ClinicDocumentVersionRow,
    LegalActRow,
    OrganizationRow,
    PublicationRow,
    UserRow,
    WatchlistRow,
)

ROOT = Path(__file__).parents[1]
ACT_ID = "2006-07-27-152"


def test_document_prompt_excludes_full_historical_diff():
    analysis = {
        "summary": "Synthetic provision was added.",
        "historical_comparison": {
            "complete": True,
            "method": "unified_diff",
            "previous_sha256": "a" * 64,
            "current_sha256": "b" * 64,
            "diff": "entire legal act diff " * 20_000,
            "synthetic": True,
        },
    }

    prompt_analysis = _analysis_for_document_prompt(analysis)

    assert prompt_analysis["historical_comparison"] == {
        "complete": True,
        "method": "unified_diff",
        "previous_sha256": "a" * 64,
        "current_sha256": "b" * 64,
        "synthetic": True,
    }
    assert len(json.dumps(prompt_analysis)) < 500
    assert len(analysis["historical_comparison"]["diff"]) > 300_000


def _act(session, external_id=ACT_ID, number="152-ФЗ", title=None, categories=None):
    row = LegalActRow(
        id=uuid4(),
        external_id=external_id,
        title=title or f"Федеральный закон от 27.07.2006 № {number} «О персональных данных»",
        act_type="Федеральный закон",
        number=number,
        adopted_on=date(2006, 7, 27),
        categories=categories or ["personal_data"],
        legal_status="in_force",
    )
    session.add(row)
    session.flush()
    return row


def _publication(tmp_path, act, content, facts):
    event_id = f"fixture-change-{uuid4().hex}"
    path = tmp_path / "synthetic-source.txt"
    path.write_text("Synthetic test source", encoding="utf-8")
    return PublicationRow(
        id=uuid4(),
        source_name="fixture",
        external_id=event_id,
        dedup_key=event_id,
        kind="regulation",
        link_state="needs_review",
        affected_act_id=act.id,
        source_url="https://example.test/fixture-change-1",
        artifact_sha256="a" * 64,
        artifact_path=str(path),
        detected_at=datetime.now(UTC),
        processing_state="completed",
        source_metadata={
            "official_title": "Synthetic amendment for testing",
            "analysis_status": "completed",
            "change_analysis": {
                "status": "needs_review",
                "affected_act_external_id": act.external_id,
                "affected_act_title": act.title,
                "source_quotes": [{"quote": facts[0]["quote"], "page": 1}],
                "source_facts": facts,
            },
        },
    )


def _impact_response(act, publication, version, status, *, excerpt="", fact_quote=""):
    return {
        "impact_status": status,
        "affected_act_external_id": act.external_id,
        "publication_external_id": publication.external_id,
        "document_version_id": str(version.id),
        "change_basis_type": "confirmed_contradiction" if status == "affected" else "none",
        "changed_provision": fact_quote,
        "source_fact_indexes": [0] if fact_quote else [],
        "document_excerpt": excerpt,
        "explanation": "Synthetic impact result for a local test.",
        "uncertainty_reason": "Insufficient confirmed basis" if status == "needs_review" else "",
    }


def test_replay_saved_llm_results_on_sanitized_documents(runtime, tmp_path):
    session, _, store = runtime
    report = json.loads(
        (ROOT / "local_tests/reports/estiline-llm-control-2026-12-11.json").read_text(
            encoding="utf-8"
        )
    )
    catalog = json.loads(
        (ROOT / "src/regulations/legal_act_catalog.json").read_text(encoding="utf-8")
    )["acts"]
    rows = {}
    for item in catalog:
        adopted_on = date.fromisoformat(item["adopted_on"]) if item.get("adopted_on") else None
        row = LegalActRow(
            id=uuid4(),
            external_id=item["id"],
            title=item["official_title"],
            act_type=item.get("act_type"),
            number=item.get("number"),
            adopted_on=adopted_on,
            issuing_authority=item.get("issuing_authority"),
            categories=item.get("categories", []),
            legal_status="in_force",
        )
        session.add(row)
        rows[item["id"]] = row
    organization = OrganizationRow(id=uuid4(), name="Fixture Clinic", created_at=datetime.now(UTC))
    session.add(organization)
    session.flush()
    documents = {}
    assert session.scalar(select(WatchlistRow.id)) is None

    for result in report["results"]:
        content = (ROOT / "local_tests/fixtures/estiline/llm_review" / result["file"]).read_text(
            encoding="utf-8"
        )
        doc = import_clinic_document(
            session,
            title=result["title"],
            organization_id=organization.id,
            docx_bytes=build_demo_docx(result["title"], content),
            artifact_store=store,
        )
        documents[result["document_key"]] = doc
        version = session.scalar(
            select(ClinicDocumentVersionRow).where(ClinicDocumentVersionRow.document_id == doc.id)
        )
        assert version is not None
        response = result["response"]
        before = len(
            list(
                session.scalars(
                    select(ClinicDocumentRegulatoryLinkRow).where(
                        ClinicDocumentRegulatoryLinkRow.document_version_id == version.id
                    )
                )
            )
        )
        analyze_document_regulatory_links(
            session,
            doc,
            version,
            analyzer=lambda _system, _payload, saved=response: saved,
        )
        assert version.regulatory_analysis_result["status"] == "completed"
        assert version.regulatory_analysis_result["regulated_processes"]
        assert version.regulatory_analysis_result["candidate_outcomes"]
        if result["document_key"] == "personal_data_consent":
            missing_evaluation = next(
                item
                for item in version.regulatory_analysis_result["candidate_outcomes"]
                if item["act_external_id"] == "2006-07-27-152"
            )
            assert missing_evaluation["classification"] == "uncertain"
            assert "нет результата анализа" in missing_evaluation["reason"]
        if result["document_key"] == "privacy_policy":
            direct_ids = {
                item["act_external_id"]
                for item in version.regulatory_analysis_result["direct_references"]
            }
            assert {"2006-07-27-152", "2011-11-21-323"} <= direct_ids
        after = list(
            session.scalars(
                select(ClinicDocumentRegulatoryLinkRow).where(
                    ClinicDocumentRegulatoryLinkRow.document_version_id == version.id
                )
            )
        )
        assert len(after) >= before
        for outcome in version.regulatory_analysis_result["candidate_outcomes"]:
            matching = next(
                (row for row in after if rows[outcome["act_external_id"]].id == row.act_id), None
            )
            assert matching is not None
            assert matching.status in {"potentially_applicable", "needs_review", "irrelevant"}
        analyze_document_regulatory_links(
            session,
            doc,
            version,
            analyzer=lambda _system, _payload, saved=response: saved,
        )
        repeated = list(
            session.scalars(
                select(ClinicDocumentRegulatoryLinkRow).where(
                    ClinicDocumentRegulatoryLinkRow.document_version_id == version.id
                )
            )
        )
        assert len(repeated) == len(after)

    expected_for_act = {
        "2006-07-27-152": {
            "privacy_policy",
            "personal_data_consent",
            "advertising_consent",
            "cookie_policy",
        },
        "2011-11-21-323": {"privacy_policy", "personal_data_consent"},
        "2006-03-13-38": {
            "privacy_policy",
            "personal_data_consent",
            "advertising_consent",
        },
        "2021-06-01-852": set(),
    }
    for external_id, expected_keys in expected_for_act.items():
        act = rows[external_id]
        publication = _publication(
            tmp_path,
            act,
            "",
            [{"kind": "other", "fact": "Synthetic source fact", "quote": "Changed provision."}],
        )
        session.add(publication)
        session.flush()
        seen = []

        def impact_analyzer(
            _system,
            payload,
            target=external_id,
            event=publication,
            call_log=seen,
        ):
            call_log.append(payload["document"]["id"])
            return {
                "impact_status": "needs_review",
                "affected_act_external_id": target,
                "publication_external_id": event.external_id,
                "document_version_id": payload["document"]["version_id"],
                "change_basis_type": "none",
                "changed_provision": "",
                "source_fact_indexes": [],
                "document_excerpt": "",
                "explanation": "Synthetic event only; human review required.",
                "uncertainty_reason": "No legal conclusion is asserted.",
            }

        routed = assess_document_impacts(
            session,
            publication,
            organization_id=organization.id,
            analyzer=impact_analyzer,
        )
        expected_external_keys = {documents[key].external_key for key in expected_keys}
        assert set(seen) == expected_external_keys
        assert {item["document_external_key"] for item in routed} == expected_external_keys


def test_candidate_payload_prioritizes_core_acts_and_reports_missing_38_title(runtime):
    session, _, store = runtime
    catalog = json.loads(
        (ROOT / "src/regulations/legal_act_catalog.json").read_text(encoding="utf-8")
    )["acts"]
    by_id = {}
    for item in catalog:
        row = LegalActRow(
            id=uuid4(),
            external_id=item["id"],
            title=item["official_title"],
            act_type=item.get("act_type"),
            number=item.get("number"),
            adopted_on=date.fromisoformat(item["adopted_on"]) if item.get("adopted_on") else None,
            categories=item.get("categories", []),
            legal_status="in_force",
        )
        session.add(row)
        by_id[item["id"]] = row
    organization = OrganizationRow(id=uuid4(), name="Fixture", created_at=datetime.now(UTC))
    session.add(organization)
    session.flush()
    content = (ROOT / "local_tests/fixtures/estiline/llm_review/advertising_consent.txt").read_text(
        encoding="utf-8"
    )
    received = {}
    import_clinic_document(
        session,
        title="Consent",
        organization_id=organization.id,
        docx_bytes=build_demo_docx("Consent", content),
        artifact_store=store,
        link_analyzer=lambda _system, payload: (
            received.update(payload) or {"candidate_results": []}
        ),
    )
    ids = {item["external_id"] for item in received["candidate_acts"]}
    assert "2006-07-27-152" in ids
    assert "2006-03-13-38" in ids
    act_38 = next(
        item for item in received["candidate_acts"] if item["external_id"] == "2006-03-13-38"
    )
    assert act_38["title_completeness"] == "incomplete"
    assert act_38["title_gap_reason"]
    assert act_38["candidate_reason"]

    consent_text = (
        ROOT / "local_tests/fixtures/estiline/llm_review/personal_data_consent.txt"
    ).read_text(encoding="utf-8")
    consent_payload = {}
    import_clinic_document(
        session,
        title="Consent to data processing",
        organization_id=organization.id,
        docx_bytes=build_demo_docx("Consent", consent_text),
        artifact_store=store,
        link_analyzer=lambda _system, payload: (
            consent_payload.update(payload) or {"candidate_results": []}
        ),
    )
    consent_ids = {item["external_id"] for item in consent_payload["candidate_acts"]}
    assert {"2006-07-27-152", "2011-11-21-323"} <= consent_ids


def test_potential_and_uncertain_links_route_to_review_but_irrelevant_does_not(runtime, tmp_path):
    session, _, store = runtime
    org = OrganizationRow(id=uuid4(), name="Org", created_at=datetime.now(UTC))
    session.add(org)
    act = _act(session)
    docs = {}
    for key, status in (
        ("potential", "potentially_applicable"),
        ("uncertain", "needs_review"),
        ("irrelevant", "irrelevant"),
    ):
        content = f"Document {key} has a specific fragment."
        doc = import_clinic_document(
            session,
            title=key,
            organization_id=org.id,
            docx_bytes=build_demo_docx(key, content),
            artifact_store=store,
            link_analyzer=lambda *_: {"candidate_results": []},
        )
        version = session.scalar(
            select(ClinicDocumentVersionRow).where(ClinicDocumentVersionRow.document_id == doc.id)
        )
        assert version
        row = session.scalar(
            select(ClinicDocumentRegulatoryLinkRow).where(
                ClinicDocumentRegulatoryLinkRow.document_version_id == version.id,
                ClinicDocumentRegulatoryLinkRow.act_id == act.id,
            )
        )
        if row:
            row.status = status
            row.method = "llm"
        else:
            _save_document_link(
                session,
                doc,
                version,
                act=act,
                status=status,
                method="llm",
                document_excerpt="specific fragment",
                explanation="fixture",
            )
        docs[doc.external_key] = (key, doc, version)
    other_org = OrganizationRow(id=uuid4(), name="Other Org", created_at=datetime.now(UTC))
    session.add(other_org)
    other_doc = import_clinic_document(
        session,
        title="Other clinic policy",
        organization_id=other_org.id,
        docx_bytes=build_demo_docx("Other", "Other clinic fragment."),
        artifact_store=store,
        link_analyzer=lambda *_: {"candidate_results": []},
    )
    other_version = session.scalar(
        select(ClinicDocumentVersionRow).where(ClinicDocumentVersionRow.document_id == other_doc.id)
    )
    assert other_version
    _save_document_link(
        session,
        other_doc,
        other_version,
        act=act,
        status="potentially_applicable",
        method="llm",
        document_excerpt="Other clinic fragment.",
        explanation="fixture",
    )
    fact = {"kind": "other", "fact": "A confirmed source fact", "quote": "Changed provision."}
    publication = _publication(tmp_path, act, "", [fact])
    session.add(publication)
    session.flush()
    calls = []

    def analyzer(_system, payload):
        external_key = payload["document"]["id"]
        key, _document, version = docs[external_key]
        calls.append(key)
        status = "needs_review" if key == "uncertain" else "not_affected"
        return _impact_response(act, publication, version, status)

    impacts = assess_document_impacts(
        session, publication, organization_id=org.id, analyzer=analyzer
    )
    expected_keys = {
        document.external_key for key, document, _ in docs.values() if key != "irrelevant"
    }
    assert {item["document_external_key"] for item in impacts} == expected_keys
    assert len(calls) == 2
    assert all(item["impact_status"] in {"needs_review", "not_affected"} for item in impacts)


def test_only_confirmed_affected_result_can_reach_proposal_generator(
    runtime, tmp_path, monkeypatch
):
    session, _, store = runtime
    org = OrganizationRow(id=uuid4(), name="Org", created_at=datetime.now(UTC))
    session.add(org)
    act = _act(session)
    content = "В тексте прямо указано: Федеральный закон № 152-ФЗ."
    doc = import_clinic_document(
        session,
        title="Policy",
        organization_id=org.id,
        docx_bytes=build_demo_docx("Policy", content),
        artifact_store=store,
    )
    version = session.scalar(
        select(ClinicDocumentVersionRow).where(ClinicDocumentVersionRow.document_id == doc.id)
    )
    assert version
    fact = {
        "kind": "repealed_provision",
        "fact": "The provision is repealed.",
        "quote": "Changed provision.",
    }
    publication = _publication(tmp_path, act, content, [fact])
    session.add(publication)
    session.flush()
    proposal_calls = []

    def impact_analyzer(_system, payload):
        return _impact_response(
            act,
            publication,
            version,
            "affected",
            excerpt="прямо указано: Федеральный закон № 152-ФЗ",
            fact_quote=fact["quote"],
        )

    def proposal_analyzer(_system, payload):
        proposal_calls.append(payload)
        before = "В тексте прямо указано: Федеральный закон № 152-ФЗ."
        return {
            "change_status": "requires_change",
            "change_basis_type": "explicit_repealed_reference",
            "impact_summary": "Verified synthetic basis.",
            "needs_review": True,
            "before_text": before,
            "proposed_text": before + " Review.",
            "rationale": "Synthetic fixture only.",
            "source_quote_indexes": [0],
            "source_fact_indexes": [0],
        }

    monkeypatch.setattr("regulations.clinic_workflow.openai_compatible_json", proposal_analyzer)
    proposals = prepare_proposals_after_source_analysis(
        session,
        publication,
        store,
        organization_id=org.id,
        impact_analyzer=impact_analyzer,
    )
    assert len(proposals) == 1
    assert proposals[0].status == "pending"
    assert len(proposal_calls) == 1
    assert publication.source_metadata["document_impacts"][0]["document_version_id"] == str(
        version.id
    )
    repeated = prepare_proposals_after_source_analysis(
        session,
        publication,
        store,
        organization_id=org.id,
        impact_analyzer=lambda *_: (_ for _ in ()).throw(
            AssertionError("saved impact must be reused for a retry")
        ),
    )
    assert [item.id for item in repeated] == [proposals[0].id]


def test_split_proposal_prepares_and_approves_separate_document(runtime, tmp_path, monkeypatch):
    session, _, store = runtime
    organization = OrganizationRow(
        id=uuid4(), name="Split test clinic", created_at=datetime.now(UTC)
    )
    session.add(organization)
    approver_id = uuid4()
    session.add(
        UserRow(
            id=approver_id,
            organization_id=organization.id,
            email="reviewer@example.test",
            password_hash="test-hash-not-used",
            created_at=datetime.now(UTC),
        )
    )
    act = _act(session)
    terms = "Условия оказания услуг: клиника оказывает услуги на основании договора."
    consent_clause = (
        "Я даю согласие на обработку моих персональных данных для записи и оказания услуг."
    )
    combined_paragraph = f"{terms} {consent_clause}"
    document = import_clinic_document(
        session,
        title="ТЕСТОВЫЙ ОБРАЗЕЦ — объединённые условия и согласие",
        organization_id=organization.id,
        docx_bytes=build_demo_docx(
            "ТЕСТОВЫЙ ОБРАЗЕЦ — не является исторической редакцией клиники",
            combined_paragraph,
        ),
        artifact_store=store,
        regulatory_act_external_ids=[ACT_ID],
    )
    version = session.scalar(
        select(ClinicDocumentVersionRow).where(ClinicDocumentVersionRow.document_id == document.id)
    )
    assert version
    fact = {
        "kind": "verified_amendment",
        "fact": (
            "Consent must be documented separately from other information or documents signed "
            "or confirmed by the data subject."
        ),
        "quote": (
            "Согласие на обработку персональных данных должно быть оформлено отдельно от иных "
            "информации и (или) документов, которые подтверждает и (или) подписывает субъект "
            "персональных данных."
        ),
    }
    publication = _publication(tmp_path, act, version.content, [fact])
    publication.external_id = "0001202506240021"
    publication.source_url = "http://publication.pravo.gov.ru/document/0001202506240021"
    publication.effective_on = date(2025, 9, 1)
    session.add(publication)
    session.flush()
    consent_content = f"Согласие на обработку персональных данных\n\n{consent_clause}"

    def impact_analyzer(_system, _payload):
        return _impact_response(
            act,
            publication,
            version,
            "affected",
            excerpt=consent_clause,
            fact_quote=fact["quote"],
        )

    def proposal_analyzer(_system, _payload):
        return {
            "change_status": "requires_change",
            "change_basis_type": "confirmed_contradiction",
            "impact_summary": "Тестовая объединённая форма требует отдельного документа согласия.",
            "needs_review": True,
            "before_text": combined_paragraph,
            "proposed_text": f"{terms} Согласие оформляется отдельным документом.",
            "rationale": "Синтетическая проверка разделения составного документа.",
            "source_quote_indexes": [0],
            "source_fact_indexes": [0],
            "additional_documents": [
                {
                    "operation_type": "split_document",
                    "title": "ТЕСТОВОЕ СОГЛАСИЕ — отдельный документ",
                    "content": consent_content,
                    "source_fragment": consent_clause,
                    "rationale": "Перенести исходный текст согласия в отдельную форму.",
                    "source_fact_indexes": [0],
                }
            ],
        }

    monkeypatch.setattr("regulations.clinic_workflow.openai_compatible_json", proposal_analyzer)
    proposals = prepare_proposals_after_source_analysis(
        session,
        publication,
        store,
        organization_id=organization.id,
        impact_analyzer=impact_analyzer,
    )
    assert len(proposals) == 1
    proposal = proposals[0]
    assert proposal.status == "pending"
    assert len(proposal.additional_outputs) == 1
    output = proposal.additional_outputs[0]
    additional_docx = Path(output["docx_path"]).read_bytes()
    additional_text = extract_docx_text(additional_docx)
    assert consent_clause in additional_text
    assert "Таблица для проверки чтения DOCX" not in additional_text
    prepared_response = get_additional_output_docx(
        proposal.id,
        0,
        session,
        Principal(
            user_id=uuid4(),
            organization_id=organization.id,
            email="reviewer@example.test",
            session_id=uuid4(),
        ),
    )
    assert prepared_response.body == additional_docx
    with pytest.raises(LookupError, match="DOCX"):
        get_additional_output_docx(
            proposal.id,
            0,
            session,
            Principal(
                user_id=uuid4(),
                organization_id=uuid4(),
                email="other@example.test",
                session_id=uuid4(),
            ),
        )
    prepared_original = extract_docx_text(Path(proposal.prepared_docx_path).read_bytes())
    assert consent_clause not in prepared_original
    assert terms in prepared_original
    assert combined_paragraph in version.content

    accepted_version = decide_document_proposal(
        session,
        proposal.id,
        accept=True,
        decision_note="Одобрить тестовый комплект",
        decided_by_user_id=approver_id,
    )
    session.flush()
    assert accepted_version is not None
    assert accepted_version.version_number == 2
    assert proposal.decided_by_user_id == approver_id
    assert proposal.decided_at is not None
    assert combined_paragraph in version.content
    assert consent_clause not in accepted_version.content
    created_id = output["approved_document_id"]
    separate_document = session.scalar(
        select(ClinicDocumentRow).where(
            ClinicDocumentRow.external_key == f"proposal-{proposal.id}-output-1"
        )
    )
    assert separate_document is not None
    assert str(separate_document.id) == created_id
    assert separate_document.organization_id == organization.id
    separate_version = session.scalar(
        select(ClinicDocumentVersionRow).where(
            ClinicDocumentVersionRow.document_id == separate_document.id
        )
    )
    assert separate_version is not None
    assert separate_version.version_number == 1
    assert consent_clause in separate_version.content
    assert separate_version.regulatory_analysis_result["publication_id"] == str(publication.id)
    with pytest.raises(ProposalConflictError, match="уже зарегистрировано"):
        decide_document_proposal(session, proposal.id, accept=True)


def test_not_affected_and_needs_review_never_call_proposal_generator(
    runtime, tmp_path, monkeypatch
):
    session, _, store = runtime
    org = OrganizationRow(id=uuid4(), name="Org", created_at=datetime.now(UTC))
    session.add(org)
    act = _act(session)
    content = "Internal policy fragment."
    doc = import_clinic_document(
        session,
        title="Policy",
        organization_id=org.id,
        docx_bytes=build_demo_docx("Policy", content),
        artifact_store=store,
        regulatory_act_external_ids=[ACT_ID],
    )
    version = session.scalar(
        select(ClinicDocumentVersionRow).where(ClinicDocumentVersionRow.document_id == doc.id)
    )
    assert version
    fact = {"kind": "other", "fact": "No applicable change", "quote": "Changed provision."}
    publication = _publication(tmp_path, act, content, [fact])
    session.add(publication)
    session.flush()

    def forbidden_proposal(*_):
        raise AssertionError("proposal generator must not run without an eligible impact")

    monkeypatch.setattr("regulations.clinic_workflow.openai_compatible_json", forbidden_proposal)
    for status in ("not_affected", "needs_review"):
        publication.source_metadata.pop("document_impacts", None)
        proposals = prepare_proposals_after_source_analysis(
            session,
            publication,
            store,
            organization_id=org.id,
            impact_analyzer=lambda _system, _payload, current=status: _impact_response(
                act, publication, version, current
            ),
        )
        assert proposals == []
        impact = publication.source_metadata["document_impacts"][0]
        assert impact["impact_status"] == status


def test_unverified_source_fact_blocks_affected_result(runtime, tmp_path, monkeypatch):
    session, _, store = runtime
    org = OrganizationRow(id=uuid4(), name="Org", created_at=datetime.now(UTC))
    session.add(org)
    act = _act(session)
    doc = import_clinic_document(
        session,
        title="Policy",
        organization_id=org.id,
        docx_bytes=build_demo_docx("Policy", "A precise policy fragment."),
        artifact_store=store,
        regulatory_act_external_ids=[ACT_ID],
    )
    version = session.scalar(
        select(ClinicDocumentVersionRow).where(ClinicDocumentVersionRow.document_id == doc.id)
    )
    assert version
    fact = {"kind": "other", "fact": "Confirmed", "quote": "Changed provision."}
    publication = _publication(tmp_path, act, version.content, [fact])
    session.add(publication)
    session.flush()
    monkeypatch.setattr(
        "regulations.clinic_workflow.openai_compatible_json",
        lambda *_: (_ for _ in ()).throw(AssertionError("must not create a proposal")),
    )
    proposals = prepare_proposals_after_source_analysis(
        session,
        publication,
        store,
        organization_id=org.id,
        impact_analyzer=lambda _system, payload: {
            **_impact_response(
                act,
                publication,
                version,
                "affected",
                excerpt="A precise policy fragment.",
                fact_quote="invented text",
            ),
        },
    )
    assert proposals == []
    assert publication.source_metadata["document_impacts"][0]["impact_status"] == "needs_review"


def test_direct_proposal_call_without_impact_record_is_blocked(runtime, tmp_path):
    session, _, store = runtime
    org = OrganizationRow(id=uuid4(), name="Org", created_at=datetime.now(UTC))
    session.add(org)
    act = _act(session)
    doc = import_clinic_document(
        session,
        title="Policy",
        organization_id=org.id,
        regulatory_act_external_ids=[ACT_ID],
        docx_bytes=build_demo_docx("Policy", "A policy fragment."),
        artifact_store=store,
    )
    assert doc is not None
    publication = _publication(
        tmp_path, act, "", [{"kind": "other", "fact": "Fact", "quote": "Source quote."}]
    )
    session.add(publication)
    session.flush()
    assert create_document_proposals(session, publication, store) == []


def test_manual_rejection_is_preserved_and_prevents_reprocessing(runtime, tmp_path):
    session, _, store = runtime
    org = OrganizationRow(id=uuid4(), name="Org", created_at=datetime.now(UTC))
    session.add(org)
    act = _act(session)
    content = "Обработка персональных данных оператора медицинской клиники."
    doc = import_clinic_document(
        session,
        title="Consent",
        organization_id=org.id,
        docx_bytes=build_demo_docx("Consent", content),
        artifact_store=store,
    )
    version = session.scalar(
        select(ClinicDocumentVersionRow).where(ClinicDocumentVersionRow.document_id == doc.id)
    )
    assert version
    manual = _save_document_link(
        session,
        doc,
        version,
        act=act,
        status="rejected",
        method="manual",
        reference_text=None,
        document_excerpt=content,
        explanation="Explicit human decision.",
    )
    analyze_document_regulatory_links(
        session,
        doc,
        version,
        analyzer=lambda *_: {
            "candidate_results": [
                {
                    "act_external_id": act.external_id,
                    "classification": "potentially_applicable",
                    "source_quotes": [content],
                    "article_refs": [],
                    "reason": "model output fixture",
                }
            ]
        },
    )
    assert manual.status == "rejected"
    assert manual.method == "manual"
    fact = {"kind": "other", "fact": "Fact", "quote": "Changed provision."}
    publication = _publication(tmp_path, act, content, [fact])
    session.add(publication)
    session.flush()
    calls = []
    impacts = assess_document_impacts(
        session,
        publication,
        organization_id=org.id,
        analyzer=lambda *_: calls.append(True) or {},
    )
    assert impacts == []
    assert calls == []


def test_external_permit_can_be_reviewed_but_never_sent_for_editing(runtime, tmp_path, monkeypatch):
    session, _, store = runtime
    org = OrganizationRow(id=uuid4(), name="Org", created_at=datetime.now(UTC))
    session.add(org)
    act = _act(session)
    licensing_acts = [
        _act(
            session,
            external_id="2011-05-04-99",
            number="99-ФЗ",
            title="Федеральный закон от 04.05.2011 № 99-ФЗ о лицензировании",
            categories=["medical_general"],
        ),
        _act(
            session,
            external_id="2011-11-21-323",
            number="323-ФЗ",
            title="Федеральный закон от 21.11.2011 № 323-ФЗ об охране здоровья",
            categories=["medical_general", "personal_data"],
        ),
        _act(
            session,
            external_id="2021-06-01-852",
            number="852",
            title="Постановление Правительства РФ № 852 о лицензировании медицинской деятельности",
            categories=["medical_general"],
        ),
    ]
    doc = import_clinic_document(
        session,
        title="Medical license",
        organization_id=org.id,
        docx_bytes=build_demo_docx("License", "Медицинская лицензия Л041-00000-00/00000000"),
        artifact_store=store,
        document_kind="external_permit",
        link_analyzer=lambda *_: (_ for _ in ()).throw(
            AssertionError("external permit must not be sent to a model")
        ),
    )
    version = session.scalar(
        select(ClinicDocumentVersionRow).where(ClinicDocumentVersionRow.document_id == doc.id)
    )
    assert version
    found_ids = {
        link.act_id
        for link in session.scalars(
            select(ClinicDocumentRegulatoryLinkRow).where(
                ClinicDocumentRegulatoryLinkRow.document_version_id == version.id
            )
        )
    }
    assert {item.id for item in licensing_acts} <= found_ids
    _save_document_link(
        session,
        doc,
        version,
        act=act,
        status="potentially_applicable",
        method="llm",
        document_excerpt="License record",
        explanation="review",
    )
    fact = {"kind": "other", "fact": "Provision", "quote": "Changed provision."}
    publication = _publication(tmp_path, act, "", [fact])
    session.add(publication)
    session.flush()
    proposal_calls = []

    def impact_analyzer(_system, _payload):
        return _impact_response(act, publication, version, "needs_review")

    def proposal_analyzer(*_):
        proposal_calls.append(True)
        raise AssertionError("external permit must not be sent for editing")

    monkeypatch.setattr("regulations.clinic_workflow.openai_compatible_json", proposal_analyzer)
    proposals = prepare_proposals_after_source_analysis(
        session, publication, store, organization_id=org.id, impact_analyzer=impact_analyzer
    )
    assert proposals == []
    assert proposal_calls == []
    assert publication.source_metadata["document_impacts"][0]["document_kind"] == "external_permit"
