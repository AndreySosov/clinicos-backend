from __future__ import annotations

import json
import subprocess
import traceback
from pathlib import Path

import pytest

from regulations.domain import LegalAct
from regulations.infrastructure import document_processing as processing

LIVE_659_FIXTURE = Path(__file__).parent / "fixtures" / "llm" / "routerai_live_659.json"


def test_extract_pdf_uses_existing_text_layer_before_ocr(monkeypatch, tmp_path):
    pdf = tmp_path / "document.pdf"
    pdf.write_bytes(b"%PDF-test")
    monkeypatch.setattr(processing.shutil, "which", lambda command: command)
    calls = []

    def run(command, **kwargs):
        calls.append(command[0])
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=b"This PDF has a readable selectable text layer.\f",
            stderr=b"",
        )

    monkeypatch.setattr(processing.subprocess, "run", run)
    result = processing.extract_pdf_text(pdf)

    assert result.status == "text_layer"
    assert result.method == "pdftotext"
    assert result.text == "This PDF has a readable selectable text layer."
    assert calls == ["pdftotext"]


def test_scanned_pdf_reports_missing_ocr_instead_of_empty_document(monkeypatch, tmp_path):
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-test")
    monkeypatch.delenv("CLINICOS_PDFTOTEXT", raising=False)
    monkeypatch.delenv("CLINICOS_TESSERACT", raising=False)
    monkeypatch.delenv("CLINICOS_PDFTOPPM", raising=False)
    monkeypatch.setattr(
        processing.shutil,
        "which",
        lambda command: {"pdftotext": "pdftotext", "pdftoppm": "pdftoppm"}.get(command),
    )
    monkeypatch.setattr(
        processing.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 0, b"\f\f", b""),
    )

    result = processing.extract_pdf_text(pdf)

    assert result.status == "ocr_unavailable"
    assert result.error and "Tesseract" in result.error
    assert not result.text


def test_scanned_pdf_uses_tesseract_and_keeps_page_boundaries(monkeypatch, tmp_path):
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-test")
    monkeypatch.setattr(processing.shutil, "which", lambda command: command)
    tesseract_calls = []

    def run(command, **kwargs):
        if command[0] == "pdftotext":
            return subprocess.CompletedProcess(command, 0, b"\f\f", b"")
        if command[0] == "pdftoppm":
            Path(command[-1] + "-1.png").write_bytes(b"page")
            Path(command[-1] + "-2.png").write_bytes(b"page")
            return subprocess.CompletedProcess(command, 0, b"", b"")
        tesseract_calls.append(command)
        text = (
            "Page one contains enough readable characters."
            if "-1.png" in command[1]
            else "Page two contains readable text too."
        )
        return subprocess.CompletedProcess(command, 0, text.encode(), b"")

    monkeypatch.setattr(processing.subprocess, "run", run)
    result = processing.extract_pdf_text(pdf)

    assert result.status == "ocr_completed"
    assert result.method == "tesseract"
    assert len(result.pages) == 2
    assert len(tesseract_calls) == 2
    assert result.text.count("\f") == 1


def test_llm_quote_must_be_present_on_the_reported_source_page():
    with pytest.raises(RuntimeError, match="absent from the source text"):
        processing._validate_analysis(
            {
                "affected_act_external_id": "act-1",
                "change_nature": "amendment",
                "summary": "Изменение.",
                "change_basis": "Положение нормативного акта.",
                "source_quotes": [{"quote": "придуманная цитата", "page": 1}],
            },
            [{"external_id": "act-1", "title": "Акт № 736"}],
            "исходный текст",
            "https://example.test/publication",
        )


def test_llm_accepts_unresolved_relation_as_needs_review(monkeypatch):
    requests = []

    def fake_json(system_prompt, payload):
        requests.append(payload)
        return {
            "affected_act_external_id": "",
            "change_nature": "unclear",
            "summary": "По предоставленному фрагменту связь не установлена.",
            "change_basis": "",
            "source_quotes": [],
        }

    monkeypatch.setattr(processing, "openai_compatible_json", fake_json)
    result = processing.analyze_with_llm(
        publication_title="Изменения",
        publication_url="https://example.test/publication/659",
        publication_id="publication-659",
        candidate_acts=[{"external_id": "act-736", "title": "Постановление от 11.05.2023 № 736"}],
        text="Текст публикации без подтверждаемой связи.",
        mentions=[],
        known_limitations=["OCR мог допустить ошибки."],
    )

    assert result["status"] == "needs_review"
    assert result["affected_act_external_id"] == ""
    assert result["change_nature"] == "unclear"
    prompt = requests[0]
    assert prompt["candidate_act_context"]["full_consolidated_text_supplied"] is False
    assert "OCR мог допустить ошибки." in prompt["known_limitations"]
    assert any("Полный текст изменяемого" in item for item in prompt["known_limitations"])


