from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import pytest
from dotenv import load_dotenv

from config import get_settings
from regulations import clinic_workflow
from regulations.clinic_workflow import prepare_proposals_after_source_analysis, seed_demo_data
from regulations.infrastructure import document_processing
from regulations.infrastructure.document_processing import (
    analyze_with_llm,
    extract_pdf_text,
    find_act_mentions,
)
from regulations.infrastructure.models import PublicationRow

pytestmark = pytest.mark.integration
LIVE_ENABLED = os.environ.get("CLINICOS_RUN_ROUTERAI_LIVE") == "1"
REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
PUBLICATION_ID = "0001202606010083"
ACT_ID = "0001202305120025"
PUBLICATION_URL = f"https://publication.pravo.gov.ru/document/{PUBLICATION_ID}"
PDF_PATH = Path(__file__).parents[1] / "fixtures" / "legal_source" / f"{PUBLICATION_ID}.pdf"
ACT_TITLE = (
    "Постановление Правительства Российской Федерации от 11.05.2023 № 736 "
    "Об утверждении Правил предоставления медицинскими организациями платных медицинских услуг"
)


def _fixture_impact(_system, payload):
    document = payload["document"]
    facts = payload["verified_source_facts"]
    stale_reference = "№ 736" in document["text"]
    if not stale_reference:
        return {
            "impact_status": "needs_review",
            "affected_act_external_id": payload["changed_act_external_id"],
            "publication_external_id": payload["publication"]["id"],
            "document_version_id": document["version_id"],
            "change_basis_type": "none",
            "changed_provision": "",
            "source_fact_indexes": [],
            "document_excerpt": "",
            "explanation": "Общая ссылка не доказывает влияния.",
            "uncertainty_reason": "Нужна проверка человеком.",
        }
    fact = next(item for item in facts if item.get("kind") == "repealed_provision")
    excerpt = next(part for part in document["text"].split("\n\n") if "№ 736" in part)
    return {
        "impact_status": "affected",
        "affected_act_external_id": payload["changed_act_external_id"],
        "publication_external_id": payload["publication"]["id"],
        "document_version_id": document["version_id"],
        "change_basis_type": "explicit_repealed_reference",
        "changed_provision": fact["quote"],
        "source_fact_indexes": [fact["index"]],
        "document_excerpt": excerpt,
        "explanation": "Тестовая цитата отменяет прямо указанные Правила.",
        "uncertainty_reason": "",
    }


@pytest.mark.skipif(
    not LIVE_ENABLED,
    reason="set CLINICOS_RUN_ROUTERAI_LIVE=1 to make one billable RouterAI request",
)
def test_one_live_routerai_analysis_of_saved_publication_659():
    load_dotenv(REPOSITORY_ROOT / ".env", override=False)
    settings = get_settings()
    if not settings.llm_api_key or not settings.llm_model:
        pytest.fail("Set LLM_API_KEY and LLM_MODEL in .env before opting in")

    extracted = extract_pdf_text(PDF_PATH)
    if not extracted.text.strip():
        pytest.fail(f"Saved publication PDF could not be read: {extracted.status}")
    candidates = [{"external_id": ACT_ID, "title": ACT_TITLE}]
    mentions = find_act_mentions(extracted.text, candidates)
    result = analyze_with_llm(
        publication_title="Постановление Правительства РФ от 30.05.2026 № 659",
        publication_url=PUBLICATION_URL,
        publication_id=PUBLICATION_ID,
        candidate_acts=candidates,
        text=extracted.text,
        mentions=mentions,
        known_limitations=[
            "Кандидатный отбор источника имеет неполный охват.",
            "Текст извлечён из локального PDF; OCR может содержать ошибки."
            if extracted.method == "tesseract"
            else "Текст извлечён из PDF text layer.",
            "Полный текст изменяемого акта № 736 не предоставлен.",
        ],
    )

    assert result["status"] == "needs_review"
    assert result["affected_act_external_id"] == ACT_ID
    assert result["change_nature"] != "unclear"
    assert result["change_basis"]
    assert result["source_quotes"]
    assert all(quote["publication_url"] == PUBLICATION_URL for quote in result["source_quotes"])
    assert result["known_limitations"]
    print(json.dumps(result, ensure_ascii=False, indent=2))


