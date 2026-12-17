from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from regulations.infrastructure.document_processing import (
    find_act_mentions,
    openai_compatible_json,
    safe_processing_error,
)
from regulations.infrastructure.docx_files import (
    DocxError,
    build_demo_docx,
    build_standalone_docx,
    extract_docx_text,
    replace_docx_fragment,
    validate_docx,
)
from regulations.infrastructure.models import (
    ClinicDocumentRegulatoryLinkRow,
    ClinicDocumentRow,
    ClinicDocumentVersionRow,
    DocumentChangeProposalRow,
    LegalActRow,
    LegalActVersionRow,
    OrganizationRow,
    PublicationRow,
    WatchlistRow,
)
from regulations.infrastructure.storage import FileArtifactStore

DEMO_ACT_ID = "0001202305120025"
DEMO_ACT_TITLE = (
    "Постановление Правительства Российской Федерации от 11.05.2023 № 736 "
    "Об утверждении Правил предоставления медицинскими организациями "
    "платных медицинских услуг и признании утратившими силу некоторых актов"
)
DEMO_DOCUMENT_KEY = "demo-paid-services-policy"
DEMO_DOCUMENT_TITLE = "Порядок клиники: платные медицинские услуги (демо)"
DEMO_DOCUMENT_TEXT = (
    "Внутренний проект клиники. Синтетический пример, без данных пациентов.\n\n"
    "Перед заключением договора администратор предоставляет потребителю полную "
    "информацию о платной медицинской услуге, её стоимости и условиях оказания.\n\n"
    "До начала обслуживания администратор знакомит потребителя с правилами "
    "оказания платных медицинских услуг и фиксирует факт ознакомления."
)
DEFAULT_ORGANIZATION_ID = UUID("00000000-0000-0000-0000-000000000001")
_ARTICLE_REFERENCE = re.compile(
    r"(?:(?:п\.?\s*\d+(?:\.\d+)*\s*,?\s*)?"
    r"(?:ч\.?\s*\d+(?:\.\d+)*\s*,?\s*)?)"
    r"ст(?:атья|атьи|атье|атью|\.)\s*\d+(?:\.\d+)*",
    re.IGNORECASE,
)
_FEDERAL_LAW_REFERENCE = re.compile(
    r"(?:(?P<before>\d{1,5})\s*[-–—‑]\s*фз\b|"
    r"фз\s*[-–—‑]?\s*(?P<after>\d{1,5})\b)",
    re.IGNORECASE,
)
_NUMBER_REFERENCE = re.compile(r"(?:№|\bN(?:o|°)?\.?)\s*(\d{1,5})", re.IGNORECASE)
_NUMBER_TOKEN = re.compile(r"\d{1,5}")
_DOCUMENT_TOPIC_TERMS = {
    "personal_data": (
        "персональн",
        "обработк персональн",
        "оператор персональн",
        "cookie",
        "куки-файл",
        "ip-адрес",
    ),
    "medical_general": (
        "медицинск",
        "медицин",
        "клиник",
        "здравоохран",
        "врачебн тайн",
        "оказан медицинск услуг",
    ),
    "cosmetology": ("косметолог", "косметическ процедур"),
    "sanitary": ("санитарн", "эпидемиолог"),
    "medical_equipment_and_drugs": ("медицинск издел", "медицинск оборудован", "лекарствен"),
    "medical_documents": ("медицинск документац", "медицинск карт"),
    "employment": ("работник", "трудов договор", "охрана труд"),
    "advertising_and_consumer_protection": (
        "реклам",
        "рассылк",
        "потребител",
        "sms",
        "информационн сообщен",
    ),
    "fire_safety": ("пожарн безопасност", "противопожар"),
    "business_general": ("лицензи", "лицензирован"),
}
_DOCUMENT_TOPIC_LABELS = {
    "personal_data": "персональные данные",
    "medical_general": "медицинская деятельность",
    "cosmetology": "косметология",
    "sanitary": "санитарные и эпидемиологические требования",
    "medical_equipment_and_drugs": "лекарственные препараты и медицинские изделия",
    "medical_documents": "медицинская документация",
    "employment": "трудовые отношения",
    "advertising_and_consumer_protection": "реклама и защита прав потребителей",
    "fire_safety": "пожарная безопасность",
    "business_general": "лицензирование деятельности",
}


def _historical_comparison_prompt(analysis: dict) -> dict:
    """Keep audit metadata while excluding the full text diff from repeated LLM prompts."""
    comparison = analysis.get("historical_comparison")
    if not isinstance(comparison, dict):
        return {"complete": False, "reason": "Historical comparison is unavailable."}
    prompt_fields = (
        "complete",
        "method",
        "previous_version_id",
        "previous_valid_from",
        "current_version_id",
        "current_valid_from",
        "previous_sha256",
        "current_sha256",
        "synthetic",
        "reason",
    )
    return {key: comparison[key] for key in prompt_fields if key in comparison}


def _analysis_for_document_prompt(analysis: dict) -> dict:
    prompt_analysis = dict(analysis)
    prompt_analysis["historical_comparison"] = _historical_comparison_prompt(analysis)
    return prompt_analysis
_COMMON_DOCUMENT_WORDS = {
    "и",
    "в",
    "во",
    "на",
    "о",
    "об",
    "по",
    "с",
    "для",
    "при",
    "от",
    "до",
    "или",
    "а",
    "к",
    "у",
    "из",
    "за",
    "это",
    "его",
    "ее",
    "их",
    "как",
    "что",
    "обработка",
    "обработки",
    "данных",
    "согласие",
    "политика",
    "клиника",
    "ооо",
}
_CORE_ACT_RULES = {
    # These are high-priority candidate rules, not legal conclusions.
    "2006-07-27-152": {
        "topics": {"personal_data"},
        "terms": ("персональн", "cookie", "куки", "веб-аналитик", "ip-адрес"),
        "reason": "Основной акт для обработки персональных данных или технических данных сайта.",
    },
    "2011-11-21-323": {
        "topics": {"medical_general"},
        "terms": ("врачебн", "медицин", "здоров", "лицензирован медицинск"),
        "reason": "Основной медицинский акт по описанным медицинским процессам.",
    },
    "2006-03-13-38": {
        "topics": {"advertising_and_consumer_protection"},
        "terms": ("реклам", "рассылк", "продвижен услуг"),
        "reason": "Основной акт для процессов рекламных коммуникаций.",
    },
    "2011-05-04-99": {
        "topics": {"business_general"},
        "terms": ("лицензи", "лицензирован"),
        "reason": "Основной акт для описанных лицензионных процессов.",
    },
    "2021-06-01-852": {
        "topics": {"business_general", "medical_general"},
        "terms": ("лицензи", "лицензирован медицинск"),
        "reason": "Профильный акт для проверки медицинского лицензирования.",
    },
}
_PROTECTED_LINK_STATUSES = {
    "accepted",
    "confirmed_applicable",
    "manual_confirmed",
    "manual_rejected",
    "rejected",
}
_REVIEW_LINK_STATUSES = {
    "explicit_reference",
    "inferred_applicable",
    "potentially_applicable",
    "needs_review",
    "accepted",
    "confirmed_applicable",
    "manual_confirmed",
}
_CONFIRMED_CHANGE_BASES = {"confirmed_contradiction", "explicit_repealed_reference"}


class ProposalConflictError(RuntimeError):
    """The document changed after a proposal was prepared or already decided."""


def seed_demo_data(
    session: Session, artifact_store: FileArtifactStore
) -> tuple[LegalActRow, ClinicDocumentRow]:
    if session.get(OrganizationRow, DEFAULT_ORGANIZATION_ID) is None:
        session.add(
            OrganizationRow(
                id=DEFAULT_ORGANIZATION_ID,
                name="ClinicOS Demo",
                created_at=datetime.now(UTC),
            )
        )
        session.flush()
    act = session.scalar(select(LegalActRow).where(LegalActRow.external_id == DEMO_ACT_ID))
    if act is None:
        act = LegalActRow(id=uuid4(), external_id=DEMO_ACT_ID, title=DEMO_ACT_TITLE)
        session.add(act)
        session.flush()
    watch = session.scalar(select(WatchlistRow).where(WatchlistRow.act_id == act.id))
    if watch is None:
        session.add(WatchlistRow(id=uuid4(), act_id=act.id, enabled=True))
    elif not watch.enabled:
        watch.enabled = True

    document = session.scalar(
        select(ClinicDocumentRow).where(ClinicDocumentRow.external_key == DEMO_DOCUMENT_KEY)
    )
    if document is None:
        document = ClinicDocumentRow(
            id=uuid4(),
            organization_id=DEFAULT_ORGANIZATION_ID,
            external_key=DEMO_DOCUMENT_KEY,
            title=DEMO_DOCUMENT_TITLE,
            topic_tags=["платные медицинские услуги", "договор", "потребитель"],
            regulatory_act_external_ids=[DEMO_ACT_ID],
            created_at=datetime.now(UTC),
        )
        session.add(document)
        session.flush()
        original_docx = build_demo_docx(document.title, DEMO_DOCUMENT_TEXT)
        text = extract_docx_text(original_docx)
        docx_hash = hashlib.sha256(original_docx).hexdigest()
        docx_path = artifact_store.put(original_docx, docx_hash)
        session.add(
            _new_version(
                document.id,
                1,
                text,
                "Исходный синтетический документ для демонстрации.",
                docx_path=str(docx_path),
                docx_sha256=docx_hash,
            )
        )
    else:
        current = _current_version(session, document.id)
        if current is not None and not current.docx_path:
            original_docx = build_demo_docx(document.title, current.content)
            current.content = extract_docx_text(original_docx)
            current.content_sha256 = hashlib.sha256(current.content.encode("utf-8")).hexdigest()
            docx_hash = hashlib.sha256(original_docx).hexdigest()
            docx_path = artifact_store.put(original_docx, docx_hash)
            current.docx_path = str(docx_path)
            current.docx_sha256 = docx_hash
    session.flush()
    return act, document


