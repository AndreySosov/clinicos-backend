from __future__ import annotations

import json
import subprocess
import sys
import traceback
from datetime import date
from pathlib import Path
from types import SimpleNamespace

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


def test_extract_pdfium_text_layer_before_ocr_when_poppler_is_missing(monkeypatch, tmp_path):
    pdf = tmp_path / "document.pdf"
    pdf.write_bytes(b"%PDF-test")

    class TextPage:
        def __init__(self, value):
            self.value = value

        def get_text_bounded(self):
            return self.value

        def close(self):
            pass

    class Page:
        def __init__(self, value):
            self.value = value

        def get_textpage(self):
            return TextPage(self.value)

        def close(self):
            pass

    class Document:
        def __init__(self, _path):
            self.pages = [Page("Selectable PDFium text layer."), Page("")]

        def __len__(self):
            return len(self.pages)

        def __getitem__(self, index):
            return self.pages[index]

        def close(self):
            pass

    monkeypatch.setitem(sys.modules, "pypdfium2", SimpleNamespace(PdfDocument=Document))
    monkeypatch.setattr(processing.shutil, "which", lambda _command: None)
    monkeypatch.setattr(
        processing,
        "_ocr_pdf",
        lambda _path: pytest.fail("OCR must not run when PDFium finds a text layer"),
    )

    result = processing.extract_pdf_text(pdf)

    assert result.status == "text_layer"
    assert result.method == "pdfium"
    assert result.pages == ("Selectable PDFium text layer.", "")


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
                "affected_act_title": "Акт № 736",
                "classification": "change_detected",
                "change_nature": "amendment",
                "summary": "Изменение.",
                "change_basis": "Положение нормативного акта.",
                "source_quotes": [{"quote": "придуманная цитата", "page": 1}],
                "source_facts": [],
                "status": "needs_review",
            },
            [{"external_id": "act-1", "title": "Акт № 736"}],
            "исходный текст",
            "https://example.test/publication",
        )