@pytest.mark.skipif(
    not LIVE_ENABLED,
    reason="set CLINICOS_RUN_ROUTERAI_LIVE=1 to make one billable RouterAI request",
)
def test_one_live_routerai_document_proposal_replays_saved_analysis(runtime, monkeypatch):
    """Replay the saved first-stage answer, then call RouterAI only for stage two."""
    load_dotenv(REPOSITORY_ROOT / ".env", override=False)
    settings = get_settings()
    if not settings.llm_api_key or not settings.llm_model:
        pytest.fail("Set LLM_API_KEY and LLM_MODEL in .env before opting in")

    replay_path = REPOSITORY_ROOT / "tests/fixtures/llm/routerai_live_659.json"
    replay = json.loads(replay_path.read_text(encoding="utf-8"))
    monkeypatch.setattr(
        document_processing,
        "openai_compatible_json",
        lambda system_prompt, payload: replay["analysis_response"],
    )
    analysis = document_processing.analyze_with_llm(
        publication_title=replay["publication"]["title"],
        publication_url=replay["publication"]["url"],
        publication_id=replay["publication"]["id"],
        candidate_acts=replay["candidate_acts"],
        text=replay["ocr_text"],
        mentions=replay["detected_number_mentions"],
        known_limitations=replay["known_limitations"],
    )

    session, _, artifact_store = runtime
    seed_demo_data(session, artifact_store)
    pdf_path = Path(__file__).parents[1] / "fixtures" / "legal_source" / f"{PUBLICATION_ID}.pdf"
    publication = PublicationRow(
        id=uuid4(),
        source_name="pravo_rss",
        external_id=PUBLICATION_ID,
        dedup_key=f"id:{PUBLICATION_ID}",
        kind="amendment",
        link_state="needs_review",
        affected_act_id=None,
        source_url=PUBLICATION_URL,
        published_on=None,
        effective_on=None,
        artifact_sha256="7af320a12723f96f934dfcd231e3971d80560adeeb385db058255fb1712497c2",
        artifact_path=str(pdf_path),
        detected_at=datetime.now(UTC),
        processing_state="needs_review",
        source_metadata={
            "official_title": replay["publication"]["title"],
            "analysis_status": "completed",
            "change_analysis": analysis,
        },
    )
    session.add(publication)
    session.flush()

    proposals = prepare_proposals_after_source_analysis(
        session,
        publication,
        artifact_store,
        impact_analyzer=_fixture_impact,
    )
    impacts = publication.source_metadata["document_impacts"]
    result = {
        "provider": "RouterAI",
        "model": settings.llm_model,
        "calls": 1,
        "first_stage": "saved RouterAI response replayed through current validator",
        "forwarded_effective_dates": [
            fact["date"]
            for fact in analysis["source_facts"]
            if fact.get("kind") == "effective_date"
        ],
        "historical_comparison": analysis["historical_comparison"],
        "document_text": replay["clinic_document_text"],
        "document_impacts": impacts,
        "proposal_count": len(proposals),
        "proposal_statuses": [proposal.status for proposal in proposals],
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))

    assert result["forwarded_effective_dates"] == ["2026-09-01", "2031-09-01"]
    assert result["historical_comparison"]["complete"] is False
    assert len(impacts) == 1
    assert impacts[0]["change_status"] == "potentially_affected"
    assert not proposals