def test_saved_routerai_analysis_retains_cited_facts_and_effective_dates(monkeypatch):
    fixture = json.loads(LIVE_659_FIXTURE.read_text(encoding="utf-8"))
    requests = []

    def replay_saved_response(system_prompt, payload):
        requests.append(payload)
        return fixture["analysis_response"]

    monkeypatch.setattr(processing, "openai_compatible_json", replay_saved_response)
    analysis = processing.analyze_with_llm(
        publication_title=fixture["publication"]["title"],
        publication_url=fixture["publication"]["url"],
        publication_id=fixture["publication"]["id"],
        candidate_acts=fixture["candidate_acts"],
        text=fixture["ocr_text"],
        mentions=fixture["detected_number_mentions"],
        known_limitations=fixture["known_limitations"],
    )

    dates = {
        fact["event"]: fact["date"]
        for fact in analysis["source_facts"]
        if fact.get("kind") == "effective_date"
    }
    assert dates == {"entry_into_force": "2026-09-01", "valid_until": "2031-09-01"}
    assert any(fact["kind"] == "approved_regulation" for fact in analysis["source_facts"])
    assert sum(fact["kind"] == "repealed_provision" for fact in analysis["source_facts"]) == 2
    assert analysis["historical_comparison"]["complete"] is False
    assert all(
        fact["publication_url"] == fixture["publication"]["url"]
        for fact in analysis["source_facts"]
    )
    assert requests[0]["required_json_shape"]["source_facts"]
    assert "source_facts" in str(requests[0]["required_json_shape"])


def test_analysis_context_stays_within_character_limit_and_marks_omissions():
    context = processing._analysis_context("А" * (processing._MAX_ANALYSIS_CHARS + 5000), [])
    assert len(context) <= processing._MAX_ANALYSIS_CHARS
    assert "КОНТЕКСТ СОКРАЩЁН" in context


def test_llm_rejects_non_candidate_act_as_ambiguous_basis():
    with pytest.raises(RuntimeError, match="outside the supplied candidate list"):
        processing._validate_analysis(
            {
                "affected_act_external_id": "act-unknown",
                "change_nature": "amendment",
                "summary": "Предполагаемое изменение.",
                "change_basis": "Положение документа.",
                "source_quotes": [{"quote": "Положение изменено", "page": 1}],
            },
            [
                {"external_id": "act-1", "title": "Акт № 1"},
                {"external_id": "act-2", "title": "Акт № 2"},
            ],
            "Положение изменено",
            "https://example.test/publication",
        )


@pytest.mark.parametrize("content", ["not-json", ""])
def test_openai_compatible_rejects_invalid_or_empty_model_content(monkeypatch, content):
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL", "test-model")

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            body = {"choices": [{"message": {"content": content}}]}
            return json.dumps(body).encode()

    monkeypatch.setattr(processing.urllib.request, "urlopen", lambda *args, **kwargs: Response())
    with pytest.raises(RuntimeError, match="invalid JSON"):
        processing.openai_compatible_json("system", {"text": "test"})


def test_openai_compatible_reports_connection_failure_without_secret(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "test-secret")
    monkeypatch.setenv("LLM_MODEL", "test-model")

    def connection_failure(request, timeout):
        raise processing.urllib.error.URLError("connection refused")

    monkeypatch.setattr(processing.urllib.request, "urlopen", connection_failure)
    with pytest.raises(RuntimeError, match="connection refused") as error:
        processing.openai_compatible_json("system", {"text": "test"})
    assert "test-secret" not in str(error.value)
    assert error.value.__cause__ is None


def test_ocr_number_symbol_variants_still_surface_candidate_act_mentions():
    result = processing.find_act_mentions(
        "Российской Федерации от 11 мая 2023 г. Ne 736, изменения прилагаются.",
        [
            {
                "external_id": "0001202305120025",
                "title": "Постановление Правительства РФ от 11.05.2023 № 736",
            }
        ],
    )
    assert len(result) == 1
    assert result[0]["number"] == "736"
    assert result[0]["relation_state"] == "needs_review"