def _normalized(text: str) -> str:
    return " ".join(text.casefold().replace("ё", "е").split())


def _act_number_tokens(act: LegalActRow) -> set[str]:
    return {
        match.group()
        for value in ((act.number,) if act.number else (act.title,))
        for match in _NUMBER_TOKEN.finditer(value)
    }


def _reference_family(context: str) -> str | None:
    value = _normalized(context)
    if "фз" in value or "федеральный закон" in value or "федерального закона" in value:
        return "federal_law"
    if "постановление правительства" in value or "пп рф" in value:
        return "government_decree"
    if "приказ" in value:
        return "department_order"
    if "кодекс" in value:
        return "code"
    if "санпин" in value or "санитарные правила" in value:
        return "sanitary_rules"
    return None


def _act_family(act: LegalActRow) -> str | None:
    value = _normalized(f"{act.act_type or ''} {act.title}")
    if "федеральный закон" in value or "фз" in value:
        return "federal_law"
    if "постановление правительства" in value:
        return "government_decree"
    if "приказ" in value:
        return "department_order"
    if "кодекс" in value:
        return "code"
    if "санпин" in value or "санитарные правила" in value:
        return "sanitary_rules"
    return None


def _act_reference_candidates(
    number: str, family: str | None, context: str, acts: list[LegalActRow]
) -> list[LegalActRow]:
    candidates = [act for act in acts if number in _act_number_tokens(act)]
    if family:
        typed = [act for act in candidates if _act_family(act) == family]
        if typed:
            candidates = typed
    normalized_context = _normalized(context)
    dated = [
        act
        for act in candidates
        if act.adopted_on and act.adopted_on.strftime("%d.%m.%Y") in normalized_context
    ]
    if dated:
        candidates = dated
    if len(candidates) > 1:
        context_words = {
            token
            for token in re.findall(r"[а-яa-z]{4,}", normalized_context)
            if token not in _COMMON_DOCUMENT_WORDS
        }
        ranked = [
            (len(context_words & set(re.findall(r"[а-яa-z]{4,}", _normalized(act.title)))), act)
            for act in candidates
        ]
        best = max((score for score, _ in ranked), default=0)
        if best:
            candidates = [act for score, act in ranked if score == best]
    return candidates


def _article_refs_near(text: str, start: int, end: int) -> list[str]:
    left = max(0, start - 150)
    right = min(len(text), end + 180)
    result = []
    for match in _ARTICLE_REFERENCE.finditer(text, left, right):
        if match.start() <= end + 120 and match.end() >= start - 120:
            result.append(" ".join(match.group().split()))
    return list(dict.fromkeys(result))


def _explicit_reference_rows(text: str, acts: list[LegalActRow]) -> list[dict]:
    occurrences: list[tuple[int, int, str, str, str | None]] = []
    fz_spans = []
    for match in _FEDERAL_LAW_REFERENCE.finditer(text):
        number = match.group("before") or match.group("after")
        occurrences.append((match.start(), match.end(), match.group(), number, "federal_law"))
        fz_spans.append(match.span())
    for match in _NUMBER_REFERENCE.finditer(text):
        if any(start < match.end() and match.start() < end for start, end in fz_spans):
            continue
        context = text[max(0, match.start() - 110) : min(len(text), match.end() + 80)]
        occurrences.append(
            (match.start(), match.end(), match.group(), match.group(1), _reference_family(context))
        )

    refs: list[dict] = []
    seen: set[tuple[int, int, str | None]] = set()
    for start, end, reference, number, family in occurrences:
        context = text[max(0, start - 130) : min(len(text), end + 180)]
        candidates = _act_reference_candidates(number, family, context, acts)
        act = candidates[0] if len(candidates) == 1 else None
        key = (start, end, str(act.id) if act else None)
        if key in seen:
            continue
        seen.add(key)
        excerpt = text[max(0, start - 220) : min(len(text), end + 260)]
        refs.append(
            {
                "act": act,
                "reference_text": reference,
                "article_refs": _article_refs_near(text, start, end),
                "document_excerpt": excerpt,
                "status": "explicit_reference" if act else "unresolved",
                "uncertainty": (
                    None if act else "Реквизиты не сопоставлены с единственной карточкой каталога."
                ),
            }
        )

    normalized_text = _normalized(text)
    for act in acts:
        aliases = re.findall(r"[«\"]([^»\"]{6,120})[»\"]", act.title)
        for alias in aliases:
            normalized_alias = _normalized(alias)
            if len(normalized_alias) < 8:
                continue
            match = None
            for opening, closing in (("«", "»"), ('"', '"')):
                match = re.search(
                    re.escape(opening) + re.escape(alias) + re.escape(closing),
                    text,
                    re.IGNORECASE,
                )
                if match:
                    break
            if not match or normalized_alias not in normalized_text:
                continue
            if any(row["act"] is not None and row["act"].id == act.id for row in refs):
                continue
            start, end = match.span()
            refs.append(
                {
                    "act": act,
                    "reference_text": match.group(),
                    "article_refs": _article_refs_near(text, start, end),
                    "document_excerpt": text[max(0, start - 220) : min(len(text), end + 260)],
                    "status": "explicit_reference",
                    "uncertainty": None,
                }
            )
            break
    return refs


def _document_topics(text: str) -> list[str]:
    normalized = _normalized(text)
    return [
        category
        for category, terms in _DOCUMENT_TOPIC_TERMS.items()
        if any(term in normalized for term in terms)
    ]


def _candidate_acts_for_document(
    text: str,
    topic_tags: list[str],
    acts: list[LegalActRow],
    explicit_act_ids: set[UUID],
    limit: int = 18,
    *,
    document_title: str = "",
) -> list[LegalActRow]:
    normalized_text = _normalized(" ".join((document_title, text)))
    words = {
        token
        for token in re.findall(r"[а-яa-z]{4,}", _normalized(text))
        if token not in _COMMON_DOCUMENT_WORDS
    }
    scored: list[tuple[int, str, LegalActRow]] = []
    mandatory_ids: set[UUID] = set()
    for act in acts:
        if act.legal_status in {"repealed", "expired", "not_in_force", "historical"}:
            continue
        categories = set(act.categories or [])
        shared_categories = categories.intersection(topic_tags)
        title_words = set(re.findall(r"[а-яa-z]{4,}", _normalized(act.title)))
        overlap = len(words.intersection(title_words))
        core_rule = _CORE_ACT_RULES.get(act.external_id)
        core_match = bool(
            core_rule
            and core_rule["topics"].intersection(topic_tags)
            and any(term in normalized_text for term in core_rule["terms"])
        )
        if act.id in explicit_act_ids:
            score = 100
        else:
            score = len(shared_categories) * 10 + min(overlap, 8)
            if core_match:
                score += 1000
                mandatory_ids.add(act.id)
        if score:
            scored.append((score, act.external_id, act))
    scored.sort(key=lambda item: (-item[0], item[1]))
    priority = [
        act for _, _, act in scored if act.id in mandatory_ids or act.id in explicit_act_ids
    ]
    secondary = [act for _, _, act in scored if act.id not in mandatory_ids | explicit_act_ids]
    slots = max(0, limit - len(priority))
    return [*priority, *secondary[:slots]]


def _candidate_reason(
    act: LegalActRow, text: str, topic_tags: list[str], explicit_ids: set[UUID], title: str
) -> str:
    if act.id in explicit_ids:
        return "Прямая нормативная ссылка в тексте документа."
    rule = _CORE_ACT_RULES.get(act.external_id)
    normalized = _normalized(" ".join((title, text)))
    if (
        rule
        and rule["topics"].intersection(topic_tags)
        and any(term in normalized for term in rule["terms"])
    ):
        return str(rule["reason"])
    shared = sorted(set(act.categories or []).intersection(topic_tags))
    if shared:
        labels = [_DOCUMENT_TOPIC_LABELS.get(topic, "иные требования") for topic in shared]
        return "Общие темы акта и документа: " + "; ".join(labels) + "."
    return "Тематическое совпадение слов названия акта с текстом документа."


def _title_lacks_subject(title: str) -> bool:
    remainder = re.sub(
        r"федеральный закон|закон рф|постановление правительства(?: российской федерации| рф)?|"
        r"приказ(?: министерства)?|от \d{2}\.\d{2}\.\d{4}|№?\s*[\d-]+(?:-фз|-н)?",
        " ",
        _normalized(title),
    )
    return len(re.sub(r"[^а-яa-z]", "", remainder)) < 5


