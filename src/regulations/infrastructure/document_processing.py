from __future__ import annotations

import difflib
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from config import get_settings
from regulations.domain import LegalAct

_ACT_NUMBER = re.compile(
    r"(?:№|\bN(?:[eеº°oO])?)\s*(\d{1,5})(?:-[А-ЯЁA-Z0-9]+)?",
    re.IGNORECASE,
)
_WHITESPACE = re.compile(r"\s+")
_MAX_ANALYSIS_CHARS = 48_000
_RUSSIAN_MONTHS = {
    "января": 1,
    "февраля": 2,
    "марта": 3,
    "апреля": 4,
    "мая": 5,
    "июня": 6,
    "июля": 7,
    "августа": 8,
    "сентября": 9,
    "октября": 10,
    "ноября": 11,
    "декабря": 12,
}
_RUSSIAN_DATE = re.compile(
    r"(?P<day>\d{1,2})\s+(?P<month>января|февраля|марта|апреля|мая|июня|"
    r"июля|августа|сентября|октября|ноября|декабря)\s+(?P<year>\d{4})\s*г\.?",
    re.IGNORECASE,
)
PUBLICATION_ANALYSIS_PROMPT_VERSION = "publication-analysis-v3"
PUBLICATION_ANALYSIS_SCHEMA_VERSION = "publication-analysis-v1"


class _StrictResponseModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _SourceQuote(_StrictResponseModel):
    quote: str = Field(min_length=1)
    page: int = Field(ge=1)


class _SourceFact(_StrictResponseModel):
    kind: Literal["approved_regulation", "effective_date", "repealed_provision", "other"]
    fact: str = Field(min_length=1)
    quote: str = Field(min_length=1)
    page: int = Field(ge=1)


class PublicationAnalysisResponse(_StrictResponseModel):
    classification: Literal[
        "change_detected", "not_relevant", "insufficient_information"
    ]
    affected_act_external_id: str
    affected_act_title: str
    change_nature: Literal["amendment", "repeal", "replacement", "other", "unclear"]
    summary: str = Field(min_length=1)
    change_basis: str
    source_quotes: list[_SourceQuote]
    source_facts: list[_SourceFact]
    status: Literal["needs_review"]

    @model_validator(mode="after")
    def validate_classification(self):
        if self.classification == "change_detected":
            if not self.affected_act_external_id or self.change_nature == "unclear":
                raise ValueError("change_detected requires an affected act and change nature")
            if not self.change_basis.strip() or not self.source_quotes:
                raise ValueError("change_detected requires basis and source evidence")
        elif self.classification == "not_relevant":
            if self.affected_act_external_id or self.change_nature != "unclear":
                raise ValueError("not_relevant cannot claim an affected act or change nature")
            if not self.summary.strip():
                raise ValueError("not_relevant requires an explanation")
        elif self.change_nature != "unclear":
            raise ValueError("insufficient_information must keep change_nature unclear")
        return self


PUBLICATION_ANALYSIS_JSON_SCHEMA = PublicationAnalysisResponse.model_json_schema()


@dataclass(frozen=True)
class PdfText:
    status: str
    method: str | None
    pages: tuple[str, ...] = ()
    error: str | None = None

    @property
    def text(self) -> str:
        return "\f".join(self.pages)


