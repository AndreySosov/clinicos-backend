from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from dotenv import load_dotenv

from clinicos.regulations.infrastructure.document_processing import (
    analyze_with_llm,
    extract_pdf_text,
    find_act_mentions,
)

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


@pytest.mark.skipif(
    not LIVE_ENABLED,
    reason="set CLINICOS_RUN_ROUTERAI_LIVE=1 to make one billable RouterAI request",
)
def test_one_live_routerai_analysis_of_saved_publication_659(monkeypatch):
    load_dotenv(REPOSITORY_ROOT / ".env", override=False)
    api_key = os.environ.get("ROUTERAI_API_KEY", "").strip()
    model = os.environ.get("ROUTERAI_MODEL", "").strip()
    if not api_key or not model:
        pytest.fail("Set ROUTERAI_API_KEY and ROUTERAI_MODEL in .env before opting in")

    # Force the generic OpenAI-compatible client to use the explicitly selected RouterAI values.
    monkeypatch.setenv("LLM_API_KEY", api_key)
    monkeypatch.setenv("LLM_MODEL", model)
    monkeypatch.setenv(
        "LLM_BASE_URL",
        os.environ.get("ROUTERAI_BASE_URL", "https://routerai.ru/api/v1"),
    )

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