def _has_protected_manual_decision(session: Session, version_id: UUID, act_id: UUID) -> bool:
    return (
        session.scalar(
            select(ClinicDocumentRegulatoryLinkRow.id).where(
                ClinicDocumentRegulatoryLinkRow.document_version_id == version_id,
                ClinicDocumentRegulatoryLinkRow.act_id == act_id,
                ClinicDocumentRegulatoryLinkRow.status.in_(_PROTECTED_LINK_STATUSES),
            )
        )
        is not None
    )


def _validated_link_analysis_result(
    *,
    response: dict,
    candidates: list[LegalActRow],
    source_text: str,
    explicit_refs: list[dict],
    candidate_reasons: dict[str, str],
) -> dict:
    candidate_ids = {act.external_id for act in candidates}
    outcomes = []
    for item in response.get("candidate_results", response.get("associations", [])):
        if not isinstance(item, dict) or item.get("act_external_id") not in candidate_ids:
            continue
        classification = item.get("classification")
        if classification not in {"potentially_applicable", "uncertain", "irrelevant"}:
            classification = (
                "potentially_applicable" if item.get("legal_basis_quote") else "uncertain"
            )
        raw_quotes = item.get("source_quotes", [])
        if not isinstance(raw_quotes, list):
            raw_quotes = [item.get("source_excerpt")]
        quotes = [
            quote[:4000]
            for quote in raw_quotes
            if isinstance(quote, str) and quote.strip() and quote in source_text
        ]
        if not quotes and classification == "potentially_applicable":
            classification = "uncertain"
        articles = item.get("article_refs", [])
        if not isinstance(articles, list):
            articles = []
        outcomes.append(
            {
                "act_external_id": item["act_external_id"],
                "classification": classification,
                "candidate_reason": candidate_reasons.get(item["act_external_id"]),
                "source_quotes": quotes,
                "article_refs": [
                    value[:120]
                    for value in articles
                    if isinstance(value, str) and value in source_text
                ],
                "reason": str(item.get("reason") or item.get("rationale") or "")[:2000],
                "uncertainty_reason": str(
                    item.get("uncertainty_reason") or item.get("uncertainty") or ""
                )[:1000],
            }
        )
    outcome_ids = {item["act_external_id"] for item in outcomes}
    for act in candidates:
        if act.external_id not in outcome_ids:
            outcomes.append(
                {
                    "act_external_id": act.external_id,
                    "classification": "uncertain",
                    "candidate_reason": candidate_reasons.get(act.external_id),
                    "source_quotes": [],
                    "article_refs": [],
                    "reason": (
                        "Для кандидата нет результата анализа; отсутствие результата "
                        "не означает нерелевантность."
                    ),
                    "uncertainty_reason": "Требуется повторный или ручной анализ.",
                }
            )
    processes = []
    for process in response.get("regulated_processes", []):
        if not isinstance(process, dict) or not isinstance(process.get("process"), str):
            continue
        quotes = process.get("source_quotes", [])
        if not isinstance(quotes, list):
            continue
        valid = [q[:4000] for q in quotes if isinstance(q, str) and q in source_text]
        processes.append({"process": process["process"][:500], "source_quotes": valid})
    direct = [
        {
            "act_external_id": row["act"].external_id if row.get("act") else None,
            "reference_text": str(row.get("reference_text") or "")[:500],
            "source_excerpt": row.get("document_excerpt"),
            "status": row.get("status"),
            "article_refs": list(row.get("article_refs") or []),
        }
        for row in explicit_refs
    ]
    return {
        "schema_version": 1,
        "status": "completed",
        "candidate_act_external_ids": [act.external_id for act in candidates],
        "candidate_outcomes": outcomes,
        "regulated_processes": processes,
        "direct_references": direct,
        "additional_direct_mentions": [
            item
            for item in response.get("additional_direct_mentions", [])
            if isinstance(item, dict)
            and isinstance(item.get("source_quote"), str)
            and item["source_quote"] in source_text
        ],
        "limitations": [
            str(item)[:1000] for item in response.get("limitations", []) if isinstance(item, str)
        ],
    }


def _link_dedupe_key(
    *,
    method: str,
    act_id: UUID | None,
    reference_text: str | None,
    article_refs: list[str],
    document_excerpt: str | None,
) -> str:
    stable = "|".join(
        (
            method,
            str(act_id or "unresolved"),
            _normalized(reference_text or ""),
            ",".join(sorted(set(article_refs))),
            _normalized(document_excerpt or ""),
        )
    )
    return hashlib.sha256(stable.encode("utf-8")).hexdigest()


def _save_document_link(
    session: Session,
    document: ClinicDocumentRow,
    version: ClinicDocumentVersionRow,
    *,
    act: LegalActRow | None,
    legal_act_version: LegalActVersionRow | None = None,
    status: str,
    method: str,
    reference_text: str | None = None,
    article_refs: list[str] | None = None,
    document_excerpt: str | None = None,
    legal_basis: str | None = None,
    explanation: str | None = None,
    uncertainty: str | None = None,
) -> ClinicDocumentRegulatoryLinkRow:
    articles = list(dict.fromkeys(article_refs or []))
    dedupe_key = _link_dedupe_key(
        method=method,
        act_id=act.id if act else None,
        reference_text=reference_text,
        article_refs=articles,
        document_excerpt=document_excerpt,
    )
    existing = session.scalar(
        select(ClinicDocumentRegulatoryLinkRow).where(
            ClinicDocumentRegulatoryLinkRow.document_version_id == version.id,
            ClinicDocumentRegulatoryLinkRow.dedupe_key == dedupe_key,
        )
    )
    if existing is not None:
        return existing
    if method == "llm" and act is not None:
        provisional = session.scalar(
            select(ClinicDocumentRegulatoryLinkRow).where(
                ClinicDocumentRegulatoryLinkRow.document_version_id == version.id,
                ClinicDocumentRegulatoryLinkRow.act_id == act.id,
                ClinicDocumentRegulatoryLinkRow.method == "rules",
                ClinicDocumentRegulatoryLinkRow.status == "needs_review",
                ClinicDocumentRegulatoryLinkRow.reference_text.is_(None),
            )
        )
        if provisional is not None:
            provisional.legal_act_version_id = legal_act_version.id if legal_act_version else None
            provisional.status = status
            provisional.method = method
            provisional.reference_text = reference_text
            provisional.article_refs = articles
            provisional.document_excerpt = document_excerpt
            provisional.legal_basis = legal_basis
            provisional.explanation = explanation
            provisional.uncertainty = uncertainty
            provisional.dedupe_key = dedupe_key
            session.flush()
            return provisional
    row = ClinicDocumentRegulatoryLinkRow(
        id=uuid4(),
        organization_id=document.organization_id,
        document_id=document.id,
        document_version_id=version.id,
        act_id=act.id if act else None,
        legal_act_version_id=legal_act_version.id if legal_act_version else None,
        status=status,
        method=method,
        reference_text=reference_text,
        article_refs=articles,
        document_excerpt=document_excerpt,
        legal_basis=legal_basis,
        explanation=explanation,
        uncertainty=uncertainty,
        dedupe_key=dedupe_key,
        created_at=datetime.now(UTC),
    )
    session.add(row)
    session.flush()
    return row