def test_candidate_processing_preserves_ocr_and_llm_failures(tmp_path):
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-test")
    metadata = {"candidate_act_external_ids": ["act-1"], "official_title": "Изменения"}
    act = LegalAct(external_id="act-1", title="Постановление № 736")

    ocr_metadata, ocr_state = processing.process_candidate_document(
        path=pdf,
        source_metadata=metadata,
        watched_acts=[act],
        publication_id="publication-1",
        publication_url="https://example.test/publication",
        text_extractor=lambda path: processing.PdfText(
            "ocr_unavailable", None, error="Tesseract missing"
        ),
        change_analyzer=lambda **kwargs: pytest.fail("analysis must not run without text"),
    )
    assert ocr_state == "ocr_unavailable"
    assert ocr_metadata["analysis_status"] == "not_run"
    assert ocr_metadata["analysis_error"]["code"] == "ocr_unavailable"

    llm_metadata, llm_state = processing.process_candidate_document(
        path=pdf,
        source_metadata=metadata,
        watched_acts=[act],
        publication_id="publication-1",
        publication_url="https://example.test/publication",
        text_extractor=lambda path: processing.PdfText("text_layer", "pdftotext", ("Text",)),
        change_analyzer=lambda **kwargs: _raise_model_error(),
    )
    assert llm_state == "analysis_failed"
    assert llm_metadata["analysis_status"] == "failed"
    assert llm_metadata["analysis_error"] == {
        "code": "RuntimeError",
        "message": "Обработка не завершилась. Подробности доступны в журнале backend.",
    }


def _raise_model_error():
    raise RuntimeError("model offline")


def test_failed_retry_does_not_leave_previous_analysis_visible(tmp_path):
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-test")
    metadata = {
        "candidate_act_external_ids": ["act-1"],
        "official_title": "Изменения",
        "extracted_text": "Текст публикации",
        "text_extraction": {"status": "text_layer", "method": "pdftotext"},
        "change_analysis": {"status": "needs_review", "summary": "Старый анализ"},
        "document_impacts": [{"document_external_key": "old-document"}],
        "document_proposal_error": {"code": "RuntimeError"},
    }

    def provider_payment_error(**kwargs):
        raise RuntimeError("LLM request failed with HTTP 402")

    failed_metadata, state = processing.process_candidate_document(
        path=pdf,
        source_metadata=metadata,
        watched_acts=[LegalAct(external_id="act-1", title="Постановление № 736")],
        publication_id="publication-1",
        publication_url="https://example.test/publication",
        change_analyzer=provider_payment_error,
    )

    assert state == "analysis_failed"
    assert failed_metadata["analysis_status"] == "failed"
    assert "change_analysis" not in failed_metadata
    assert "document_impacts" not in failed_metadata
    assert "document_proposal_error" not in failed_metadata
    assert failed_metadata["analysis_error"] == {
        "code": "LLM_HTTP_402",
        "message": (
            "LLM-провайдер отклонил запрос (HTTP 402). Проверьте оплату, лимит "
            "и доступ API-ключа."
        ),
    }


