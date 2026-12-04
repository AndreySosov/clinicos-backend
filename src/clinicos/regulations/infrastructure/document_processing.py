from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from clinicos.config import get_settings
from clinicos.regulations.domain import LegalAct

_ACT_NUMBER = re.compile(
    r"(?:№|\bN(?:[eеº°oO])?)\s*(\d{1,5})(?:-[А-ЯЁA-Z0-9]+)?",
    re.IGNORECASE,
)
_WHITESPACE = re.compile(r"\s+")
_MAX_ANALYSIS_CHARS = 48_000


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
    """Use Poppler's text layer first, then the installed Tesseract OCR engine."""
    settings = get_settings()
    pdftotext = settings.pdftotext or shutil.which("pdftotext")
    if not pdftotext:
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
    if not pdftoppm:
        return PdfText(
            "ocr_unavailable",
            None,
            error="Scanned PDF has no text layer and pdftoppm was not found",
        )

    try:
        with tempfile.TemporaryDirectory(prefix="clinicos-ocr-") as temporary:
            prefix = Path(temporary) / "page"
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
    except (OSError, subprocess.TimeoutExpired) as exc:
        return PdfText("ocr_failed", "tesseract", error=_error_text(exc))


def find_act_mentions(text: str, acts: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Find number citations as candidates; this never confirms a legal relation."""
    pages = _split_pages(text)
    mentions: list[dict[str, Any]] = []
    for act in acts:
        numbers = {match.group(1) for match in _ACT_NUMBER.finditer(act["title"])}
        if act["external_id"].isdigit() and len(act["external_id"]) <= 5:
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
                    mentions.append(
                        {
                            "act_external_id": act["external_id"],
                            "act_title": act["title"],
                            "number": number,
                            "page": page_number,
                            "quote": quote,
                            "match_basis": "act_number_only",
                            "relation_state": "needs_review",
                        }
                    )
    return _unique_mentions(mentions)


def analyze_with_llm(
    *,
    publication_title: str,
    publication_url: str,
    publication_id: str,
    candidate_acts: list[dict[str, str]],
    text: str,
    mentions: list[dict[str, Any]],
    known_limitations: list[str] | None = None,
) -> dict[str, Any]:
    """Ask the configured model for a review proposal; it never confirms a relation."""
    context = _analysis_context(text, mentions)
    limitations = _analysis_limitations(
        known_limitations or [], len(_full_analysis_context(text)) > _MAX_ANALYSIS_CHARS
    )
    schema = {
        "affected_act_external_id": "string from supplied candidates",
        "affected_act_title": "string",
        "change_nature": "amendment|repeal|replacement|other|unclear",
        "summary": "short Russian description, or unclear",
        "change_basis": "specific provision and its effect, or unclear",
        "source_quotes": [{"quote": "verbatim source text", "page": 1}],
        "status": "needs_review",
    }
    prompt = {
        "publication": {
            "id": publication_id,
            "title": publication_title,
            "url": publication_url,
        },
        "candidate_acts": candidate_acts,
        "candidate_act_context": {
            "available": "only supplied identifiers and titles",
            "full_consolidated_text_supplied": False,
        },
        "detected_number_mentions": mentions,
        "document_text": context,
        "known_limitations": limitations,
        "required_json_shape": schema,
        "rules": [
            "Отвечай по-русски и только JSON без markdown.",
            "Совпадение номера или названия не подтверждает юридическую связь.",
            "Выбирай затронутый акт только из candidate_acts; иначе используй пустую строку.",
            "Характер и описание опирай только на текст публикации.",
            "change_basis должен называть норму только при наличии точного подтверждения в цитате.",
            "При классифицированном изменении верни непустой change_basis и хотя бы одну цитату.",
            "Каждая source_quotes.quote должна быть точной подстрокой document_text.",
            "В source_quotes.quote указывай только цитату, без маркера СТРАНИЦА.",
            "Не выдумывай цитаты/страницы; если доказательств мало, укажи unclear и пустые цитаты.",
            "Всегда устанавливай status=needs_review.",
            "Не делай вывод о содержании полной редакции candidate_act: её текст не предоставлен.",
        ],
    }
    analysis = openai_compatible_json(
        "Ты помощник для предварительного анализа нормативных актов.", prompt
    )
    return _validate_analysis(
        analysis,
        candidate_acts,
        text,
        publication_url,
        known_limitations=limitations,
    )


def openai_compatible_json(system_prompt: str, user_payload: dict[str, Any]) -> dict[str, Any]:
    """Call a configured OpenAI-compatible provider and parse its JSON-object response."""
    settings = get_settings()
    api_key = settings.llm_api_key
    model = settings.llm_model
    base_url = settings.llm_base_url
    if not api_key:
        raise RuntimeError("Set ROUTERAI_API_KEY (or LLM_API_KEY) in .env")
    if not model:
        raise RuntimeError("Set ROUTERAI_MODEL (or LLM_MODEL) in .env")
    request_body = json.dumps(
        {
            "model": model,
            "stream": False,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
            ],
            "temperature": 0,
        },
        ensure_ascii=False,
    ).encode("utf-8")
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
        raise RuntimeError(f"LLM request failed with HTTP {exc.code}") from exc
    except (OSError, TimeoutError, urllib.error.URLError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"LLM request failed: {_error_text(exc)}") from exc

    try:
        content = result["choices"][0]["message"]["content"]
        parsed = json.loads(content)
    except (IndexError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError("LLM provider returned invalid JSON") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("LLM provider must return a JSON object")
    return parsed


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
    candidates = [{"external_id": act.external_id, "title": act.title} for act in watched_acts]
    mentions = find_act_mentions(extracted.text, candidates)
    metadata["detected_act_mentions"] = mentions
    candidate_ids = set(metadata.get("candidate_act_external_ids", []))
    candidate_ids.update(mention["act_external_id"] for mention in mentions)
    metadata["candidate_act_external_ids"] = sorted(candidate_ids)
    candidate_acts = [act for act in candidates if act["external_id"] in candidate_ids]
    try:
        analysis = change_analyzer(
            publication_title=metadata.get("official_title", ""),
            publication_url=publication_url,
            publication_id=publication_id,
            candidate_acts=candidate_acts,
            text=extracted.text,
            mentions=mentions,
            known_limitations=_processing_limitations(metadata, extracted),
        )
    except Exception as exc:
        metadata["analysis_status"] = "failed"
        metadata["analysis_error"] = {
            "code": type(exc).__name__,
            "message": _error_text(exc),
        }
        return metadata, "analysis_failed"
    metadata["change_analysis"] = analysis
    metadata["analysis_status"] = "completed"
    metadata.pop("analysis_error", None)
    return metadata, "needs_review"


def _validate_analysis(
    analysis: Any,
    candidate_acts: list[dict[str, str]],
    source_text: str,
    publication_url: str,
    *,
    known_limitations: list[str] | None = None,
) -> dict[str, Any]:
    if not isinstance(analysis, dict):
        raise RuntimeError("Local LLM response must be a JSON object")
    act_id = analysis.get("affected_act_external_id", "")
    if not isinstance(act_id, str):
        raise RuntimeError("Local LLM affected_act_external_id must be a string")
    acts_by_id = {act["external_id"]: act for act in candidate_acts}
    if act_id and act_id not in acts_by_id:
        raise RuntimeError("Local LLM selected an act outside the supplied candidate list")
    nature = analysis.get("change_nature", "unclear")
    if nature not in {"amendment", "repeal", "replacement", "other", "unclear"}:
        raise RuntimeError("Local LLM returned an unsupported change_nature")
    if nature != "unclear" and not act_id:
        raise RuntimeError("Local LLM classified a change without identifying an affected act")
    if len(acts_by_id) == 1 and act_id and act_id != next(iter(acts_by_id)):
        raise RuntimeError("Local LLM did not identify the sole supplied candidate act")
    summary = analysis.get("summary")
    basis = analysis.get("change_basis", "")
    if not isinstance(summary, str) or not summary.strip():
        raise RuntimeError("Local LLM returned an empty change summary")
    if not isinstance(basis, str):
        raise RuntimeError("Local LLM change_basis must be a string")
    if nature != "unclear" and not basis.strip():
        raise RuntimeError("Local LLM classified a change without stating its legal basis")
    quotes = analysis.get("source_quotes", [])
    if not isinstance(quotes, list):
        raise RuntimeError("Local LLM source_quotes must be a list")
    for evidence in quotes:
        if (
            not isinstance(evidence, dict)
            or not isinstance(evidence.get("quote"), str)
            or not evidence["quote"].strip()
        ):
            raise RuntimeError("Local LLM returned malformed source evidence")
        page = evidence.get("page")
        pages = _split_pages(source_text)
        if not isinstance(page, int) or isinstance(page, bool) or page < 1 or page > len(pages):
            raise RuntimeError("Local LLM returned an invalid source page number")
        if _normalize_text(evidence["quote"]) not in _normalize_text(pages[page - 1]):
            raise RuntimeError("Local LLM returned a quote that is absent from the source text")
        evidence["publication_url"] = publication_url
    if nature != "unclear" and not quotes:
        raise RuntimeError("Local LLM classified a change without citing source evidence")
    return {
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
        "source_quotes": quotes,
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


def _analysis_limitations(known: list[str], context_limited: bool) -> list[str]:
    limitations = list(known)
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


def _error_text(exc: Exception) -> str:
    return str(exc)[:1500] or type(exc).__name__