def analyze_document_regulatory_links(
    session: Session,
    document: ClinicDocumentRow,
    version: ClinicDocumentVersionRow,
    *,
    analyzer=None,
) -> list[ClinicDocumentRegulatoryLinkRow]:
    """Store deterministic citations and tentative content links for one immutable version."""
    acts = list(session.scalars(select(LegalActRow).order_by(LegalActRow.external_id)))
    explicit_refs = _explicit_reference_rows(version.content, acts)
    explicit_ids = {row["act"].id for row in explicit_refs if row["act"] is not None}
    saved = [
        _save_document_link(
            session,
            document,
            version,
            act=ref["act"],
            status=ref["status"],
            method="rules",
            reference_text=ref["reference_text"],
            article_refs=ref["article_refs"],
            document_excerpt=ref["document_excerpt"],
            uncertainty=ref["uncertainty"],
        )
        for ref in explicit_refs
    ]

    topic_tags = _document_topics(version.content)
    document.topic_tags = list(dict.fromkeys([*(document.topic_tags or []), *topic_tags]))
    for row in explicit_refs:
        if row["act"] and row["status"] != "rejected":
            document.regulatory_act_external_ids = list(
                dict.fromkeys(
                    [*(document.regulatory_act_external_ids or []), row["act"].external_id]
                )
            )

    candidates = _candidate_acts_for_document(
        version.content,
        topic_tags,
        acts,
        explicit_ids,
        document_title=document.title,
    )
    candidates = [act for act in candidates if act.id not in explicit_ids]
    if not candidates:
        version.regulatory_analysis_status = "completed_rules_only"
        version.regulatory_analysis_error = None
        version.regulatory_analysis_result = _validated_link_analysis_result(
            response={},
            candidates=[],
            source_text=version.content,
            explicit_refs=explicit_refs,
            candidate_reasons={},
        )
        session.flush()
        return saved

    if analyzer is None or document.document_kind == "external_permit":
        for act in candidates:
            reason = _candidate_reason(
                act, version.content, topic_tags, explicit_ids, document.title
            )
            link = _save_document_link(
                session,
                document,
                version,
                act=act,
                status="needs_review",
                method="rules",
                document_excerpt=version.content[:500],
                explanation=reason,
                uncertainty=(
                    "Кандидат предназначен только для проверки; юридическая применимость "
                    "не подтверждена."
                ),
            )
            saved.append(link)
        version.regulatory_analysis_status = (
            "completed_rules_only"
            if document.document_kind == "external_permit"
            else "awaiting_review"
        )
        version.regulatory_analysis_error = None
        session.flush()
        return saved

    if analyzer is None:
        for act in candidates:
            categories = sorted(set(act.categories or []).intersection(topic_tags))
            link = _save_document_link(
                session,
                document,
                version,
                act=act,
                status="needs_review",
                method="rules",
                document_excerpt=version.content[:500],
                explanation=(
                    "Кандидат найден по тематическим категориям документа: " + ", ".join(categories)
                ),
                uncertainty=(
                    "Тематическое совпадение не подтверждает юридическую применимость. "
                    "Для анализа моделью требуется отдельный явный запуск."
                ),
            )
            saved.append(link)
        version.regulatory_analysis_status = "awaiting_review"
        version.regulatory_analysis_error = None
        session.flush()
        return saved

    verified_versions = list(
        session.scalars(
            select(LegalActVersionRow).where(
                LegalActVersionRow.act_id.in_([act.id for act in candidates]),
                LegalActVersionRow.verification_status.in_(
                    {"confirmed_current", "current_verified"}
                ),
                LegalActVersionRow.completeness_status == "full",
            )
        )
    )
    versions_by_act = {row.act_id: row for row in verified_versions}
    payload = {
        "document_title": document.title,
        "document_kind": document.document_kind,
        "document_topics": topic_tags,
        "document_text": version.content[:24_000],
        "explicitly_referenced_act_ids": sorted(
            row["act"].external_id for row in explicit_refs if row["act"] is not None
        ),
        "candidate_acts": [
            {
                "external_id": act.external_id,
                "card_id": str(act.id),
                "title": act.title,
                "official_title": act.title,
                "title_completeness": (
                    "incomplete" if _title_lacks_subject(act.title) else "as_stored"
                ),
                "title_gap_reason": (
                    "В карточке каталога не указана содержательная часть официального названия."
                    if _title_lacks_subject(act.title)
                    else None
                ),
                "act_type": act.act_type,
                "number": act.number,
                "adopted_on": act.adopted_on.isoformat() if act.adopted_on else None,
                "issuing_authority": act.issuing_authority,
                "categories": act.categories or [],
                "candidate_reason": _candidate_reason(
                    act, version.content, topic_tags, explicit_ids, document.title
                ),
                "legal_status": act.legal_status,
                "status_verification": act.verification_status,
                "status_last_checked_at": (
                    act.last_checked_at.isoformat() if act.last_checked_at else None
                ),
                "verified_version_id": str(versions_by_act[act.id].id)
                if act.id in versions_by_act
                else None,
                "verified_version_valid_from": (
                    versions_by_act[act.id].valid_from.isoformat()
                    if act.id in versions_by_act and versions_by_act[act.id].valid_from
                    else None
                ),
                "verified_version_source_url": (
                    versions_by_act[act.id].source_url if act.id in versions_by_act else None
                ),
                "confirmed_current_text": versions_by_act[act.id].text_content[:8_000]
                if act.id in versions_by_act and versions_by_act[act.id].text_content
                else None,
            }
            for act in candidates
        ],
        "required_json_shape": {
            "regulated_processes": [
                {"process": "short process description", "source_quotes": ["exact document quote"]}
            ],
            "direct_mentions": [
                {
                    "act_external_id": "catalog ID or null",
                    "act_reference": "exact reference or unresolved description",
                    "source_quote": "exact document quote",
                    "article_refs": ["only exact references in the document"],
                }
            ],
            "candidate_results": [
                {
                    "act_external_id": "one supplied candidate ID",
                    "classification": "potentially_applicable|uncertain|irrelevant",
                    "source_quotes": ["exact document quote"],
                    "article_refs": ["exact citations only"],
                    "reason": "specific rationale",
                    "uncertainty_reason": "optional reason",
                }
            ],
            "additional_direct_mentions": [],
            "limitations": [],
        },
        "instructions": [
            (
                "Верни результат для каждого candidate_act с classification: "
                "potentially_applicable, uncertain или irrelevant."
            ),
            "Результат относится к этой версии документа и является предварительным.",
            "Каждый source_excerpt должен дословно встречаться в document_text.",
            "Не считай прямое упоминание доказательством применимости.",
            "Не придумывай статьи, пункты или нормативное основание.",
            "Заполняй legal_basis_quote только дословной цитатой из confirmed_current_text.",
            "Если подтвержденного текста нет, оставь legal_basis_quote пустым и укажи "
            "неопределенность.",
            "Не дублируй акты из explicitly_referenced_act_ids.",
            "Не формируй предложения по редактированию документа.",
            "Не считай отсутствие акта среди candidate_acts отрицательным результатом.",
            (
                "Если title_completeness=incomplete, не додумывай название; явно укажи "
                "пробел метаданных."
            ),
        ],
    }
    call = analyzer
    version.regulatory_analysis_status = "processing"
    version.regulatory_analysis_error = None
    session.flush()
    try:
        response = call(
            "Ты помощник по предварительному сопоставлению внутреннего документа клиники "
            "с каталогом нормативных актов. Все выводы требуют проверки человеком.",
            payload,
        )
        associations = response.get("candidate_results", response.get("associations", []))
        if not isinstance(associations, list):
            raise ValueError("LLM response associations must be a list")
        candidate_by_external_id = {act.external_id: act for act in candidates}
        for association in associations[: max(30, len(candidates))]:
            if not isinstance(association, dict):
                continue
            external_id = association.get("act_external_id")
            act = candidate_by_external_id.get(external_id)
            if act is None:
                continue
            if act.id in explicit_ids:
                continue
            classification = association.get("classification")
            quotes = association.get("source_quotes", [])
            if not isinstance(quotes, list):
                quotes = []
            valid_quotes = [
                quote
                for quote in quotes
                if isinstance(quote, str) and quote.strip() and quote in version.content
            ]
            excerpt = association.get("source_excerpt")
            if not valid_quotes and isinstance(excerpt, str) and excerpt in version.content:
                valid_quotes = [excerpt]
            if not valid_quotes:
                # Preserve uncertainty even when the response has no usable quote.
                if classification not in {"uncertain", "irrelevant"}:
                    classification = "uncertain"
                excerpt = None
            else:
                excerpt = "\n".join(valid_quotes)[:4000]
            version_row = versions_by_act.get(act.id)
            basis_quote = association.get("legal_basis_quote")
            verified_basis = bool(
                version_row
                and version_row.text_content
                and isinstance(basis_quote, str)
                and basis_quote
                and basis_quote in version_row.text_content
            )
            article_refs = association.get("article_refs", [])
            if not isinstance(article_refs, list):
                article_refs = []
            articles = [value.strip()[:120] for value in article_refs if isinstance(value, str)]
            articles = [value for value in articles if value and value in version.content]
            uncertainty = association.get("uncertainty")
            if not verified_basis:
                uncertainty = uncertainty or (
                    "Нет подтвержденной актуальной редакции с проверяемой цитатой основания."
                )
            if classification in {"potentially_applicable", "potentially_related"}:
                link_status = "potentially_applicable"
            elif classification == "irrelevant":
                link_status = "irrelevant"
            elif classification is None and verified_basis:
                link_status = "inferred_applicable"
            elif classification in {"uncertain", None}:
                link_status = "needs_review"
            else:
                # Legacy association responses are tentative unless a full, verified basis exists.
                link_status = "inferred_applicable" if verified_basis else "potentially_applicable"
            if _has_protected_manual_decision(session, version.id, act.id):
                continue
            link = _save_document_link(
                session,
                document,
                version,
                act=act,
                legal_act_version=version_row if verified_basis else None,
                status=link_status,
                method="llm",
                reference_text=external_id,
                article_refs=articles,
                document_excerpt=excerpt,
                legal_basis=basis_quote if verified_basis else None,
                explanation=str(association.get("rationale") or "")[:2000] or None,
                uncertainty=str(uncertainty or "")[:1000] or None,
            )
            saved.append(link)
            if verified_basis and link_status == "inferred_applicable":
                document.regulatory_act_external_ids = list(
                    dict.fromkeys([*(document.regulatory_act_external_ids or []), act.external_id])
                )
        response_topics = response.get("topic_tags", [])
        if isinstance(response_topics, list):
            clean_topics = [
                value.strip()[:100]
                for value in response_topics
                if isinstance(value, str) and value.strip()
            ]
            document.topic_tags = list(dict.fromkeys([*(document.topic_tags or []), *clean_topics]))
        version.regulatory_analysis_status = "completed"
        version.regulatory_analysis_result = _validated_link_analysis_result(
            response=response,
            candidates=candidates,
            source_text=version.content,
            explicit_refs=explicit_refs,
            candidate_reasons={
                act.external_id: _candidate_reason(
                    act, version.content, topic_tags, explicit_ids, document.title
                )
                for act in candidates
            },
        )
    except Exception as exc:
        version.regulatory_analysis_status = "failed"
        version.regulatory_analysis_error = safe_processing_error(exc)
    session.flush()
    return saved