@pytest.mark.skipif(
    not LIVE_ENABLED,
    reason="set CLINICOS_RUN_ROUTERAI_LIVE=1 to make two billable RouterAI requests",
)
def test_final_live_routerai_full_659_pipeline(runtime, monkeypatch):
    """Run both LLM stages live on the saved official PDF and persist a redacted report."""
    load_dotenv(REPOSITORY_ROOT / ".env", override=False)
    settings = get_settings()
    if not settings.llm_api_key or not settings.llm_model:
        pytest.fail("Set LLM_API_KEY and LLM_MODEL in .env before opting in")

    provider_responses: list[dict] = []
    original_urlopen = document_processing.urllib.request.urlopen

    def capture_response(request, *args, **kwargs):
        with original_urlopen(request, *args, **kwargs) as response:
            body = response.read()
        payload = json.loads(body.decode("utf-8"))
        choice = payload.get("choices", [{}])[0]
        content = choice.get("message", {}).get("content", "")
        try:
            parsed_content = json.loads(content)
        except TypeError, json.JSONDecodeError:
            parsed_content = None
        provider_responses.append(
            {
                "model": payload.get("model"),
                "usage": payload.get("usage"),
                "finish_reason": choice.get("finish_reason"),
                "parsed_json": parsed_content,
            }
        )
        return BytesIO(body)

    monkeypatch.setattr(document_processing.urllib.request, "urlopen", capture_response)

    extracted = extract_pdf_text(PDF_PATH)
    assert extracted.text.strip(), f"Saved publication PDF could not be read: {extracted.status}"
    candidates = [{"external_id": ACT_ID, "title": ACT_TITLE}]
    mentions = find_act_mentions(extracted.text, candidates)
    analysis = analyze_with_llm(
        publication_title="Постановление Правительства РФ от 30.05.2026 № 659",
        publication_url=PUBLICATION_URL,
        publication_id=PUBLICATION_ID,
        candidate_acts=candidates,
        text=extracted.text,
        mentions=mentions,
        known_limitations=[
            "Кандидатный отбор источника имеет неполный охват.",
            "Текст извлечён из локального PDF; OCR может содержать ошибки."
            if extracted.method == "tesseract"
            else "Текст извлечён из PDF text layer.",
            "Полный текст изменяемого акта № 736 не предоставлен.",
        ],
    )
    assert len(provider_responses) == 1
    assert analysis["status"] == "needs_review"

    session, _, artifact_store = runtime
    _, clinic_document = seed_demo_data(session, artifact_store)
    version = session.scalar(
        clinic_workflow.select(clinic_workflow.ClinicDocumentVersionRow).where(
            clinic_workflow.ClinicDocumentVersionRow.document_id == clinic_document.id,
            clinic_workflow.ClinicDocumentVersionRow.version_number == 1,
        )
    )
    assert version is not None and version.docx_path
    original_docx_hash = sha256(Path(version.docx_path).read_bytes()).hexdigest()
    publication = PublicationRow(
        id=uuid4(),
        source_name="pravo_rss",
        external_id=PUBLICATION_ID,
        dedup_key=f"id:{PUBLICATION_ID}",
        kind="amendment",
        link_state="needs_review",
        affected_act_id=None,
        source_url=PUBLICATION_URL,
        published_on=None,
        effective_on=None,
        artifact_sha256=sha256(PDF_PATH.read_bytes()).hexdigest(),
        artifact_path=str(PDF_PATH),
        detected_at=datetime.now(UTC),
        processing_state="needs_review",
        source_metadata={
            "official_title": "Постановление Правительства РФ от 30.05.2026 № 659",
            "analysis_status": "completed",
            "change_analysis": analysis,
        },
    )
    session.add(publication)
    session.flush()

    proposals = prepare_proposals_after_source_analysis(
        session,
        publication,
        artifact_store,
        impact_analyzer=_fixture_impact,
    )
    assert len(provider_responses) == 2
    impacts = publication.source_metadata.get("document_impacts", [])
    proposal_summaries = []
    report_dir = REPOSITORY_ROOT / "local_tests" / "reports"
    report_dir.mkdir(parents=True, exist_ok=True)
    candidate_artifact = None
    for proposal in proposals:
        candidate_bytes = Path(proposal.prepared_docx_path).read_bytes()
        candidate_artifact = "routerai-final-clinic-policy-candidate-2026-12-05.docx"
        (report_dir / candidate_artifact).write_bytes(candidate_bytes)
        proposal_summaries.append(
            {
                "status": proposal.status,
                "before_text": proposal.before_text,
                "proposed_text": proposal.proposed_text,
                "rationale": proposal.rationale,
                "source_excerpt": proposal.source_excerpt,
                "prepared_docx_sha256": sha256(candidate_bytes).hexdigest(),
                "artifact": candidate_artifact,
            }
        )

    report = {
        "date": "2026-12-05",
        "provider": "RouterAI",
        "configured_model": settings.llm_model,
        "live_call_count": len(provider_responses),
        "provider_responses": provider_responses,
        "publication": {
            "id": PUBLICATION_ID,
            "title": "Постановление Правительства РФ от 30.05.2026 № 659",
            "url": PUBLICATION_URL,
            "pdf_sha256": sha256(PDF_PATH.read_bytes()).hexdigest(),
        },
        "extraction": {
            "status": extracted.status,
            "method": extracted.method,
            "page_count": len(extracted.pages),
            "character_count": len(extracted.text),
            "mentions": mentions,
        },
        "analysis": analysis,
        "synthetic_clinic_document": {
            "title": clinic_document.title,
            "external_key": clinic_document.external_key,
            "initial_docx_sha256": original_docx_hash,
            "impacts": impacts,
        },
        "proposal_count": len(proposals),
        "proposals": proposal_summaries,
        "human_review_required": True,
        "historical_comparison_complete": analysis.get("historical_comparison", {}).get(
            "complete", False
        ),
    }
    report_path = report_dir / "routerai-final-659-2026-12-05.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        json.dumps(
            {
                key: report[key]
                for key in (
                    "provider",
                    "configured_model",
                    "live_call_count",
                    "extraction",
                    "analysis",
                    "synthetic_clinic_document",
                    "proposal_count",
                    "proposals",
                    "historical_comparison_complete",
                )
            },
            ensure_ascii=False,
            indent=2,
        )
    )

    assert analysis["affected_act_external_id"] == ACT_ID
    assert len(impacts) == 1
    assert impacts[0]["change_status"] in {
        "requires_change",
        "potentially_affected",
        "not_affected",
    }
    assert all(proposal.status == "pending" for proposal in proposals)
    assert sha256(Path(version.docx_path).read_bytes()).hexdigest() == original_docx_hash