def test_llm_accepts_unresolved_relation_as_needs_review(monkeypatch):
    requests = []

    def fake_json(system_prompt, payload, *, response_schema=None):
        requests.append(payload)
        return {
            "affected_act_external_id": "",
            "affected_act_title": "",
            "classification": "insufficient_information",
            "change_nature": "unclear",
            "summary": "По предоставленному фрагменту связь не установлена.",
            "change_basis": "",
            "source_quotes": [],
            "source_facts": [],
            "status": "needs_review",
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


def test_saved_legacy_routerai_payload_is_not_mistaken_for_current_schema(monkeypatch):
    fixture = json.loads(LIVE_659_FIXTURE.read_text(encoding="utf-8"))
    requests = []

    def replay_saved_response(system_prompt, payload, *, response_schema=None):
        requests.append(payload)
        return fixture["analysis_response"]

    monkeypatch.setattr(processing, "openai_compatible_json", replay_saved_response)
    with pytest.raises(RuntimeError, match="classification.*Field required"):
        processing.analyze_with_llm(
            publication_title=fixture["publication"]["title"],
            publication_url=fixture["publication"]["url"],
            publication_id=fixture["publication"]["id"],
            candidate_acts=fixture["candidate_acts"],
            text=fixture["ocr_text"],
            mentions=fixture["detected_number_mentions"],
            known_limitations=fixture["known_limitations"],
        )
    assert requests[0]["response_contract"]["version"] == (
        processing.PUBLICATION_ANALYSIS_SCHEMA_VERSION
    )
    assert requests[0]["response_contract"]["required_fields"] == (
        processing.PUBLICATION_ANALYSIS_JSON_SCHEMA["required"]
    )
    facts = processing._extract_effective_date_facts(
        fixture["ocr_text"], fixture["publication"]["url"]
    )
    assert facts


def test_publication_analysis_accepts_three_explicit_outcomes():
    base = {
        "affected_act_external_id": "",
        "affected_act_title": "",
        "classification": "not_relevant",
        "change_nature": "unclear",
        "summary": "Публикация касается темы вне рассматриваемой области.",
        "change_basis": "",
        "source_quotes": [],
        "source_facts": [],
        "status": "needs_review",
    }
    assert processing._validate_analysis(
        base, [], "Общий нерелевантный текст.", "https://example.test/publication"
    )["classification"] == "not_relevant"
    unclear = {
        **base,
        "classification": "insufficient_information",
        "summary": "Метаданных публикации недостаточно для оценки.",
    }
    assert processing._validate_analysis(
        unclear, [], "Текст.", "https://example.test/publication"
    )["classification"] == "insufficient_information"


def test_publication_analysis_validates_and_records_supplied_edition_pair():
    import hashlib

    previous_text = "Статья 18.1. Политика оператора публикуется."
    current_text = (
        "Статья 18.1. Политика оператора публикуется. "
        "Пересмотр проводится не реже одного раза в шесть месяцев."
    )
    quote = "Пересмотр проводится не реже одного раза в шесть месяцев."
    comparison = {
        "act_external_id": "law-152",
        "previous_version_id": "saved-version-1",
        "previous_valid_from": "2025-01-01",
        "previous_text": previous_text,
        "previous_sha256": hashlib.sha256(previous_text.encode()).hexdigest(),
        "current_version_id": "synthetic-version-2",
        "current_valid_from": "2027-01-01",
        "current_text": current_text,
        "current_sha256": hashlib.sha256(current_text.encode()).hexdigest(),
        "synthetic": True,
    }
    result = processing._validate_analysis(
        {
            "classification": "change_detected",
            "affected_act_external_id": "law-152",
            "affected_act_title": "152-ФЗ",
            "change_nature": "amendment",
            "summary": "Введён периодический пересмотр политики.",
            "change_basis": "Изменена часть 2 статьи 18.1.",
            "source_quotes": [{"quote": quote, "page": 1}],
            "source_facts": [
                {
                    "kind": "other",
                    "fact": "Политика пересматривается каждые шесть месяцев.",
                    "quote": quote,
                    "page": 1,
                }
            ],
            "status": "needs_review",
        },
        [{"external_id": "law-152", "title": "152-ФЗ"}],
        current_text,
        "https://example.test/synthetic-publication",
        act_version_comparison=comparison,
    )

    historical = result["historical_comparison"]
    assert historical["complete"] is True
    assert historical["synthetic"] is True
    assert historical["previous_sha256"] == comparison["previous_sha256"]
    assert historical["current_sha256"] == comparison["current_sha256"]
    assert "+Статья 18.1." in historical["diff"]
    assert "шесть месяцев" in historical["diff"]


def test_publication_analysis_does_not_accept_edition_pair_for_another_act():
    import hashlib

    text = "Изменение статьи 18.1."
    previous_text = "Предыдущая редакция статьи 18.1."
    comparison = {
        "act_external_id": "law-149",
        "previous_text": previous_text,
        "previous_sha256": hashlib.sha256(previous_text.encode()).hexdigest(),
        "current_text": text,
        "current_sha256": hashlib.sha256(text.encode()).hexdigest(),
    }
    result = processing._validate_analysis(
        {
            "classification": "change_detected",
            "affected_act_external_id": "law-152",
            "affected_act_title": "152-ФЗ",
            "change_nature": "amendment",
            "summary": "Изменена статья.",
            "change_basis": "Основание приведено в цитате.",
            "source_quotes": [{"quote": text, "page": 1}],
            "source_facts": [],
            "status": "needs_review",
        },
        [{"external_id": "law-152", "title": "152-ФЗ"}],
        text,
        "https://example.test/synthetic-publication",
        act_version_comparison=comparison,
    )
    assert result["historical_comparison"]["complete"] is False


@pytest.mark.parametrize("summary", [None, "", 4])
def test_publication_analysis_requires_nonempty_string_summary(summary):
    response = {
        "classification": "insufficient_information",
        "affected_act_external_id": "",
        "affected_act_title": "",
        "change_nature": "unclear",
        "summary": summary,
        "change_basis": "",
        "source_quotes": [],
        "source_facts": [],
        "status": "needs_review",
    }
    with pytest.raises(RuntimeError, match="schema validation failed"):
        processing._validate_analysis(response, [], "Текст", "https://example.test/publication")


def test_publication_analysis_rejects_missing_summary():
    response = {
        "classification": "not_relevant",
        "affected_act_external_id": "",
        "affected_act_title": "",
        "change_nature": "unclear",
        "change_basis": "",
        "source_quotes": [],
        "source_facts": [],
        "status": "needs_review",
    }
    with pytest.raises(RuntimeError, match="summary.*Field required"):
        processing._validate_analysis(response, [], "Текст", "https://example.test/publication")


def test_publication_analysis_rejects_whitespace_only_summary():
    response = {
        "classification": "insufficient_information",
        "affected_act_external_id": "",
        "affected_act_title": "",
        "change_nature": "unclear",
        "summary": "   ",
        "change_basis": "",
        "source_quotes": [],
        "source_facts": [],
        "status": "needs_review",
    }
    with pytest.raises(RuntimeError, match="empty change summary"):
        processing._validate_analysis(response, [], "Текст", "https://example.test/publication")


@pytest.mark.parametrize(
    ("content", "finish_reason", "expected"),
    [
        (
            json.dumps(
                {
                    "classification": "not_relevant",
                    "affected_act_external_id": "",
                    "affected_act_title": "",
                    "change_nature": "unclear",
                    "summary": "Публикация не относится к сфере медицинских организаций.",
                    "change_basis": "",
                    "source_quotes": [],
                    "source_facts": [],
                    "status": "needs_review",
                }
            ),
            "stop",
            "not_relevant",
        ),
        (
            json.dumps(
                {
                    "classification": "insufficient_information",
                    "affected_act_external_id": "",
                    "affected_act_title": "",
                    "change_nature": "unclear",
                    "summary": "По заголовку публикации нельзя установить её предмет.",
                    "change_basis": "",
                    "source_quotes": [],
                    "source_facts": [],
                    "status": "needs_review",
                }
            ),
            "stop",
            "insufficient_information",
        ),
        (
            json.dumps(
                {
                    "classification": "not_relevant",
                    "affected_act_external_id": "",
                    "affected_act_title": "",
                    "change_nature": "unclear",
                    "change_basis": "",
                    "source_quotes": [],
                    "source_facts": [],
                    "status": "needs_review",
                }
            ),
            "stop",
            "schema validation failed",
        ),
        (
            json.dumps(
                {
                    "classification": "not_relevant",
                    "affected_act_external_id": "",
                    "affected_act_title": "",
                    "change_nature": "unclear",
                    "summary": "",
                    "change_basis": "",
                    "source_quotes": [],
                    "source_facts": [],
                    "status": "needs_review",
                }
            ),
            "stop",
            "schema validation failed",
        ),
        (
            json.dumps(
                {
                    "classification": "not_relevant",
                    "affected_act_external_id": "",
                    "affected_act_title": "",
                    "change_nature": "unclear",
                    "summary": 7,
                    "change_basis": "",
                    "source_quotes": [],
                    "source_facts": [],
                    "status": "needs_review",
                }
            ),
            "stop",
            "schema validation failed",
        ),
        ("{invalid json", "stop", "invalid JSON"),
        ("{}", "length", "truncated"),
    ],
)
def test_mocked_http_publication_response_contract(content, finish_reason, expected, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL", "compatible-test-model")
    monkeypatch.setenv("LLM_BASE_URL", "https://compatible.example/v1")

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            provider_payload = {
                "id": "qa-response",
                "choices": [
                    {"finish_reason": finish_reason, "message": {"content": content}}
                ],
            }
            return json.dumps(provider_payload).encode()

    monkeypatch.setattr(
        processing.urllib.request, "urlopen", lambda *args, **kwargs: Response()
    )
    def call():
        return processing.analyze_with_llm(
            publication_title="Контрольная публикация",
            publication_url="https://example.test/publication",
            publication_id="publication-1",
            candidate_acts=[],
            text="Текст публикации.",
            mentions=[],
        )
    if expected in {"not_relevant", "insufficient_information"}:
        assert call()["classification"] == expected
    else:
        with pytest.raises(RuntimeError, match=expected):
            call()


def test_analysis_context_stays_within_character_limit_and_marks_omissions():
    context = processing._analysis_context("А" * (processing._MAX_ANALYSIS_CHARS + 5000), [])
    assert len(context) <= processing._MAX_ANALYSIS_CHARS
    assert "КОНТЕКСТ СОКРАЩЁН" in context


def test_llm_rejects_non_candidate_act_as_ambiguous_basis():
    with pytest.raises(RuntimeError, match="outside the supplied candidate list"):
        processing._validate_analysis(
            {
                "classification": "change_detected",
                "affected_act_external_id": "act-unknown",
                "affected_act_title": "Неизвестный акт",
                "change_nature": "amendment",
                "summary": "Предполагаемое изменение.",
                "change_basis": "Положение документа.",
                "source_quotes": [{"quote": "Положение изменено", "page": 1}],
                "source_facts": [],
                "status": "needs_review",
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
    with pytest.raises(RuntimeError, match="invalid JSON|empty response"):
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


def test_act_mention_roles_exclude_bibliography_and_non_amendment_reference():
    catalog = [
        {
            "external_id": "law-52",
            "title": "Федеральный закон от 30.03.1999 № 52-ФЗ",
            "number": "52-ФЗ",
            "act_type": "Федеральный закон",
            "adopted_on": "1999-03-30",
            "issuing_authority": "Российская Федерация",
        },
        {
            "external_id": "law-149",
            "title": "Федеральный закон от 27.07.2006 № 149-ФЗ",
            "number": "149-ФЗ",
            "act_type": "Федеральный закон",
            "adopted_on": "2006-07-27",
            "issuing_authority": "Российская Федерация",
        },
        {
            "external_id": "law-152",
            "title": "Федеральный закон от 27.07.2006 № 152-ФЗ",
            "number": "152-ФЗ",
            "act_type": "Федеральный закон",
            "adopted_on": "2006-07-27",
            "issuing_authority": "Российская Федерация",
        },
    ]
    text = (
        "Собрание законодательства Российской Федерации, 2004, № 52, ст. 5275. "
        "В соответствии с Федеральным законом от 27 июля 2006 года № 149-ФЗ. "
        "Статья 5. О внесении изменения в Федеральный закон от 27 июля 2006 года "
        "№ 152-ФЗ: часть 1 статьи 9 дополнить новым предложением."
    )
    mentions = processing.find_act_mentions(
        text,
        catalog,
        publication_title="Федеральный закон от 24 июня 2025 года № 152-ФЗ",
    )
    by_id = {mention["act_external_id"]: mention["relation_role"] for mention in mentions}
    assert by_id["law-52"] == "bibliographic_reference"
    assert by_id["law-149"] == "legal_act_reference"
    assert by_id["law-152"] == "amendment_target"
    post_reference_amendment = processing.find_act_mentions(
        "Федеральный закон от 27.07.2006 № 152-ФЗ. Изменяется часть 2 статьи 18.1.",
        catalog,
    )
    assert post_reference_amendment[0]["relation_role"] == "amendment_target"
    collision = processing.find_act_mentions(
        "В таблице указано значение № 152 для строки, без реквизитов акта.",
        [catalog[2]],
    )
    assert collision[0]["relation_role"] == "numeric_collision"


def test_candidate_processing_preserves_ocr_and_llm_failures():
    pdf = Path(__file__)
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


def test_candidate_processing_passes_saved_previous_edition_to_analyzer():
    observed = {}
    current_text = (
        "Статья 1. Внесение изменения в Федеральный закон от 27.07.2006 № 152-ФЗ.\n"
        "Статья 18.1. Новая редакция текста акта."
    )
    previous_text = "Предыдущая редакция 152-ФЗ. Статья 18.1."
    metadata = {
        "official_title": "Синтетическая редакция 152-ФЗ",
        "candidate_act_external_ids": ["law-152"],
        "synthetic_previous_act_edition": {
            "act_external_id": "law-152",
            "version_id": "saved-version-1",
            "valid_from": "2025-01-01",
            "text": previous_text,
            "synthetic": True,
        },
        "synthetic_current_act_edition": {
            "act_external_id": "law-152",
            "version_id": "synthetic-version-2",
            "valid_from": "2027-01-01",
            "text": "Синтетическая новая редакция 152-ФЗ.",
            "synthetic": True,
        },
    }

    def analyzer(**kwargs):
        observed.update(kwargs)
        return {"analysis": "captured"}

    processed, state = processing.process_candidate_document(
        path=Path(__file__),
        source_metadata=metadata,
        watched_acts=[LegalAct(external_id="law-152", title="152-ФЗ", number="152-ФЗ")],
        publication_id="synthetic-publication-1",
        publication_url="https://example.test/synthetic-publication",
        text_extractor=lambda _path: processing.PdfText(
            "text_layer", "test-fixture", (current_text,)
        ),
        change_analyzer=analyzer,
    )

    assert state == "needs_review"
    assert "synthetic_previous_act_edition" not in processed
    assert "synthetic_current_act_edition" not in processed
    assert observed["act_version_comparison"]["act_external_id"] == "law-152"
    assert observed["act_version_comparison"]["previous_text"] == previous_text
    assert observed["act_version_comparison"]["current_text"] == (
        "Синтетическая новая редакция 152-ФЗ."
    )
    assert observed["act_version_comparison"]["current_sha256"]


def test_failed_analysis_can_retry_saved_publication_without_reusing_stale_numeric_candidates(
):
    pdf = Path(__file__)
    text = (
        "Собрание законодательства Российской Федерации, 2004, № 52, ст. 5275. "
        "Статья 5. О внесении изменения в Федеральный закон от 27 июля 2006 года "
        "№ 152-ФЗ: часть 1 статьи 9 дополнить новым предложением."
    )
    metadata = {
        "candidate_act_external_ids": ["law-52", "law-152"],
        "detected_act_mentions": [{"act_external_id": "law-52", "match_basis": "act_number_only"}],
        "extracted_text": text,
        "text_extraction": {"status": "text_layer", "method": "pdftotext"},
        "official_title": "Поправки",
    }
    acts = [
        LegalAct(external_id="law-52", title="Федеральный закон № 52-ФЗ", number="52-ФЗ"),
        LegalAct(
            external_id="law-152",
            title="Федеральный закон № 152-ФЗ",
            number="152-ФЗ",
            act_type="Федеральный закон",
            adopted_on=date(2006, 7, 27),
            issuing_authority="Российская Федерация",
        ),
    ]
    failed, failed_state = processing.process_candidate_document(
        path=pdf,
        source_metadata=metadata,
        watched_acts=acts,
        publication_id="publication-1",
        publication_url="https://example.test/publication",
        change_analyzer=lambda **kwargs: _raise_model_error(),
    )
    assert failed_state == "analysis_failed"

    observed = {}

    def fixed_analyzer(**kwargs):
        observed["candidate_ids"] = [act["external_id"] for act in kwargs["candidate_acts"]]
        observed["adopted_on"] = kwargs["candidate_acts"][0]["adopted_on"]
        return {
            "classification": "change_detected",
            "affected_act_external_id": "law-152",
            "affected_act_title": "Федеральный закон № 152-ФЗ",
            "change_nature": "amendment",
            "summary": "Изменяется часть 1 статьи 9 закона о персональных данных.",
            "change_basis": "Статья 5 предписывает дополнить часть 1 статьи 9.",
            "source_quotes": [{
                "quote": (
                    "Статья 5. О внесении изменения в Федеральный закон от 27 июля 2006 года "
                    "№ 152-ФЗ: часть 1 статьи 9 дополнить новым предложением."
                ),
                "page": 1,
            }],
            "source_facts": [],
            "status": "needs_review",
        }

    retried, retry_state = processing.process_candidate_document(
        path=pdf,
        source_metadata=failed,
        watched_acts=acts,
        publication_id="publication-1",
        publication_url="https://example.test/publication",
        change_analyzer=fixed_analyzer,
    )
    assert retry_state == "needs_review"
    assert observed["candidate_ids"] == ["law-152"]
    assert observed["adopted_on"] == "2006-07-27"
    assert retried["analysis_status"] == "completed"
    assert retried["change_analysis"]["classification"] == "change_detected"
    assert retried["candidate_act_external_ids"] == ["law-152"]


def _raise_model_error():
    raise RuntimeError("model offline")


def test_failed_retry_does_not_leave_previous_analysis_visible():
    pdf = Path(__file__)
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
        "classification": "change_detected",
        "affected_act_external_id": "0001202305120025",
        "affected_act_title": "Постановление Правительства РФ № 736",
        "change_nature": "repeal",
        "summary": "В тексте предложена отмена положения постановления.",
        "change_basis": "Пункт постановления отменён согласно цитируемому положению.",
        "source_quotes": [{"quote": quote, "page": 2}],
        "source_facts": [],
        "status": "needs_review",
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
    assert request_body["response_format"]["type"] == "json_schema"
    assert request_body["response_format"]["json_schema"]["strict"] is True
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


def test_openai_gpt6_can_disable_implicit_prompt_cache_writes(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("LLM_MODEL", "gpt-6.1-sol")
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
    payload = json.loads(requests[0].data.decode("utf-8"))
    assert payload["prompt_cache_options"] == {"mode": "explicit"}
    assert "prompt_cache_breakpoint" not in requests[0].data.decode("utf-8")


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
    with pytest.raises(RuntimeError, match="invalid JSON|empty response"):
        processing.openai_compatible_json("system", {"text": "test"})


def test_openai_compatible_rejects_truncated_completion(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL", "test-model")

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return b'{"choices": [{"finish_reason": "length", "message": {"content": "{}"}}]}'

    monkeypatch.setattr(processing.urllib.request, "urlopen", lambda *args, **kwargs: Response())
    with pytest.raises(RuntimeError, match="truncated"):
        processing.openai_compatible_json("system", {"text": "test"})