def import_clinic_document(
    session: Session,
    *,
    title: str,
    organization_id: UUID,
    regulatory_act_external_ids: list[str] | None = None,
    docx_bytes: bytes,
    artifact_store: FileArtifactStore,
    document_kind: str = "internal",
    source_url: str | None = None,
    link_analyzer=None,
) -> ClinicDocumentRow:
    if not title.strip():
        raise ValueError("Укажите название документа")
    if document_kind not in {"internal", "external_permit"}:
        raise ValueError("Поддерживаются только внутренний документ и внешнее разрешение")
    document_id = uuid4()
    generated_key = f"clinic-document-{document_id.hex}"
    validate_docx(docx_bytes)
    content = extract_docx_text(docx_bytes)
    if not content.strip():
        raise DocxError("В DOCX не найден текст документа")
    digest = hashlib.sha256(docx_bytes).hexdigest()
    artifact_path = artifact_store.put(docx_bytes, digest)
    document = ClinicDocumentRow(
        id=document_id,
        organization_id=organization_id,
        external_key=generated_key,
        title=title.strip(),
        document_kind=document_kind,
        source_url=source_url,
        topic_tags=[],
        regulatory_act_external_ids=list(dict.fromkeys(regulatory_act_external_ids or [])),
        created_at=datetime.now(UTC),
    )
    session.add(document)
    session.flush()
    version = _new_version(
        document.id,
        1,
        content,
        "Исходный DOCX загружен.",
        docx_path=str(artifact_path),
        docx_sha256=digest,
    )
    session.add(version)
    session.flush()
    analyze_document_regulatory_links(session, document, version, analyzer=link_analyzer)
    return document


def import_clinic_document_version(
    session: Session,
    document: ClinicDocumentRow,
    *,
    docx_bytes: bytes,
    artifact_store: FileArtifactStore,
    link_analyzer=None,
) -> ClinicDocumentVersionRow:
    if document.archived_at is not None:
        raise ValueError("Архивный документ нельзя обновить")
    validate_docx(docx_bytes)
    content = extract_docx_text(docx_bytes)
    if not content.strip():
        raise DocxError("В DOCX не найден текст документа")
    current_version = (
        session.scalar(
            select(ClinicDocumentVersionRow.version_number)
            .where(ClinicDocumentVersionRow.document_id == document.id)
            .order_by(ClinicDocumentVersionRow.version_number.desc())
            .limit(1)
        )
        or 0
    )
    digest = hashlib.sha256(docx_bytes).hexdigest()
    artifact_path = artifact_store.put(docx_bytes, digest)
    version = _new_version(
        document.id,
        current_version + 1,
        content,
        "Новая версия документа загружена.",
        docx_path=str(artifact_path),
        docx_sha256=digest,
    )
    session.add(version)
    session.flush()
    analyze_document_regulatory_links(session, document, version, analyzer=link_analyzer)
    return version