def test_openai_compatible_result_uses_llm_config_and_stays_for_review(monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.setenv("LLM_API_KEY", "test-api-key")
    monkeypatch.setenv("LLM_MODEL", "gpt-6.1-sol")
    monkeypatch.setenv("LLM_BASE_URL", "https://api.openai.com/v1/")
    quote = "от 11 мая 2023 г. № 736 признать пункт утратившим силу"
    model_content = {
        "affected_act_external_id": "0001202305120025",
        "change_nature": "repeal",
        "summary": "В тексте предложена отмена положения постановления.",
        "change_basis": "Пункт постановления отменён согласно цитируемому положению.",
        "source_quotes": [{"quote": quote, "page": 2}],
        "status": "linked",
    }
    response_body = json.dumps(
        {"choices": [{"message": {"content": json.dumps(model_content, ensure_ascii=False)}}]}
    ).encode("utf-8")
    requests = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return response_body

    def fake_urlopen(request, timeout):
        requests.append((request, timeout))
        return Response()

    monkeypatch.setattr(processing.urllib.request, "urlopen", fake_urlopen)
    result = processing.analyze_with_llm(
        publication_title="О внесении изменений в некоторые акты",
        publication_url="http://publication.pravo.gov.ru/document/0001202606010083",
        publication_id="0001202606010083",
        candidate_acts=[
            {
                "external_id": "0001202305120025",
                "title": "Постановление Правительства РФ № 736",
            }
        ],
        text=f"\f{quote}\f",
        mentions=[],
    )

    assert len(requests) == 1
    assert requests[0][0].full_url == "https://api.openai.com/v1/chat/completions"
    assert requests[0][0].get_header("Authorization") == "Bearer test-api-key"
    request_body = json.loads(requests[0][0].data)
    assert request_body["model"] == "gpt-6.1-sol"
    assert "temperature" not in request_body
    assert result["affected_act_url"].endswith("0001202305120025")
    assert result["publication_url"].endswith("0001202606010083")
    assert result["status"] == "needs_review"
    assert result["change_basis"]
    assert result["source_quotes"][0]["page"] == 2
    assert result["source_quotes"][0]["publication_url"].endswith("0001202606010083")


def test_llm_requires_api_key_without_sending_document(monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("ROUTERAI_API_KEY", raising=False)
    monkeypatch.setenv("LLM_MODEL", "test-model")
    with pytest.raises(RuntimeError, match="LLM_API_KEY"):
        processing.analyze_with_llm(
            publication_title="test",
            publication_url="https://example.test/publication",
            publication_id="publication-1",
            candidate_acts=[],
            text="must not be sent",
            mentions=[],
        )


def test_openai_compatible_http_errors_do_not_expose_secret_in_traceback_or_logs(
    monkeypatch, caplog
):
    api_key = "sentinel-secret-for-test-only"
    monkeypatch.setenv("LLM_API_KEY", api_key)
    monkeypatch.setenv("LLM_MODEL", "test-model")
    requests = []

    def reject_request(request, timeout):
        requests.append(request)
        raise processing.urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, None)

    monkeypatch.setattr(processing.urllib.request, "urlopen", reject_request)
    with pytest.raises(RuntimeError, match="HTTP 401") as error:
        processing.openai_compatible_json("system", {"text": "not sent to a live provider"})
    assert api_key not in str(error.value)
    assert requests[0].get_header("Authorization") == f"Bearer {api_key}"
    rendered_traceback = "".join(traceback.format_exception(error.value))
    assert api_key not in rendered_traceback
    assert f"Bearer {api_key}" not in rendered_traceback
    assert "Authorization" not in rendered_traceback
    assert api_key not in caplog.text
    assert error.value.__cause__ is None
    assert error.value.__suppress_context__ is True


def test_openai_compatible_uses_llm_settings_and_ignores_legacy_routerai(monkeypatch):
    monkeypatch.setenv("ROUTERAI_API_KEY", "routerai-test-key")
    monkeypatch.setenv("ROUTERAI_BASE_URL", "https://routerai.ru/api/v1")
    monkeypatch.setenv("ROUTERAI_MODEL", "routerai/test-model")
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_BASE_URL", "https://compatible.example/v7/")
    monkeypatch.setenv("LLM_MODEL", "compatible-model")
    requests = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return b'{"choices": [{"message": {"content": "{}"}}]}'

    def fake_urlopen(request, timeout):
        requests.append(request)
        return Response()

    monkeypatch.setattr(processing.urllib.request, "urlopen", fake_urlopen)
    assert processing.openai_compatible_json("system", {"text": "test"}) == {}
    assert requests[0].full_url == "https://compatible.example/v7/chat/completions"
    assert requests[0].get_header("Authorization") == "Bearer test-key"


def test_openai_compatible_keeps_provider_neutral_fallback(monkeypatch):
    for name in ("ROUTERAI_API_KEY", "ROUTERAI_BASE_URL", "ROUTERAI_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_API_KEY", "generic-test-key")
    monkeypatch.setenv("LLM_BASE_URL", "https://compatible.example/v7")
    monkeypatch.setenv("LLM_MODEL", "compatible-model")
    requests = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return b'{"choices": [{"message": {"content": "{}"}}]}'

    def fake_urlopen(request, timeout):
        requests.append(request)
        return Response()

    monkeypatch.setattr(processing.urllib.request, "urlopen", fake_urlopen)
    assert processing.openai_compatible_json("system", {"text": "test"}) == {}
    assert requests[0].full_url == "https://compatible.example/v7/chat/completions"
    assert requests[0].get_header("Authorization") == "Bearer generic-test-key"


def test_openai_compatible_rejects_malformed_provider_responses(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "sentinel-secret-for-test-only")
    monkeypatch.setenv("LLM_MODEL", "test-model")

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return b'{"choices": []}'

    monkeypatch.setattr(processing.urllib.request, "urlopen", lambda *args, **kwargs: Response())
    with pytest.raises(RuntimeError, match="invalid JSON"):
        processing.openai_compatible_json("system", {"text": "test"})