def extract_pdf_text(path: Path) -> PdfText:
    """Read a PDF text layer before using Tesseract OCR."""
    settings = get_settings()
    pdftotext = settings.pdftotext or shutil.which("pdftotext")
    if not pdftotext:
        text_layer = _extract_pdfium_text(path)
        if text_layer is not None:
            return text_layer
        ocr = _ocr_pdf(path)
        if ocr.status == "ocr_unavailable":
            return PdfText(
                ocr.status,
                ocr.method,
                error=f"pdftotext was not found; {ocr.error}",
            )
        return ocr
    try:
        result = subprocess.run(
            [pdftotext, "-layout", "-enc", "UTF-8", str(path), "-"],
            capture_output=True,
            check=False,
            timeout=90,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return PdfText("extraction_failed", "pdftotext", error=_error_text(exc))
    if result.returncode:
        return PdfText(
            "extraction_failed",
            "pdftotext",
            error=result.stderr.decode("utf-8", errors="replace")[:1500]
            or f"pdftotext exited with code {result.returncode}",
        )

    pages = _split_pages(result.stdout.decode("utf-8", errors="replace"))
    if any(_has_readable_text(page) for page in pages):
        return PdfText("text_layer", "pdftotext", pages=pages)

    return _ocr_pdf(path)


def _extract_pdfium_text(path: Path) -> PdfText | None:
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return None

    try:
        document = pdfium.PdfDocument(str(path))
        pages: list[str] = []
        try:
            for page_index in range(len(document)):
                page = document[page_index]
                try:
                    text_page = page.get_textpage()
                    try:
                        pages.append(text_page.get_text_bounded())
                    finally:
                        text_page.close()
                finally:
                    page.close()
        finally:
            document.close()
    except Exception:
        return None
    if any(_has_readable_text(page) for page in pages):
        return PdfText("text_layer", "pdfium", tuple(pages))
    return None


def _ocr_pdf(path: Path) -> PdfText:
    settings = get_settings()
    pdftoppm = settings.pdftoppm or shutil.which("pdftoppm")
    tesseract = settings.tesseract or shutil.which("tesseract")
    if not tesseract:
        return PdfText(
            "ocr_unavailable",
            None,
            error="Scanned PDF has no text layer and Tesseract OCR was not found",
        )
    pdfium = None
    if not pdftoppm:
        try:
            import pypdfium2 as pdfium
        except ImportError:
            return PdfText(
                "ocr_unavailable",
                None,
                error="Scanned PDF has no text layer; neither pdftoppm nor PDFium is available",
            )

    try:
        with tempfile.TemporaryDirectory(prefix="clinicos-ocr-") as temporary:
            prefix = Path(temporary) / "page"
            if pdftoppm:
                render = subprocess.run(
                    [pdftoppm, "-r", "300", "-png", "-gray", str(path), str(prefix)],
                    capture_output=True,
                    check=False,
                    timeout=180,
                )
                if render.returncode:
                    return PdfText(
                        "ocr_failed",
                        "tesseract",
                        error=render.stderr.decode("utf-8", errors="replace")[:1500]
                        or f"pdftoppm exited with code {render.returncode}",
                    )
            else:
                document = pdfium.PdfDocument(str(path))
                try:
                    for page_index in range(len(document)):
                        page = document[page_index]
                        try:
                            bitmap = page.render(scale=300 / 72, grayscale=True)
                            try:
                                bitmap.to_pil().save(f"{prefix}-{page_index + 1}.png")
                            finally:
                                bitmap.close()
                        finally:
                            page.close()
                finally:
                    document.close()

            images = sorted(Path(temporary).glob("page-*.png"), key=_page_number)
            if not images:
                return PdfText(
                    "ocr_failed", "tesseract", error="PDF rasterization produced no pages"
                )
            pages: list[str] = []
            for image_path in images:
                tesseract_command = [
                    tesseract,
                    str(image_path),
                    "stdout",
                    "-l",
                    "rus+eng",
                    "--psm",
                    "6",
                ]
                tessdata_dir = settings.tessdata_dir
                if tessdata_dir:
                    tesseract_command.extend(["--tessdata-dir", tessdata_dir])
                recognized = subprocess.run(
                    tesseract_command,
                    capture_output=True,
                    check=False,
                    timeout=90,
                )
                if recognized.returncode:
                    error = recognized.stderr.decode("utf-8", errors="replace")[:1500]
                    return PdfText(
                        "ocr_failed",
                        "tesseract",
                        error=error or f"tesseract exited with code {recognized.returncode}",
                    )
                pages.append(recognized.stdout.decode("utf-8", errors="replace"))
            if not any(_has_readable_text(page) for page in pages):
                return PdfText(
                    "ocr_failed", "tesseract", tuple(pages), "OCR produced no readable text"
                )
            return PdfText("ocr_completed", "tesseract", tuple(pages))
    except Exception as exc:
        return PdfText("ocr_failed", "tesseract", error=_error_text(exc))


def find_act_mentions(
    text: str,
    acts: list[dict[str, Any]],
    *,
    publication_id: str | None = None,
    publication_title: str | None = None,
) -> list[dict[str, Any]]:
    """Classify formal citations using citation role and available act metadata."""
    pages = _split_pages(text)
    mentions: list[dict[str, Any]] = []
    for act in acts:
        numbers = {match.group(1) for match in _ACT_NUMBER.finditer(act["title"])}
        explicit_number = act.get("number")
        if explicit_number and explicit_number.isdigit() and len(explicit_number) <= 5:
            numbers.add(explicit_number)
        elif act["external_id"].isdigit() and len(act["external_id"]) <= 5:
            numbers.add(act["external_id"])
        for page_number, page in enumerate(pages, start=1):
            for number in numbers:
                citation = re.compile(
                    rf"(?:№|\bN(?:[eеº°oO])?)\s*{re.escape(number)}\b(?:-[А-ЯЁA-Z0-9]+)?",
                    re.IGNORECASE,
                )
                for match in citation.finditer(page):
                    start = max(0, match.start() - 240)
                    end = min(len(page), match.end() + 240)
                    quote = _WHITESPACE.sub(" ", page[start:end]).strip()
                    role, reason = _citation_role(
                        page,
                        match.start(),
                        match.end(),
                        act,
                        publication_id,
                        publication_title,
                    )
                    mentions.append(
                        {
                            "act_external_id": act["external_id"],
                            "act_title": act["title"],
                            "number": number,
                            "page": page_number,
                            "quote": quote,
                            "match_basis": "number_with_context",
                            "relation_role": role,
                            "relation_reason": reason,
                            "relation_state": "needs_review",
                        }
                    )
    return _unique_mentions(mentions)


def _citation_role(
    page: str,
    start: int,
    end: int,
    act: dict[str, Any],
    publication_id: str | None,
    publication_title: str | None,
) -> tuple[str, str]:
    """Avoid treating collection numbers and the amending act itself as targets."""
    context_start = max(0, start - 120)
    context_end = min(len(page), end + 120)
    context = _normalize_text(page[context_start:context_end])
    before = _normalize_text(page[max(0, start - 180):start])
    preceding_reference = _normalize_text(page[max(0, start - 115):start])
    following_reference = _normalize_text(page[end:min(len(page), end + 45)])
    year_issue = re.search(r"\b(?:19|20)\d{2},?\s*$", preceding_reference)
    if (
        re.search(r"(?:собрание законодательства|ведомости)[^.;]{0,90}$", preceding_reference)
        or (
            year_issue
            and re.match(r",?\s*(?:ст|сt|cr|ct)\.?\s*\d", following_reference)
        )
    ):
        return "bibliographic_reference", "Номер указан как выпуск официального сборника."

    act_number = str(act.get("number") or "")
    act_date = act.get("adopted_on")
    act_date_text = act_date.isoformat() if hasattr(act_date, "isoformat") else str(act_date or "")
    date_matches = [
        act_date_text,
        re.sub(r"^(\d{4})-(\d{2})-(\d{2})$", r"\3.\2.\1", act_date_text),
    ] if act_date_text else []
    if act_date_text:
        try:
            parsed_date = date.fromisoformat(act_date_text[:10])
            month_name = next(
                name for name, month_number in _RUSSIAN_MONTHS.items()
                if month_number == parsed_date.month
            )
            date_matches.append(f"{parsed_date.day} {month_name} {parsed_date.year}")
        except (ValueError, StopIteration):
            pass
    date_match = any(_normalize_text(value) in context for value in date_matches if value)
    type_text = _normalize_text(str(act.get("act_type") or ""))
    authority = _normalize_text(str(act.get("issuing_authority") or ""))
    generic_authority_tokens = {
        "россия",
        "российская",
        "российской",
        "федерация",
        "федерации",
        "рф",
    }
    authority_tokens = [
        token
        for token in authority.split()
        if len(token) > 4 and token not in generic_authority_tokens
    ]
    type_tokens = [token for token in type_text.split() if len(token) > 3]
    type_match = bool(
        type_tokens and all(token in context for token in type_tokens)
    )
    authority_match = bool(
        authority_tokens and any(token in context for token in authority_tokens)
    )
    identity_match = date_match or type_match or authority_match
    formal_act_marker = bool(
        re.search(
            r"федеральн\w*\s+закон|закон\s+рф|постановлен(?:ие|ия|ием|ию|ии)|"
            r"приказ\w*|кодекс\w*|указ(?:ом|а|у|е)(?:\s|№)|"
            r"распоряжен\w*|нормативн\w*\s+акт",
            context,
        )
    )
    current_id = str(act.get("external_id") or "")
    normalized_publication_title = _normalize_text(publication_title or "")
    title_match = bool(
        normalized_publication_title
        and act_number
        and re.search(
            rf"(?<!\d){re.escape(act_number)}(?:-?[а-яa-z]{0,3})?(?!\d)",
            normalized_publication_title,
        )
        and any(
            _normalize_text(value) in normalized_publication_title
            for value in date_matches
            if value
        )
    )
    local_signature = _normalize_text(page[max(0, start - 65):min(len(page), end + 65)])
    signature_match = bool(
        date_match
        and re.search(r"москва.{0,60}кремль|кремль.{0,60}москва", local_signature)
    )
    if (current_id and publication_id and current_id == publication_id) or (
        date_match and (title_match or signature_match)
    ):
        return "source_publication_reference", "Ссылка относится к самой публикации-поправке."

    following = _normalize_text(page[end:min(len(page), end + 180)])
    amendment = re.search(
        r"(?:внести|вносятся|внесены|дополнить|дополняется|изложить|излагается|"
        r"заменить|признать\s+утративш|исключить).{0,180}$",
        before,
    ) or re.search(
        r"(?:изменения\s+в|изменение\s+в|в\s+части\s+изменения).{0,180}$",
        before,
    ) or re.search(
        r"^[\s:;,.—-]{0,20}(?:изменяется|подлежит\s+изменению).{0,100}",
        following,
    )
    if amendment:
        return "amendment_target", "Формальная ссылка сопровождается маркером внесения изменения."
    if identity_match:
        return (
            "legal_act_reference",
            "Реквизиты указывают на акт, но роль ссылки не является изменением.",
        )
    if not formal_act_marker:
        return (
            "numeric_collision",
            "Совпало только число; рядом нет достаточных признаков реквизитов правового акта.",
        )
    return "uncertain_reference", "Номер похож на реквизит акта, но контекста недостаточно."


def analyze_with_llm(
    *,
    publication_title: str,
    publication_url: str,
    publication_id: str,
    candidate_acts: list[dict[str, str]],
    text: str,
    mentions: list[dict[str, Any]],
    known_limitations: list[str] | None = None,
    act_version_comparison: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Ask the configured model for a review proposal; it never confirms a relation."""
    context = _analysis_context(text, mentions)
    prompt_mentions = [
        {
            key: value
            for key, value in mention.items()
            if key != "quote"
        }
        | {"quote": mention["quote"][-160:]}
        for mention in mentions
        if mention.get("relation_role") in {"amendment_target", "uncertain_reference"}
    ]
    limitations = _analysis_limitations(
        known_limitations or [],
        len(_full_analysis_context(text)) > _MAX_ANALYSIS_CHARS,
        has_full_act_text=act_version_comparison is not None,
    )
    schema = {
        "version": PUBLICATION_ANALYSIS_SCHEMA_VERSION,
        "required_fields": PUBLICATION_ANALYSIS_JSON_SCHEMA["required"],
        "source_quote_fields": PUBLICATION_ANALYSIS_JSON_SCHEMA["$defs"][
            "_SourceQuote"
        ]["required"],
        "source_fact_fields": PUBLICATION_ANALYSIS_JSON_SCHEMA["$defs"][
            "_SourceFact"
        ]["required"],
    }
    version_context = None
    if act_version_comparison:
        version_context = {
            key: value
            for key, value in act_version_comparison.items()
            if key
            in {
                "act_external_id",
                "previous_version_id",
                "previous_valid_from",
                "previous_text",
                "previous_sha256",
                "current_version_id",
                "current_valid_from",
                "current_text",
                "current_sha256",
                "synthetic",
            }
        }
    prompt = {
        "publication": {
            "id": publication_id,
            "title": publication_title,
            "url": publication_url,
        },
        "candidate_acts": candidate_acts,
        "candidate_act_context": {
            "available": "supplied identifiers, titles, number, act type, date, and authority",
            "full_consolidated_text_supplied": version_context is not None,
        },
        "act_version_comparison": version_context,
        "detected_number_mentions": prompt_mentions,
        "document_text": context,
        "known_limitations": limitations,
        "response_contract": schema,
        "rules": [
            "Отвечай по-русски и только JSON без markdown.",
            (
                "classification обязательно: change_detected, not_relevant или "
                "insufficient_information."
            ),
            "Всегда заполняй непустой summary как краткое объяснение результата анализа.",
            (
                "not_relevant означает явную нерелевантность; при нехватке метаданных "
                "используй insufficient_information."
            ),
            (
                "insufficient_information означает, что вывод по материалам сделать нельзя; "
                "сохраняй change_nature=unclear."
            ),
            (
                "change_detected допустим только при указании акта, основания и хотя бы "
                "одной точной цитаты."
            ),
            "Совпадение номера или названия не подтверждает юридическую связь.",
            "Выбирай затронутый акт только из candidate_acts; иначе используй пустую строку.",
            "Характер и описание опирай только на текст публикации.",
            "change_basis должен называть норму только при наличии точного подтверждения в цитате.",
            "При классифицированном изменении верни непустой change_basis и хотя бы одну цитату.",
            "Каждая source_quotes.quote должна быть точной подстрокой document_text.",
            "Для каждого source_facts факта укажи точную цитату и страницу первоисточника.",
            (
                "Верни отдельные факты об утверждённом новом регулировании, датах вступления "
                "в силу и отменённых положениях, если они прямо указаны."
            ),
            (
                "Если act_version_comparison передан, самостоятельно сравни полные старую и "
                "новую редакции. Не считай готовый diff юридическим выводом; назови точное "
                "изменённое положение и опирайся на новую редакцию."
                if version_context
                else (
                    "Не утверждай полноту сравнения с прежней редакцией: "
                    "её полный текст не передан."
                )
            ),
            "В source_quotes.quote указывай только цитату, без маркера СТРАНИЦА.",
            "Не выдумывай цитаты/страницы; если доказательств мало, укажи unclear и пустые цитаты.",
            "Всегда устанавливай status=needs_review.",
            (
                "Не делай вывод о содержании полной редакции candidate_act, кроме сравнения "
                "двух текстов в act_version_comparison."
                if version_context
                else (
                    "Не делай вывод о содержании полной редакции candidate_act: "
                    "её текст не предоставлен."
                )
            ),
        ],
    }
    if version_context and version_context.get("synthetic") is True:
        prompt["rules"].append(
            "Синтетические редакции задают только гипотетическое изменение в изолированном "
            "QA: анализируй их содержание как условную норму этого теста, но не заявляй о "
            "реальном изменении законодательства и не объявляй материал нерелевантным только "
            "из-за его синтетичности."
        )
    analysis = openai_compatible_json(
        "Ты помощник для предварительного анализа нормативных актов.",
        prompt,
        response_schema=PUBLICATION_ANALYSIS_JSON_SCHEMA,
    )
    return _validate_analysis(
        analysis,
        candidate_acts,
        text,
        publication_url,
        known_limitations=limitations,
        act_version_comparison=act_version_comparison,
    )


def openai_compatible_json(
    system_prompt: str,
    user_payload: dict[str, Any],
    *,
    response_schema: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Call a configured OpenAI-compatible provider and parse its JSON-object response."""
    settings = get_settings()
    api_key = settings.llm_api_key
    model = settings.llm_model
    base_url = settings.llm_base_url
    if not api_key:
        raise RuntimeError("Set LLM_API_KEY in .env")
    if not model:
        raise RuntimeError("Set LLM_MODEL in .env")
    response_format: dict[str, Any] = {"type": "json_object"}
    if response_schema and urlsplit(base_url).hostname == "api.openai.com":
        response_format = {
            "type": "json_schema",
            "json_schema": {
                "name": "publication_analysis",
                "strict": True,
                "schema": response_schema,
            },
        }
    payload = {
        "model": model,
        "stream": False,
        "response_format": response_format,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
        ],
    }
    if urlsplit(base_url).hostname == "api.openai.com" and model.lower().startswith("gpt-6"):
        # GPT-6 automatic prompt caching charges cache writes. Explicit mode
        # without breakpoints disables implicit writes for this Chat Completions call.
        payload["prompt_cache_options"] = {"mode": "explicit"}
    # OpenAI reasoning models default to a non-none reasoning effort and reject
    # temperature controls in that mode. Keep deterministic temperature for
    # ordinary OpenAI-compatible chat models.
    if not _is_openai_reasoning_model(base_url, model):
        payload["temperature"] = 0
    request_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=request_body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=240) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"LLM request failed with HTTP {exc.code}") from None
    except (OSError, TimeoutError, urllib.error.URLError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"LLM request failed: {_error_text(exc)}") from None

    try:
        choice = result["choices"][0]
        message = choice["message"]
        finish_reason = choice.get("finish_reason")
        if finish_reason == "length":
            raise RuntimeError("LLM provider response was truncated (finish_reason=length)")
        if finish_reason == "content_filter":
            raise RuntimeError("LLM provider response was blocked by a content filter")
        if message.get("refusal"):
            raise RuntimeError("LLM provider refused the request")
        content = message["content"]
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("LLM provider returned empty response content")
        parsed = json.loads(content)
    except RuntimeError:
        raise
    except (IndexError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError("LLM provider returned invalid JSON") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("LLM provider must return a JSON object")
    return parsed


def _is_openai_reasoning_model(base_url: str, model: str) -> bool:
    if urlsplit(base_url).hostname != "api.openai.com":
        return False
    return bool(re.match(r"^(?:gpt-[56][.-]|o[134](?:[.-]|$))", model, re.IGNORECASE))


def process_candidate_document(
    *,
    path: Path,
    source_metadata: dict[str, Any],
    watched_acts: list[LegalAct],
    publication_id: str,
    publication_url: str,
    text_extractor=extract_pdf_text,
    change_analyzer=analyze_with_llm,
) -> tuple[dict[str, Any], str]:
    """Extract, locate watchlist act citations, analyze, and preserve explicit failures."""
    metadata = dict(source_metadata)
    # A retry starts a new attempt. Never present an older analysis or impact as
    # the result of this attempt if extraction or analysis fails.
    stale_analysis_keys = (
        "change_analysis",
        "document_impacts",
        "analysis_error",
        "document_proposal_error",
    )
    for stale_key in stale_analysis_keys:
        metadata.pop(stale_key, None)
    cached_text = metadata.get("extracted_text")
    cached_state = metadata.get("text_extraction") or {}
    if cached_text and cached_state.get("status") in {"text_layer", "ocr_completed"}:
        extracted = PdfText(
            cached_state["status"],
            cached_state.get("method"),
            pages=_split_pages(cached_text),
        )
    else:
        try:
            extracted = text_extractor(path)
        except Exception as exc:
            metadata["text_extraction"] = {
                "status": "failed",
                "method": None,
                "error": _error_text(exc),
            }
            metadata["analysis_status"] = "not_run"
            metadata["analysis_error"] = {
                "code": type(exc).__name__,
                "message": _error_text(exc),
            }
            return metadata, "extraction_failed"

    metadata["text_extraction"] = {
        "status": extracted.status,
        "method": extracted.method,
        "page_count": len(extracted.pages),
        "error": extracted.error,
    }
    if not extracted.text.strip():
        metadata["analysis_status"] = "not_run"
        if extracted.error:
            metadata["analysis_error"] = {
                "code": extracted.status,
                "message": extracted.error,
            }
        return metadata, extracted.status if extracted.status in {
            "ocr_unavailable",
            "ocr_failed",
        } else "extraction_failed"

    metadata["extracted_text"] = extracted.text
    candidates = [
        {
            "external_id": act.external_id,
            "title": act.title,
            "number": act.number or "",
            "act_type": act.act_type or "",
            "adopted_on": act.adopted_on.isoformat() if act.adopted_on else "",
            "issuing_authority": act.issuing_authority or "",
        }
        for act in watched_acts
    ]
    mentions = find_act_mentions(
        extracted.text,
        candidates,
        publication_id=publication_id,
        publication_title=metadata.get("official_title"),
    )
    metadata["detected_act_mentions"] = mentions
    prefilter_ids = metadata.get("prefilter_candidate_act_external_ids")
    if prefilter_ids is None:
        # Older failed rows stored OCR-derived matches here. Do not promote
        # those stale number-only matches when retrying the same publication.
        if "detected_act_mentions" in source_metadata:
            prefilter_ids = []
        else:
            prefilter_ids = metadata.get("candidate_act_external_ids", [])
        metadata["prefilter_candidate_act_external_ids"] = list(prefilter_ids)
    candidate_ids = set(prefilter_ids)
    candidate_ids.update(
        mention["act_external_id"]
        for mention in mentions
        if mention["relation_role"] in {"amendment_target", "uncertain_reference"}
    )
    metadata["candidate_act_external_ids"] = sorted(candidate_ids)
    candidate_acts = [act for act in candidates if act["external_id"] in candidate_ids]
    previous_edition = metadata.pop("synthetic_previous_act_edition", None)
    current_edition = metadata.pop("synthetic_current_act_edition", None)
    act_version_comparison = None
    if isinstance(previous_edition, dict) and isinstance(current_edition, dict):
        previous_text = previous_edition.get("text")
        current_text = current_edition.get("text")
        act_external_id = previous_edition.get("act_external_id")
        if (
            isinstance(previous_text, str)
            and previous_text.strip()
            and isinstance(current_text, str)
            and current_text.strip()
            and isinstance(act_external_id, str)
            and current_edition.get("act_external_id") == act_external_id
            and act_external_id in candidate_ids
        ):
            act_version_comparison = {
                "act_external_id": act_external_id,
                "previous_version_id": previous_edition.get("version_id"),
                "previous_valid_from": previous_edition.get("valid_from"),
                "previous_text": previous_text,
                "previous_sha256": hashlib.sha256(previous_text.encode("utf-8")).hexdigest(),
                "current_version_id": current_edition.get("version_id"),
                "current_valid_from": current_edition.get("valid_from"),
                "current_text": current_text,
                "current_sha256": hashlib.sha256(current_text.encode("utf-8")).hexdigest(),
                "synthetic": previous_edition.get("synthetic") is True
                and current_edition.get("synthetic") is True,
            }
    try:
        analysis_kwargs = {
            "publication_title": metadata.get("official_title", ""),
            "publication_url": publication_url,
            "publication_id": publication_id,
            "candidate_acts": candidate_acts,
            "text": extracted.text,
            "mentions": mentions,
            "known_limitations": _processing_limitations(metadata, extracted),
        }
        if act_version_comparison is not None:
            analysis_kwargs["act_version_comparison"] = act_version_comparison
        analysis = change_analyzer(
            **analysis_kwargs,
        )
    except Exception as exc:
        metadata["analysis_status"] = "failed"
        metadata["analysis_error"] = safe_processing_error(exc)
        return metadata, "analysis_failed"
    metadata["change_analysis"] = analysis
    metadata["analysis_status"] = "completed"
    metadata.pop("analysis_error", None)
    return metadata, "needs_review"


def safe_processing_error(exc: Exception) -> dict[str, str]:
    """Return a useful diagnostic without exposing provider response bodies or secrets."""
    message = str(exc)
    http_match = re.fullmatch(r"LLM request failed with HTTP (\d{3})", message)
    if http_match:
        status = int(http_match.group(1))
        if status == 402:
            safe_message = (
                "LLM-провайдер отклонил запрос (HTTP 402). Проверьте оплату, лимит "
                "и доступ API-ключа."
            )
        elif status in {401, 403}:
            safe_message = "LLM-провайдер отклонил авторизацию (HTTP 401/403). Проверьте API-ключ."
        elif status == 429:
            safe_message = "LLM-провайдер ограничил частоту запросов (HTTP 429)."
        else:
            safe_message = f"LLM-провайдер вернул HTTP {status}."
        return {"code": f"LLM_HTTP_{status}", "message": safe_message}

    safe_messages = {
        "Set LLM_API_KEY in .env": (
            "LLM_API_KEY_MISSING",
            "Не задан LLM_API_KEY в конфигурации backend.",
        ),
        "Set LLM_MODEL in .env": (
            "LLM_MODEL_MISSING",
            "Не задана LLM_MODEL в конфигурации backend.",
        ),
        "LLM provider returned invalid JSON": (
            "LLM_INVALID_RESPONSE",
            "LLM-провайдер вернул ответ в неподдерживаемом формате.",
        ),
        "LLM provider must return a JSON object": (
            "LLM_INVALID_RESPONSE",
            "LLM-провайдер вернул ответ в неподдерживаемом формате.",
        ),
    }
    if message in safe_messages:
        code, safe_message = safe_messages[message]
        return {"code": code, "message": safe_message}
    if message.startswith("LLM request failed:"):
        return {
            "code": "LLM_CONNECTION_ERROR",
            "message": "Не удалось подключиться к LLM-провайдеру.",
        }
    if message.startswith(("LLM ", "Local LLM ")):
        # These are deterministic validation errors generated by ClinicOS; do not
        # include arbitrary provider response content in a public diagnostic.
        return {"code": "LLM_RESPONSE_INVALID", "message": message[:240]}
    return {
        "code": type(exc).__name__,
        "message": "Обработка не завершилась. Подробности доступны в журнале backend.",
    }


def _validate_analysis(
    analysis: Any,
    candidate_acts: list[dict[str, str]],
    source_text: str,
    publication_url: str,
    *,
    known_limitations: list[str] | None = None,
    act_version_comparison: dict[str, Any] | None = None,
) -> dict[str, Any]:
    try:
        response = PublicationAnalysisResponse.model_validate(analysis)
    except ValidationError as exc:
        errors = [
            {key: item[key] for key in ("loc", "type", "msg") if key in item}
            for item in exc.errors(include_input=False)
        ]
        raise RuntimeError(
            "LLM analysis schema validation failed: "
            + json.dumps(errors, ensure_ascii=False)
        ) from None
    analysis = response.model_dump(mode="json")
    classification = analysis["classification"]
    act_id = analysis.get("affected_act_external_id", "")
    if not isinstance(act_id, str):
        raise RuntimeError("LLM analysis affected_act_external_id must be a string")
    acts_by_id = {act["external_id"]: act for act in candidate_acts}
    if act_id and act_id not in acts_by_id:
        raise RuntimeError("LLM analysis selected an act outside the supplied candidate list")
    nature = analysis.get("change_nature", "unclear")
    if nature not in {"amendment", "repeal", "replacement", "other", "unclear"}:
        raise RuntimeError("LLM analysis returned an unsupported change_nature")
    if classification == "change_detected" and (nature == "unclear" or not act_id):
        raise RuntimeError("LLM analysis classified a change without identifying an affected act")
    if len(acts_by_id) == 1 and act_id and act_id != next(iter(acts_by_id)):
        raise RuntimeError("LLM analysis did not identify the sole supplied candidate act")
    summary = analysis.get("summary")
    basis = analysis.get("change_basis", "")
    if not isinstance(summary, str) or not summary.strip():
        raise RuntimeError("LLM analysis returned an empty change summary")
    if not isinstance(basis, str):
        raise RuntimeError("LLM analysis change_basis must be a string")
    if classification == "change_detected" and not basis.strip():
        raise RuntimeError("LLM analysis classified a change without stating its legal basis")
    quotes = analysis.get("source_quotes", [])
    if not isinstance(quotes, list):
        raise RuntimeError("LLM analysis source_quotes must be a list")
    for evidence in quotes:
        if (
            not isinstance(evidence, dict)
            or not isinstance(evidence.get("quote"), str)
            or not evidence["quote"].strip()
        ):
            raise RuntimeError("LLM analysis returned malformed source evidence")
        page = evidence.get("page")
        pages = _split_pages(source_text)
        if not isinstance(page, int) or isinstance(page, bool) or page < 1 or page > len(pages):
            raise RuntimeError("LLM analysis returned an invalid source page number")
        if _normalize_text(evidence["quote"]) not in _normalize_text(pages[page - 1]):
            raise RuntimeError("LLM analysis returned a quote that is absent from the source text")
        evidence["publication_url"] = publication_url
    if classification == "change_detected" and not quotes:
        raise RuntimeError("LLM analysis classified a change without citing source evidence")
    source_facts = _validated_source_facts(
        analysis.get("source_facts", []), source_text, publication_url
    )
    source_facts.extend(_extract_effective_date_facts(source_text, publication_url))
    source_facts.extend(_extract_approval_facts(source_text, publication_url))
    for evidence in quotes:
        if "признать утратившими силу" in _normalize_text(evidence["quote"]):
            source_facts.append(
                {
                    "kind": "repealed_provision",
                    "fact": "В процитированном положении прямо указано признание утратившим силу.",
                    "quote": evidence["quote"],
                    "page": evidence["page"],
                    "publication_url": publication_url,
                }
            )
    source_facts = _unique_source_facts(source_facts)
    basis_quotes = [
        {key: evidence[key] for key in ("quote", "page", "publication_url")}
        for evidence in quotes
        if "признать утратившими силу" in _normalize_text(evidence["quote"])
    ]
    historical_comparison = {
        "complete": False,
        "reason": "Полная историческая редакция изменяемого акта не была передана.",
    }
    if act_version_comparison:
        comparison_act_id = act_version_comparison.get("act_external_id")
        previous_text = act_version_comparison.get("previous_text")
        current_edition_text = act_version_comparison.get("current_text")
        current_hash = act_version_comparison.get("current_sha256")
        previous_hash = act_version_comparison.get("previous_sha256")
        if (
            act_id == comparison_act_id
            and isinstance(previous_text, str)
            and previous_text.strip()
            and isinstance(current_edition_text, str)
            and current_edition_text.strip()
            and current_hash == hashlib.sha256(current_edition_text.encode("utf-8")).hexdigest()
            and previous_hash == hashlib.sha256(previous_text.encode("utf-8")).hexdigest()
        ):
            diff = "\n".join(
                difflib.unified_diff(
                    previous_text.splitlines(),
                    current_edition_text.splitlines(),
                    fromfile="previous-edition",
                    tofile="current-edition",
                    lineterm="",
                )
            )
            historical_comparison = {
                "complete": True,
                "method": "unified_diff",
                "previous_version_id": act_version_comparison.get("previous_version_id"),
                "previous_valid_from": act_version_comparison.get("previous_valid_from"),
                "current_version_id": act_version_comparison.get("current_version_id"),
                "current_valid_from": act_version_comparison.get("current_valid_from"),
                "previous_sha256": previous_hash,
                "current_sha256": current_hash,
                "diff": diff,
                "synthetic": act_version_comparison.get("synthetic") is True,
            }
        else:
            historical_comparison["reason"] = (
                "Пара редакций не прошла проверку хэша или относится к другому акту."
            )
    return {
        "classification": classification,
        "affected_act_external_id": act_id,
        "affected_act_title": acts_by_id.get(act_id, {}).get("title", ""),
        "affected_act_url": (
            f"http://publication.pravo.gov.ru/document/{act_id}"
            if act_id.isdigit() and len(act_id) >= 8
            else None
        ),
        "publication_url": publication_url,
        "change_nature": nature,
        "summary": summary.strip(),
        "change_basis": basis.strip(),
        "change_basis_evidence": basis_quotes or quotes,
        "source_quotes": quotes,
        "source_facts": source_facts,
        "historical_comparison": historical_comparison,
        "known_limitations": known_limitations or [],
        "status": "needs_review",
    }


def _analysis_context(text: str, mentions: list[dict[str, Any]]) -> str:
    full_context = _full_analysis_context(text)
    if len(full_context) <= _MAX_ANALYSIS_CHARS:
        return full_context
    windows = [mention["quote"] for mention in mentions]
    if windows:
        context = "\n\n".join(
            f"[СТРАНИЦА {mention['page']}] {mention['quote']}" for mention in mentions
        )
        if len(context) <= _MAX_ANALYSIS_CHARS:
            return context
    marker = "\n[... КОНТЕКСТ СОКРАЩЁН; ПРОПУЩЕННЫЙ ТЕКСТ НЕ ПЕРЕДАН ...]\n"
    available = _MAX_ANALYSIS_CHARS - len(marker)
    first = available // 2
    last = available - first
    return full_context[:first] + marker + full_context[-last:]


def _full_analysis_context(text: str) -> str:
    return "\n\n".join(
        f"[СТРАНИЦА {page_number}]\n{page}"
        for page_number, page in enumerate(_split_pages(text), start=1)
    )


def _analysis_limitations(
    known: list[str], context_limited: bool, *, has_full_act_text: bool = False
) -> list[str]:
    limitations = list(known)
    if not has_full_act_text:
        limitations.append(
            "Полный текст изменяемого нормативного акта не передан; доступны только реквизиты."
        )
    if context_limited:
        limitations.append(
            "Текст публикации превышал лимит: передан только сокращённый контекст, охват неполный."
        )
    return list(dict.fromkeys(limitations))


def _processing_limitations(metadata: dict[str, Any], extracted: PdfText) -> list[str]:
    limitations = []
    if metadata.get("prefilter_scope") not in {None, "complete"}:
        limitations.append("Предварительный отбор публикаций имеет неполный охват.")
    if extracted.method == "tesseract":
        limitations.append("Текст получен OCR и может содержать ошибки распознавания.")
    if extracted.error:
        limitations.append(f"Извлечение текста сообщило ограничение: {extracted.error}")
    return limitations


def _split_pages(text: str) -> tuple[str, ...]:
    pages = text.split("\f")
    if pages and not pages[-1].strip() and text.endswith("\f"):
        pages.pop()
    return tuple(pages) or (text,)


def _has_readable_text(text: str) -> bool:
    return sum(character.isalpha() for character in text) >= 20


def _page_number(path: Path) -> int:
    match = re.search(r"-(\d+)\.png$", path.name)
    return int(match.group(1)) if match else 0


def _unique_mentions(mentions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    unique: dict[tuple[str, int, str], dict[str, Any]] = {}
    for mention in mentions:
        key = (mention["act_external_id"], mention["page"], mention["quote"])
        unique.setdefault(key, mention)
    return list(unique.values())


def _normalize_text(text: str) -> str:
    return _WHITESPACE.sub(" ", text).strip().lower().replace("ё", "е")


def _validated_source_facts(
    facts: Any,
    source_text: str,
    publication_url: str,
) -> list[dict[str, Any]]:
    if not isinstance(facts, list):
        raise RuntimeError("LLM analysis source_facts must be a list")
    pages = _split_pages(source_text)
    validated = []
    allowed_kinds = {"approved_regulation", "effective_date", "repealed_provision", "other"}
    for fact in facts:
        if not isinstance(fact, dict) or fact.get("kind") not in allowed_kinds:
            raise RuntimeError("LLM analysis returned a malformed source fact")
        statement, quote, page = fact.get("fact"), fact.get("quote"), fact.get("page")
        if not isinstance(statement, str) or not statement.strip() or not isinstance(quote, str):
            raise RuntimeError("LLM analysis returned an incomplete source fact")
        if not isinstance(page, int) or isinstance(page, bool) or page < 1 or page > len(pages):
            raise RuntimeError("LLM analysis source fact has an invalid page number")
        if _normalize_text(quote) not in _normalize_text(pages[page - 1]):
            raise RuntimeError("LLM analysis source fact cites text absent from its source page")
        validated.append(
            {
                "kind": fact["kind"],
                "fact": statement.strip(),
                "quote": quote,
                "page": page,
                "publication_url": publication_url,
            }
        )
    return validated


def _extract_effective_date_facts(text: str, publication_url: str) -> list[dict[str, Any]]:
    facts = []
    patterns = (
        ("entry_into_force", re.compile(r"\bвступает\s+в\s+силу\b", re.IGNORECASE)),
        ("entry_into_force", re.compile(r"\bвводится\s+в\s+действие\b", re.IGNORECASE)),
        ("valid_until", re.compile(r"\bдействуют\s+до\b", re.IGNORECASE)),
    )
    for page_number, page in enumerate(_split_pages(text), start=1):
        for kind, trigger in patterns:
            for match in trigger.finditer(page):
                search_end = min(len(page), match.end() + 180)
                date_match = _RUSSIAN_DATE.search(page, match.end(), search_end)
                if date_match is None:
                    continue
                day = int(date_match.group("day"))
                month = _RUSSIAN_MONTHS[date_match.group("month").lower()]
                year = int(date_match.group("year"))
                try:
                    iso_date = date(year, month, day).isoformat()
                except ValueError:
                    continue
                paragraph_start = page.rfind("\n\n", 0, match.start())
                start = paragraph_start + 2 if paragraph_start >= 0 else max(0, match.start() - 120)
                paragraph_end = page.find("\n\n", date_match.end())
                end = paragraph_end if paragraph_end >= 0 else date_match.end()
                quote = page[start:end].strip()
                facts.append(
                    {
                        "kind": "effective_date",
                        "event": kind,
                        "date": iso_date,
                        "fact": (
                            f"Дата вступления в силу: {iso_date}."
                            if kind == "entry_into_force"
                            else f"Срок действия по тексту публикации: до {iso_date}."
                        ),
                        "quote": quote,
                        "page": page_number,
                        "publication_url": publication_url,
                    }
                )
    return facts


def _extract_approval_facts(text: str, publication_url: str) -> list[dict[str, Any]]:
    facts = []
    approval_clause = re.compile(
        r"\b\d+\.\s*Утвердить\s+прилагаемые\s*:\s*.{1,700}?;",
        re.IGNORECASE | re.DOTALL,
    )
    for page_number, page in enumerate(_split_pages(text), start=1):
        for match in approval_clause.finditer(page):
            quote = match.group(0).strip()
            facts.append(
                {
                    "kind": "approved_regulation",
                    "fact": (
                        "В постановляющем пункте указано утверждение прилагаемого регулирования."
                    ),
                    "quote": quote,
                    "page": page_number,
                    "publication_url": publication_url,
                }
            )
    return facts


def _unique_source_facts(facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    unique = {}
    for fact in facts:
        key = (fact["kind"], fact.get("date"), fact["page"], _normalize_text(fact["quote"]))
        unique.setdefault(key, fact)
    return list(unique.values())


def _error_text(exc: Exception) -> str:
    return str(exc)[:1500] or type(exc).__name__