def create_document_proposals(
    session: Session,
    publication: PublicationRow,
    artifact_store: FileArtifactStore,
    *,
    organization_id: UUID | None = None,
) -> list[DocumentChangeProposalRow]:
    metadata = publication.source_metadata
    analysis = metadata.get("change_analysis")
    if not isinstance(analysis, dict) or analysis.get("status") != "needs_review":
        raise RuntimeError("Для публикации нет завершённого анализа со статусом needs_review")
    act_external_id = analysis.get("affected_act_external_id")
    if not act_external_id:
        raise RuntimeError("Анализ не выбрал затронутый акт")
    source_quotes = analysis.get("source_quotes") or []
    if not source_quotes:
        raise RuntimeError("Анализ не содержит цитат первоисточника")
    publication_source_quotes = source_quotes

    impact_by_key = {
        item.get("document_external_key"): item
        for item in metadata.get("document_impacts", [])
        if isinstance(item, dict) and item.get("document_external_key")
    }
    documents_query = select(ClinicDocumentRow).where(ClinicDocumentRow.archived_at.is_(None))
    if organization_id is not None:
        documents_query = documents_query.where(
            ClinicDocumentRow.organization_id == organization_id
        )
    documents = list(session.scalars(documents_query.order_by(ClinicDocumentRow.title)))
    linked_documents = []
    for document in documents:
        impact = impact_by_key.get(document.external_key) or {}
        if document.document_kind == "external_permit":
            continue
        if (
            impact.get("impact_status") != "affected"
            or impact.get("change_basis_type") not in _CONFIRMED_CHANGE_BASES
            or impact.get("affected_act_external_id") != act_external_id
            or not impact.get("confirmed_source_facts")
        ):
            continue
        base_version = _current_version(session, document.id)
        if base_version is None or str(base_version.id) != impact.get("document_version_id"):
            continue
        linked_documents.append(document)
    if not linked_documents:
        return []

    proposals: list[DocumentChangeProposalRow] = []
    document_impacts = dict(impact_by_key)
    for document in linked_documents:
        existing = session.scalar(
            select(DocumentChangeProposalRow).where(
                DocumentChangeProposalRow.publication_id == publication.id,
                DocumentChangeProposalRow.document_id == document.id,
            )
        )
        if existing:
            if not existing.prepared_docx_path:
                base_version = session.get(ClinicDocumentVersionRow, existing.base_version_id)
                if base_version is None or not base_version.docx_path:
                    raise DocxError("Для исходной версии не сохранён DOCX")
                prepared = replace_docx_fragment(
                    Path(base_version.docx_path).read_bytes(),
                    existing.before_text,
                    existing.proposed_text,
                )
                digest = hashlib.sha256(prepared).hexdigest()
                existing.prepared_docx_path = str(artifact_store.put(prepared, digest))
                existing.prepared_docx_sha256 = digest
            proposals.append(existing)
            continue
        base_version = _current_version(session, document.id)
        if base_version is None:
            continue
        if not base_version.docx_path:
            raise DocxError("В исходной версии документа нет DOCX-файла")
        impact = impact_by_key[document.external_key]
        impact_facts = impact.get("confirmed_source_facts") or []
        source_facts = []
        for index, fact in enumerate(impact_facts):
            if not isinstance(fact, dict) or not isinstance(fact.get("quote"), str):
                continue
            source_facts.append(
                {
                    **{key: value for key, value in fact.items() if key != "index"},
                    "impact_fact_index": fact.get("index"),
                    "index": index,
                }
            )
        source_quotes = [
            quote
            for quote in publication_source_quotes
            if isinstance(quote, dict)
            and isinstance(quote.get("quote"), str)
            and any(
                _normalized(fact["quote"]) in _normalized(quote["quote"]) for fact in source_facts
            )
        ]
        if not source_facts or not source_quotes:
            continue
        proposal_analysis = {
            key: value
            for key, value in analysis.items()
            if key not in {"source_facts", "source_quotes"}
        }
        proposal_analysis = _analysis_for_document_prompt(proposal_analysis)
        model_result = openai_compatible_json(
            "Ты предлагаешь локальную редакционную правку внутреннего документа клиники. "
            "Не утверждай юридический вывод и используй только приложенное основание.",
            {
                "schema": {
                    "change_status": "requires_change|potentially_affected|not_affected",
                    "change_basis_type": "confirmed_contradiction|explicit_repealed_reference|none",
                    "impact_summary": "why this document is or is not affected",
                    "before_text": "точная существующая подстрока документа",
                    "proposed_text": "новая редакция только этого фрагмента",
                    "rationale": "краткое основание по-русски",
                    "source_quote_indexes": [0],
                    "source_fact_indexes": [0],
                    "additional_documents": [
                        {
                            "operation_type": "split_document",
                            "title": "Название отдельного документа",
                            "content": "Текст отдельного документа",
                            "source_fragment": "точный фрагмент исходного документа",
                            "rationale": "почему фрагмент выделен в отдельный документ",
                            "source_fact_indexes": [0],
                        }
                    ],
                    "needs_review": True,
                },
                "rules": [
                    "Отвечай только JSON.",
                    "before_text должен дословно встречаться в document_text.",
                    "Не переписывай весь документ; предложи минимальный безопасный фрагмент.",
                    (
                        "Если требование нельзя исполнить правкой одного документа, верни "
                        "additional_documents с операцией split_document. Сохрани в content "
                        "весь исходный фрагмент без потери смысла; не выдавай простую ссылку "
                        "на отдельную форму за выполненное разделение."
                    ),
                    (
                        "Для каждого дополнительного документа source_fragment должен дословно "
                        "встречаться в before_text и быть исключён из proposed_text."
                    ),
                    (
                        "Опирайся на source_facts, analysis и source_quotes; "
                        "не добавляй правовых фактов."
                    ),
                    (
                        "requires_change разрешён только при подтверждённом противоречии "
                        "или прямой устаревшей ссылке на отменённое положение."
                    ),
                    (
                        "Для прямой устаревшей ссылки before_text должен указывать изменённый "
                        "акт, а не только правила или законодательство в общем виде."
                    ),
                    (
                        "Общая фраза о правилах или действующем законодательстве не становится "
                        "устаревшей только из-за изменения конкретного акта."
                    ),
                    (
                        "Если документ относится к теме, но конфликт или устаревшая ссылка "
                        "не доказаны, верни potentially_affected и не предлагай текст."
                    ),
                    (
                        "При not_affected или potentially_affected оставь before_text "
                        "и proposed_text пустыми."
                    ),
                    (
                        "Каждое основание предложения привяжи к source_fact_indexes "
                        "и source_quote_indexes."
                    ),
                    (
                        "Не утверждай полноту сравнения с прежней редакцией, "
                        "если она не предоставлена."
                    ),
                    "Сохраняй исходный смысл там, где первоисточник не требует изменения.",
                    "Всегда устанавливай needs_review=true; человек проверяет каждое решение.",
                ],
                "publication": {
                    "id": publication.external_id,
                    "title": metadata.get("official_title", ""),
                    "url": publication.source_url,
                },
                "analysis": proposal_analysis,
                "impact_assessment": {
                    key: impact.get(key)
                    for key in (
                        "impact_status",
                        "impact_summary",
                        "document_excerpt",
                        "uncertainty_reason",
                    )
                },
                "synthetic_factual_context": impact.get("synthetic_factual_context"),
                "verified_requirement_context": impact.get("verified_requirement_context"),
                "document_title": document.title,
                "document_text": base_version.content,
                "source_facts": source_facts,
                "historical_comparison": _historical_comparison_prompt(analysis),
                "source_quotes": source_quotes,
                "known_limitations": [
                    "Текст изменяемого нормативного акта целиком не загружен.",
                    "Юридическая связь и влияние требуют проверки человеком.",
                ],
            },
        )
        legacy_impact_status = model_result.get("impact_status")
        change_status = model_result.get("change_status")
        if change_status is None:
            change_status = {
                "affected": "potentially_affected",
                "unclear": "potentially_affected",
                "not_affected": "not_affected",
            }.get(legacy_impact_status)
        impact_summary = model_result.get("impact_summary")
        if change_status not in {"requires_change", "potentially_affected", "not_affected"}:
            raise RuntimeError("LLM вернула неверный change_status")
        if model_result.get("needs_review") is not True:
            raise RuntimeError("LLM должна оставить результат со статусом needs_review")
        if not isinstance(impact_summary, str) or not impact_summary.strip():
            raise RuntimeError("LLM не объяснила влияние на внутренний документ")
        before_text = str(model_result.get("before_text", ""))
        proposed_text = str(model_result.get("proposed_text", ""))
        act_reference = {
            "external_id": act_external_id,
            "title": analysis.get("affected_act_title", ""),
        }
        has_specific_act_reference = bool(find_act_mentions(before_text, [act_reference]))
        if legacy_impact_status == "affected" and before_text and not has_specific_act_reference:
            change_status = "potentially_affected"
            impact_summary = (
                "Документ тематически связан с правилами платных услуг, но его фрагмент "
                "не ссылается на изменённый акт. Первоисточник не доказывает, что эта общая "
                "формулировка устарела; нужна проверка человеком."
            )
        fact_indexes = model_result.get("source_fact_indexes")
        has_cited_source_facts = (
            isinstance(fact_indexes, list)
            and bool(fact_indexes)
            and all(
                isinstance(index, int)
                and not isinstance(index, bool)
                and 0 <= index < len(source_facts)
                for index in fact_indexes
            )
        )
        basis_type = model_result.get("change_basis_type")
        if change_status == "requires_change" and not has_cited_source_facts:
            change_status = "potentially_affected"
            impact_summary = (
                f"{impact_summary.strip()} Основание не связано с проверенными фактами "
                "первоисточника; "
                "правка не подготовлена. Требуется проверка человеком."
            )
        if change_status == "requires_change" and basis_type == "explicit_repealed_reference":
            if not has_specific_act_reference:
                change_status = "potentially_affected"
                impact_summary = (
                    f"{impact_summary.strip()} В исходном фрагменте нет прямой ссылки "
                    "на отменённый "
                    "акт; общая формулировка не считается устаревшей. Требуется проверка человеком."
                )
        if change_status == "requires_change" and basis_type not in {
            "confirmed_contradiction",
            "explicit_repealed_reference",
        }:
            change_status = "potentially_affected"
            impact_summary = (
                f"{impact_summary.strip()} Модель не указала подтверждённый тип "
                "правового основания; "
                "правка не подготовлена. Требуется проверка человеком."
            )
        impact_status = "not_affected" if change_status == "not_affected" else "affected"
        if change_status != "requires_change":
            if legacy_impact_status == "affected" or before_text or proposed_text:
                impact_summary = (
                    f"{impact_summary.strip()} Черновой текст модели отброшен: "
                    "необходимость изменения "
                    "не подтверждена."
                )
            document_impacts[document.external_key] = {
                **document_impacts.get(document.external_key, {}),
                "document_external_key": document.external_key,
                "document_title": document.title,
                "impact_status": impact_status,
                "change_status": change_status,
                "impact_summary": impact_summary.strip(),
                "needs_review": True,
                "publication_url": publication.source_url,
                "source_facts": source_facts,
            }
            continue
        rationale = str(model_result.get("rationale", "")).strip()
        indexes = model_result.get("source_quote_indexes")
        if not before_text or before_text not in base_version.content:
            raise RuntimeError("LLM предложил фрагмент, которого нет в текущей версии документа")
        if not proposed_text.strip() or proposed_text == before_text:
            raise RuntimeError("LLM не предложила изменённый текст")
        if not rationale:
            raise RuntimeError("LLM не вернула основание предложения")
        if not isinstance(indexes, list) or not indexes:
            raise RuntimeError("LLM не связала предложение с цитатой первоисточника")
        if any(
            not isinstance(index, int) or isinstance(index, bool) or index < 0 for index in indexes
        ):
            raise RuntimeError("LLM вернула неверный номер цитаты")
        try:
            selected_quotes = [source_quotes[index] for index in indexes]
        except (IndexError, TypeError) as exc:
            raise RuntimeError("LLM вернула неверный номер цитаты") from exc

        try:
            prepared_docx = replace_docx_fragment(
                Path(base_version.docx_path).read_bytes(), before_text, proposed_text
            )
        except OSError as exc:
            raise DocxError("Не удалось прочитать исходный DOCX") from exc
        expected_content = base_version.content.replace(before_text, proposed_text, 1)
        if extract_docx_text(prepared_docx) != expected_content:
            raise DocxError("Текст подготовленного DOCX не совпал с ожидаемой редакцией")
        prepared_hash = hashlib.sha256(prepared_docx).hexdigest()
        prepared_path = artifact_store.put(prepared_docx, prepared_hash)
        additional_outputs = _prepare_additional_document_outputs(
            model_result.get("additional_documents", []),
            source_content=base_version.content,
            before_text=before_text,
            proposed_text=proposed_text,
            source_facts=source_facts,
            act_external_id=act_external_id,
            source_url=publication.source_url,
            effective_on=analysis.get("effective_on"),
            artifact_store=artifact_store,
        )

        proposal = DocumentChangeProposalRow(
            id=uuid4(),
            publication_id=publication.id,
            document_id=document.id,
            base_version_id=base_version.id,
            before_text=before_text,
            proposed_text=proposed_text,
            rationale=rationale,
            source_excerpt=selected_quotes,
            prepared_docx_path=str(prepared_path),
            prepared_docx_sha256=prepared_hash,
            additional_outputs=additional_outputs,
            status="pending",
            created_at=datetime.now(UTC),
        )
        session.add(proposal)
        session.flush()
        proposals.append(proposal)
        document_impacts[document.external_key] = {
            **document_impacts.get(document.external_key, {}),
            "document_external_key": document.external_key,
            "document_title": document.title,
            "impact_status": "affected",
            "change_status": "requires_change",
            "impact_summary": impact_summary.strip(),
            "needs_review": True,
            "publication_url": publication.source_url,
            "source_facts": source_facts,
        }
    impact_records = list(document_impacts.values())
    if impact_records != list(metadata.get("document_impacts", [])):
        publication.source_metadata = {**metadata, "document_impacts": impact_records}
    return proposals


def _prepare_additional_document_outputs(
    raw_outputs,
    *,
    source_content: str,
    before_text: str,
    proposed_text: str,
    source_facts: list[dict],
    act_external_id: str,
    source_url: str,
    effective_on,
    artifact_store: FileArtifactStore,
) -> list[dict]:
    if raw_outputs in (None, []):
        return []
    if not isinstance(raw_outputs, list) or len(raw_outputs) > 4:
        raise RuntimeError("LLM вернула неверный список дополнительных документов")

    prepared_outputs: list[dict] = []
    for output in raw_outputs:
        if not isinstance(output, dict) or output.get("operation_type") != "split_document":
            raise RuntimeError("Поддерживается только явная операция разделения документа")
        title = output.get("title")
        content = output.get("content")
        source_fragment = output.get("source_fragment")
        rationale = output.get("rationale")
        indexes = output.get("source_fact_indexes")
        if not all(isinstance(value, str) and value.strip() for value in (title, content,
                source_fragment, rationale)):
            raise RuntimeError("Операция разделения содержит пустые обязательные поля")
        if len(title) > 500 or len(content) > 30000:
            raise RuntimeError("Дополнительный документ превышает допустимый размер")
        if before_text.count(source_fragment) != 1 or source_content.count(source_fragment) < 1:
            raise RuntimeError(
                "Фрагмент для разделения должен один раз находиться в проверяемой правке"
            )
        if source_fragment in proposed_text:
            raise RuntimeError(
                "Фрагмент согласия должен быть удалён из редакции исходного документа"
            )
        if source_fragment not in content:
            raise RuntimeError(
                "Отдельный документ должен сохранять точный исходный фрагмент"
            )
        if (
            not isinstance(indexes, list)
            or not indexes
            or any(
                not isinstance(index, int)
                or isinstance(index, bool)
                or not 0 <= index < len(source_facts)
                for index in indexes
            )
        ):
            raise RuntimeError(
                "Для дополнительного документа не указано проверенное нормативное основание"
            )
        start = source_content.index(source_fragment)
        location = f"абзац {source_content[:start].count(chr(10) + chr(10)) + 1}"
        basis = [source_facts[index] for index in dict.fromkeys(indexes)]
        docx_bytes = build_standalone_docx(title.strip(), content.strip())
        docx_content = extract_docx_text(docx_bytes)
        if source_fragment not in docx_content:
            raise DocxError("Отдельный DOCX не содержит исходный согласованный фрагмент")
        digest = hashlib.sha256(docx_bytes).hexdigest()
        path = artifact_store.put(docx_bytes, digest)
        prepared_outputs.append(
            {
                "operation_type": "split_document",
                "act_external_id": act_external_id,
                "title": title.strip(),
                "content": docx_content,
                "source_fragment": source_fragment,
                "location": location,
                "rationale": rationale.strip(),
                "normative_basis": basis,
                "effective_on": effective_on,
                "source_url": source_url,
                "docx_path": str(path),
                "docx_sha256": digest,
            }
        )
    return prepared_outputs


def assess_document_impacts(
    session: Session,
    publication: PublicationRow,
    *,
    organization_id: UUID | None = None,
    analyzer=None,
    synthetic_factual_context: list[str] | None = None,
    verified_requirement_context: dict | None = None,
) -> list[dict]:
    """Review current document versions linked to an act, without preparing edits."""
    metadata = dict(publication.source_metadata)
    analysis = metadata.get("change_analysis")
    if not isinstance(analysis, dict) or not analysis.get("affected_act_external_id"):
        return []
    act_external_id = analysis["affected_act_external_id"]
    act = session.scalar(select(LegalActRow).where(LegalActRow.external_id == act_external_id))
    if act is None:
        return []
    facts = analysis.get("source_facts")
    quotes = analysis.get("source_quotes")
    if not isinstance(facts, list):
        facts = []
    if not isinstance(quotes, list):
        quotes = []
    verified_source_facts = [
        {"index": index, **fact}
        for index, fact in enumerate(facts)
        if isinstance(fact, dict)
        and isinstance(fact.get("quote"), str)
        and fact["quote"]
        and any(
            isinstance(source_quote, dict)
            and isinstance(source_quote.get("quote"), str)
            and _normalized(fact["quote"]) in _normalized(source_quote["quote"])
            for source_quote in quotes
        )
    ]
    documents_query = select(ClinicDocumentRow).where(ClinicDocumentRow.archived_at.is_(None))
    if organization_id is not None:
        documents_query = documents_query.where(
            ClinicDocumentRow.organization_id == organization_id
        )
    documents = list(session.scalars(documents_query.order_by(ClinicDocumentRow.title)))
    impact_records = {
        item.get("document_external_key"): item
        for item in metadata.get("document_impacts", [])
        if isinstance(item, dict) and item.get("document_external_key")
    }
    evaluate = analyzer or openai_compatible_json
    results = []
    for document in documents:
        current = _current_version(session, document.id)
        if current is None:
            continue
        relations = list(
            session.scalars(
                select(ClinicDocumentRegulatoryLinkRow).where(
                    ClinicDocumentRegulatoryLinkRow.document_id == document.id,
                    ClinicDocumentRegulatoryLinkRow.document_version_id == current.id,
                    ClinicDocumentRegulatoryLinkRow.act_id == act.id,
                )
            )
        )
        if any(relation.status in {"manual_rejected", "rejected"} for relation in relations):
            continue
        relation = next((row for row in relations if row.status in _REVIEW_LINK_STATUSES), None)
        if relations and relation is None:
            continue
        if not relations and act_external_id not in (document.regulatory_act_external_ids or []):
            continue
        previous = impact_records.get(document.external_key) or {}
        if (
            previous.get("affected_act_external_id") == act_external_id
            and previous.get("document_version_id") == str(current.id)
            and previous.get("publication_external_id")
            == (publication.external_id or str(publication.id))
            and previous.get("impact_status") in {"affected", "not_affected", "needs_review"}
        ):
            results.append(previous)
            continue
        link_basis = {
            "status": relation.status if relation else "explicit_reference",
            "method": relation.method if relation else "manual_or_legacy",
            "reference_text": relation.reference_text if relation else None,
            "document_excerpt": relation.document_excerpt if relation else None,
            "explanation": relation.explanation if relation else None,
            "uncertainty": relation.uncertainty if relation else None,
        }
        prompt = {
            "publication": {
                "id": publication.external_id or str(publication.id),
                "url": publication.source_url,
                "title": metadata.get("official_title", ""),
            },
            "changed_act_external_id": act_external_id,
            "change_analysis": _analysis_for_document_prompt(analysis),
            "verified_source_facts": verified_source_facts,
            "verified_requirement_context": verified_requirement_context,
            "synthetic_factual_context": synthetic_factual_context,
            "document": {
                "id": document.external_key,
                "title": document.title,
                "kind": document.document_kind,
                "version_id": str(current.id),
                "text": current.content,
                "regulatory_relation": link_basis,
            },
            "required_result": {
                "impact_status": "affected|not_affected|needs_review",
                "affected_act_external_id": act_external_id,
                "publication_external_id": publication.external_id or str(publication.id),
                "document_version_id": str(current.id),
                "change_basis_type": "confirmed_contradiction|explicit_repealed_reference|none",
                "changed_provision": "exact quote from verified_source_facts, or empty",
                "source_fact_indexes": [0],
                "document_excerpt": "exact affected fragment from document, or empty",
                "explanation": "why this specific version is affected or not",
                "uncertainty_reason": "reason when status is needs_review",
            },
            "rules": [
                "Это предварительная проверка влияния конкретной публикации на указанную версию.",
                "Не предлагай редакцию и не возвращай новый текст документа.",
                "Не считай тематическое сходство или одну лишь связь достаточным основанием.",
                "Используй только verified_source_facts; каждый индекс должен указывать на факт.",
                (
                    "verified_requirement_context содержит отдельно проверенное основание; "
                    "не смешивай его с OCR или цитатами публикации."
                ),
                (
                    "synthetic_factual_context — заданные условия только этого синтетического "
                    "QA-сценария; не представляй их как сведения о реальной клинике."
                ),
                "При нехватке подтверждённых фактов верни needs_review.",
                (
                    "Для affected укажи проверяемую цитату изменившегося положения "
                    "и точный фрагмент документа."
                ),
                "Лицензия и другие external_permit могут требовать проверки, но не редактируются.",
            ],
        }
        response = evaluate(
            "Проверь влияние опубликованного изменения на конкретную версию документа. "
            "Верни структурированный результат в формате JSON. "
            "Не готовь правки; неопределенность сохраняй явно.",
            prompt,
        )
        status = response.get("impact_status")
        if status not in {"affected", "not_affected", "needs_review"}:
            status = "needs_review"
        indexes = response.get("source_fact_indexes")
        if not isinstance(indexes, list):
            indexes = []
        valid_indexes = [
            index
            for index in indexes
            if isinstance(index, int)
            and not isinstance(index, bool)
            and any(fact["index"] == index for fact in verified_source_facts)
        ]
        changed_provision = response.get("changed_provision")
        confirmed_facts = [fact for fact in verified_source_facts if fact["index"] in valid_indexes]
        if not isinstance(changed_provision, str) or not any(
            changed_provision and changed_provision == fact.get("quote") for fact in confirmed_facts
        ):
            changed_provision = None
        excerpt = response.get("document_excerpt")
        if not isinstance(excerpt, str) or not excerpt or excerpt not in current.content:
            excerpt = None
        basis_type = response.get("change_basis_type")
        if (
            response.get("affected_act_external_id") != act_external_id
            or response.get("document_version_id") != str(current.id)
            or response.get("publication_external_id")
            != (publication.external_id or str(publication.id))
            or not confirmed_facts
            or not changed_provision
            or not excerpt
            or basis_type not in _CONFIRMED_CHANGE_BASES
        ):
            if status == "affected":
                status = "needs_review"
        if (
            document.document_kind == "external_permit"
            and status == "affected"
            and not confirmed_facts
        ):
            status = "needs_review"
        record = {
            "document_external_key": document.external_key,
            "document_id": str(document.id),
            "document_title": document.title,
            "document_version_id": str(current.id),
            "affected_act_external_id": act_external_id,
            "publication_external_id": publication.external_id or str(publication.id),
            "impact_status": status,
            "change_status": {
                "affected": "requires_change",
                "not_affected": "not_affected",
                "needs_review": "potentially_affected",
            }[status],
            "change_basis_type": basis_type if status == "affected" else "none",
            "changed_provision": changed_provision,
            "document_excerpt": excerpt,
            "confirmed_source_facts": confirmed_facts if status == "affected" else [],
            "impact_summary": str(response.get("explanation") or "")[:2000],
            "uncertainty_reason": str(response.get("uncertainty_reason") or "")[:1000]
            if status == "needs_review"
            else None,
            "needs_review": status == "needs_review" or document.document_kind == "external_permit",
            "document_kind": document.document_kind,
            "publication_url": publication.source_url,
            "source_facts": facts,
            "synthetic_factual_context": synthetic_factual_context,
            "verified_requirement_context": verified_requirement_context,
        }
        impact_records[document.external_key] = record
        results.append(record)
    publication.source_metadata = {**metadata, "document_impacts": list(impact_records.values())}
    session.flush()
    return results


def prepare_proposals_after_source_analysis(
    session: Session,
    publication: PublicationRow,
    artifact_store: FileArtifactStore,
    *,
    organization_id: UUID | None = None,
    impact_analyzer=None,
    synthetic_factual_context: list[str] | None = None,
    verified_requirement_context: dict | None = None,
) -> list[DocumentChangeProposalRow]:
    """Automatically assess linked documents after a successful source analysis."""
    publication_id = publication.id
    metadata = dict(publication.source_metadata)
    analysis = metadata.get("change_analysis")
    if (
        metadata.get("analysis_status") != "completed"
        or not isinstance(analysis, dict)
        or not analysis.get("affected_act_external_id")
    ):
        return []

    try:
        with session.begin_nested():
            assess_document_impacts(
                session,
                publication,
                organization_id=organization_id,
                analyzer=impact_analyzer,
                synthetic_factual_context=synthetic_factual_context,
                verified_requirement_context=verified_requirement_context,
            )
    except Exception as exc:
        persisted_publication = session.get(PublicationRow, publication_id)
        if persisted_publication is None:
            return []
        metadata = dict(persisted_publication.source_metadata)
        metadata["document_proposal_error"] = safe_processing_error(exc)
        persisted_publication.source_metadata = metadata
        session.flush()
        return []

    try:
        with session.begin_nested():
            proposals = create_document_proposals(
                session,
                publication,
                artifact_store,
                organization_id=organization_id,
            )
    except Exception as exc:
        persisted_publication = session.get(PublicationRow, publication_id)
        if persisted_publication is None:
            return []
        publication = persisted_publication
        metadata = dict(publication.source_metadata)
        metadata["document_proposal_error"] = safe_processing_error(exc)
        publication.source_metadata = metadata
        session.flush()
        return []

    # create_document_proposals persists document_impacts on the publication.
    # Reload that updated JSON before clearing a previous error, or this wrapper
    # would overwrite and discard the impact results it just produced.
    metadata = dict(publication.source_metadata)
    metadata.pop("document_proposal_error", None)
    publication.source_metadata = metadata
    return proposals


def decide_document_proposal(
    session: Session,
    proposal_id,
    *,
    accept: bool,
    decision_note: str | None = None,
    decided_by_user_id: UUID | None = None,
) -> ClinicDocumentVersionRow | None:
    proposal = session.get(DocumentChangeProposalRow, proposal_id)
    if proposal is None:
        raise LookupError("Предложение не найдено")
    if proposal.status != "pending":
        raise ProposalConflictError("Решение по предложению уже зарегистрировано")
    if not accept:
        proposal.status = "rejected"
        proposal.decided_at = datetime.now(UTC)
        proposal.decided_by_user_id = decided_by_user_id
        proposal.decision_note = decision_note
        session.flush()
        return None

    current = _current_version(session, proposal.document_id)
    if current is None or current.id != proposal.base_version_id:
        raise ProposalConflictError("Документ изменился после подготовки предложения")
    start = current.content.find(proposal.before_text)
    if start < 0:
        raise ProposalConflictError("Исходный фрагмент предложения больше не найден")
    updated = (
        current.content[:start]
        + proposal.proposed_text
        + current.content[start + len(proposal.before_text) :]
    )
    if updated == current.content:
        raise ProposalConflictError("Принятие предложения не меняет документ")
    if not proposal.prepared_docx_path or not proposal.prepared_docx_sha256:
        raise DocxError("Подготовленный DOCX отсутствует; предложение не утверждено")
    try:
        prepared_docx = Path(proposal.prepared_docx_path).read_bytes()
        validate_docx(prepared_docx)
    except (OSError, DocxError) as exc:
        raise DocxError(
            "Подготовленный DOCX недоступен или повреждён; версия не утверждена"
        ) from exc
    prepared_hash = hashlib.sha256(prepared_docx).hexdigest()
    if prepared_hash != proposal.prepared_docx_sha256:
        raise DocxError("SHA-256 подготовленного DOCX не совпадает; версия не утверждена")
    if extract_docx_text(prepared_docx) != updated:
        raise DocxError("Содержимое DOCX не совпадает с новой текстовой версией")
    version = _new_version(
        proposal.document_id,
        current.version_number + 1,
        updated,
        proposal.rationale,
        docx_path=proposal.prepared_docx_path,
        docx_sha256=prepared_hash,
    )
    session.add(version)
    additional_outputs = list(proposal.additional_outputs or [])
    source_document = session.get(ClinicDocumentRow, proposal.document_id)
    if source_document is None:
        raise ProposalConflictError("Исходный документ предложения не найден")
    for index, output in enumerate(additional_outputs, start=1):
        if not isinstance(output, dict) or output.get("operation_type") != "split_document":
            raise ProposalConflictError("Дополнительный результат предложения повреждён")
        docx_path = output.get("docx_path")
        expected_hash = output.get("docx_sha256")
        expected_content = output.get("content")
        if not all(isinstance(value, str) and value for value in (docx_path, expected_hash,
                expected_content)):
            raise DocxError("Комплект разделяемых DOCX неполон; версия не утверждена")
        try:
            additional_docx = Path(docx_path).read_bytes()
            validate_docx(additional_docx)
        except (OSError, DocxError) as exc:
            raise DocxError(
                "Дополнительный DOCX недоступен или повреждён; версия не утверждена"
            ) from exc
        if hashlib.sha256(additional_docx).hexdigest() != expected_hash:
            raise DocxError("SHA-256 дополнительного DOCX не совпадает; версия не утверждена")
        if extract_docx_text(additional_docx) != expected_content:
            raise DocxError("Содержимое дополнительного DOCX не совпадает; версия не утверждена")
        external_key = f"proposal-{proposal.id}-output-{index}"
        if session.scalar(
            select(ClinicDocumentRow.id).where(ClinicDocumentRow.external_key == external_key)
        ):
            raise ProposalConflictError("Выходной документ этого предложения уже создан")
        title = output.get("title")
        act_external_id = output.get("act_external_id")
        if not isinstance(title, str) or not title.strip() or not isinstance(act_external_id, str):
            raise ProposalConflictError("У выходного документа отсутствуют реквизиты")
        new_document = ClinicDocumentRow(
            id=uuid4(),
            organization_id=source_document.organization_id,
            external_key=external_key,
            title=title.strip(),
            document_kind="internal",
            source_url=output.get("source_url"),
            topic_tags=["personal_data"],
            regulatory_act_external_ids=[act_external_id],
            created_at=datetime.now(UTC),
        )
        session.add(new_document)
        additional_version = _new_version(
            new_document.id,
            1,
            expected_content,
            (
                f"Создан при утверждении предложения {proposal.id} по публикации "
                f"{proposal.publication_id}; отдельный документ из разделённого текста."
            ),
            docx_path=docx_path,
            docx_sha256=expected_hash,
        )
        additional_version.regulatory_analysis_result = {
            "status": "approved_split_output",
            "proposal_id": str(proposal.id),
            "publication_id": str(proposal.publication_id),
            "act_external_id": act_external_id,
            "source_fragment": output.get("source_fragment"),
            "location": output.get("location"),
            "rationale": output.get("rationale"),
            "normative_basis": output.get("normative_basis", []),
            "effective_on": output.get("effective_on"),
            "source_url": output.get("source_url"),
        }
        session.add(additional_version)
        output["approved_document_id"] = str(new_document.id)
        output["approved_version_id"] = str(additional_version.id)
    proposal.status = "accepted"
    proposal.additional_outputs = additional_outputs
    proposal.decided_at = datetime.now(UTC)
    proposal.decided_by_user_id = decided_by_user_id
    proposal.decision_note = decision_note
    session.flush()
    return version


def _current_version(session: Session, document_id) -> ClinicDocumentVersionRow | None:
    return session.scalar(
        select(ClinicDocumentVersionRow)
        .where(ClinicDocumentVersionRow.document_id == document_id)
        .order_by(ClinicDocumentVersionRow.version_number.desc())
        .limit(1)
    )


def _new_version(
    document_id,
    number: int,
    content: str,
    reason: str,
    *,
    docx_path: str | None = None,
    docx_sha256: str | None = None,
) -> ClinicDocumentVersionRow:
    return ClinicDocumentVersionRow(
        id=uuid4(),
        document_id=document_id,
        version_number=number,
        content=content,
        content_sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
        docx_path=docx_path,
        docx_sha256=docx_sha256,
        created_at=datetime.now(UTC),
        change_reason=reason,
    )
