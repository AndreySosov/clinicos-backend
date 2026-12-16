from __future__ import annotations

import json
import math
import re
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from regulations.domain import LegalAct, PublicationKind, SourceBatch, SourcePublication

BASE_URL = "http://publication.pravo.gov.ru"
RSS_URL = f"{BASE_URL}/api/rss?pageSize=200"  # Observed feed; not used for coverage claims.
ROBOTS_URL = f"{BASE_URL}/robots.txt"
SOURCE_NAME = "pravo_rss"  # Kept stable so existing source-scoped IDs remain deduplicated.
USER_AGENT = "ClinicOS-Regulations/0.1"
MOSCOW_TZ = timezone(timedelta(hours=3))
INITIAL_LOOKBACK_DAYS = 7
PAGE_SIZE = 200
MAX_PAGE_BYTES = 8 * 1024 * 1024
MAX_PDF_BYTES = 60 * 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 40

_STOP_WORDS = {
    "в",
    "во",
    "и",
    "из",
    "к",
    "на",
    "о",
    "об",
    "от",
    "по",
    "с",
    "со",
    "у",
    "для",
    "при",
    "внесении",
    "изменений",
    "утверждении",
    "признании",
    "утратившим",
    "утратившими",
    "силу",
    "некоторых",
    "акт",
    "акта",
    "актов",
    "постановление",
    "постановления",
    "правительство",
    "правительства",
    "российской",
    "федерации",
    "приказ",
    "приказа",
    "министерство",
    "министерства",
    "россии",
    "рф",
    "закон",
    "закона",
    "закону",
    "федеральный",
    "федерального",
    "федеральным",
    "федеральном",
    "граждан",
    "гражданин",
    "гражданина",
    "гражданам",
    "номер",
}
_EXPLICIT_NUMBER = re.compile(r"(?:№|\bN)\s*(\d{1,5})(?:-[А-ЯЁA-Z0-9]+)?", re.IGNORECASE)
_NORMATIVE_PREFIX = re.compile(
    r"^\s*(?:федеральный\s+закон|закон\s+рф|кодекс|приказ|постановление|"
    r"распоряжение|указ|санитарные\s+правила|санпин|сп\s+\d)",
    re.IGNORECASE,
)
_REGISTRATION_NOTICE = re.compile(
    r"\bзарегистрирован(?:а|о|ы)?\b", re.IGNORECASE
)
_ACT_HEADER = re.compile(
    r"^.*?\bот\s+\d{1,2}\.\d{1,2}\.\d{4}\b.*?"
    r"(?:№|\bN)\s*[а-яёa-z0-9][а-яёa-z0-9./–-]*",
    re.IGNORECASE | re.DOTALL,
)
_REGIONAL_JURISDICTION_TERMS = (
    "област",
    "краев",
    "края",
    "республик",
    "автономн",
    "города москвы",
    "санкт-петербург",
    "севастопол",
)
_AUTHORITY_WORDS = {
    "правительств",
    "министерств",
    "служб",
    "агентств",
}
_PROFILE_ISSUER_TERMS = (
    "министерств здравоохран",
    "минздрав",
    "росздравнадзор",
    "роспотребнадзор",
    "роскомнадзор",
    "роструд",
    "главный государственный санитарный врач",
)
_PROFILE_SUBJECT_TERMS = (
    "медицин",
    "здравоохран",
    "врач",
    "косметолог",
    "косметическ",
    "персональн данн",
    "санитар",
    "эпидемиолог",
    "лекарствен",
    "медицинск издел",
    "медицинск документац",
    "трудов",
    "охрана труд",
    "защите прав потребител",
    "реклам медицин",
    "пожарн безопасност",
    "лицензирован",
    "лицензион",
)
_CATEGORY_TERMS = {
    "medical_general": ("медицин", "здравоохран", "клиник"),
    "cosmetology": ("косметолог", "косметическ"),
    "personal_data": ("персональн данн", "персональн информац"),
    "sanitary": ("санитар", "эпидемиолог"),
    "medical_equipment_and_drugs": (
        "медицинск издел", "медицинск оборудован", "лекарствен", "фармацевт"
    ),
    "medical_documents": ("медицинск документац", "медицинск карт", "медицинск форм"),
    "employment": ("трудов", "охрана труд", "работник", "рабочем месте"),
    "advertising_and_consumer_protection": (
        "реклам", "защите прав потребител", "потребител", "платных услуг"
    ),
    "fire_safety": ("пожарн безопасност", "пожарн", "противопожар"),
    "business_general": ("лицензирован", "лицензион", "лицензи"),
}
_CLEARLY_UNRELATED_TERMS = (
    "содержания автомобильных дорог",
    "эксплуатации автомобильных дорог",
    "железнодорожного транспорта",
    "морских портов",
)
_INACTIVE_LEGAL_STATUSES = {"repealed", "expired", "not_in_force", "historical"}
_SUMMARY = re.compile(r"Показаны на странице:\s*с\s*(\d+)\s*по\s*(\d+)\s*из\s*(\d+)")
_EMPTY_ARCHIVE = re.compile(r"\bДокументы\s+не\s+найдены\b", re.IGNORECASE)


@dataclass(frozen=True)
class HttpResponse:
    body: bytes
    content_type: str
    final_url: str


Fetcher = Callable[[str, int], HttpResponse]


class SourceUnavailableError(RuntimeError):
    """The official portal could not be reached or returned an invalid response."""


class SourceFormatError(RuntimeError):
    """The official portal response no longer matches the supported format."""


@dataclass(frozen=True)
class _ArchiveItem:
    publication_id: str
    title: str
    page_url: str


@dataclass(frozen=True)
class _ArchivePage:
    items: tuple[_ArchiveItem, ...]
    first_index: int
    last_index: int
    total_count: int


class _ArchiveParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.text_parts: list[str] = []
        self.items: list[_ArchiveItem] = []
        self._active_id: str | None = None
        self._active_title: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag.lower() == "a" and "documents-item-name" in (attributes.get("class") or "").split():
            href = attributes.get("href")
            if href:
                self._active_id = _publication_id(urljoin(BASE_URL, href))
                self._active_title = []
        elif tag.lower() == "br" and self._active_id:
            self._active_title.append(" ")

    def handle_data(self, data: str) -> None:
        self.text_parts.append(data)
        if self._active_id:
            self._active_title.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._active_id:
            title = " ".join("".join(self._active_title).split())
            self.items.append(
                _ArchiveItem(
                    publication_id=self._active_id,
                    title=title,
                    page_url=f"{BASE_URL}/document/{self._active_id}",
                )
            )
            self._active_id = None
            self._active_title = []


class PravoPublicationSource:
    """Date-indexed official archive plus each candidate's portal-linked PDF original."""

    name = SOURCE_NAME

    def __init__(self, fetcher: Fetcher | None = None):
        self._fetcher = fetcher or _fetch_http
        self._robots: RobotFileParser | None = None

    def fetch_publications(
        self,
        since: date | None = None,
        *,
        from_date: date | None = None,
        through_date: date | None = None,
        watchlist: Sequence[LegalAct] = (),
        catalog_acts: Sequence[LegalAct] = (),
        known_external_ids: frozenset[str] = frozenset(),
    ) -> SourceBatch:
        today = datetime.now(UTC).astimezone(MOSCOW_TZ).date()
        start = from_date or (
            since - timedelta(days=1)
            if since is not None
            else today - timedelta(days=INITIAL_LOOKBACK_DAYS - 1)
        )
        end = through_date or today
        if start > end:
            raise ValueError(f"Monitoring start date {start} is after end date {end}")
        if end > today:
            raise ValueError(f"Monitoring end date {end} is in the future")

        publications: list[SourcePublication] = []
        processed_ids = set(known_external_ids)
        triage_counts: Counter[str] = Counter()
        triage_reasons: Counter[str] = Counter()
        coverage_through: date | None = None
        coverage_state = "source_reported_complete"
        coverage_messages = [
            "Пагинация сошлась с total, сообщённым порталом; независимая "
            "полнота источника не доказана.",
            "В базу и анализ передаются только публикации с явным медицинским "
            "или клиническим сигналом либо точной связью с каталогом актов; "
            "остальные остаются только в сводке триажа.",
        ]
        if since is None and from_date is None:
            coverage_messages.append(
                f"Начальный охват ограничен датой {start}; более ранняя история не загружена."
            )
        elif from_date is not None:
            coverage_messages.append(f"Выполнен явный исторический обход с {start} по {end}.")

        self._ensure_allowed(_listing_url(start, 1))
        current_date = start
        while current_date <= end:
            day_items, day_complete, diagnostic = self._fetch_day(current_date)
            candidates = []
            for item in day_items:
                if item.publication_id in processed_ids:
                    triage_counts["already_known"] += 1
                    continue
                triage_counts["listed_new"] += 1
                eligible_catalog = [
                    act
                    for act in catalog_acts
                    if act.legal_status not in _INACTIVE_LEGAL_STATUSES
                ]
                matching_watchlist = _candidate_acts(item.title, watchlist)
                matching_catalog = _candidate_acts(item.title, eligible_catalog)
                matching_acts = _unique_acts([*matching_watchlist, *matching_catalog])
                profile_categories = _profile_categories(item.title)
                admin_exclusion = _out_of_scope_health_admin_reason(item.title)
                regional_exclusion = _unspecified_regional_clinic_scope_reason(item.title)
                if matching_watchlist:
                    triage_status = "candidate"
                    reason = "watchlist_title_match"
                elif matching_catalog:
                    triage_status = "candidate"
                    reason = "catalog_title_match"
                elif admin_exclusion:
                    triage_status = "irrelevant"
                    reason = admin_exclusion
                elif regional_exclusion:
                    triage_status = "uncertain"
                    reason = regional_exclusion
                elif profile_categories and any(
                    category != "profile_issuer" for category in profile_categories
                ):
                    triage_status = "candidate"
                    reason = "profile_category_title_match:" + ",".join(profile_categories)
                elif profile_categories:
                    triage_status = "uncertain"
                    reason = "profile_issuer_without_clinic_topic"
                elif _is_clearly_unrelated(item.title):
                    triage_status = "irrelevant"
                    reason = "explicit_unrelated_domain_title_match"
                elif _is_normative_title(item.title):
                    triage_status = "uncertain"
                    reason = "normative_title_without_catalog_or_profile_match"
                else:
                    triage_status = "uncertain"
                    reason = "insufficient_metadata_for_classification"
                triage_counts[triage_status] += 1
                triage_reasons[reason] += 1
                candidate_reasons = _candidate_reasons(item.title, matching_acts)
                candidate_priority = (
                    "watchlist"
                    if matching_watchlist
                    else "catalog"
                    if matching_acts
                    else "profile_candidate"
                    if profile_categories
                    else "uncertain"
                )
                processed_ids.add(item.publication_id)
                if triage_status != "candidate":
                    continue
                candidates.append(
                    (
                        item,
                        matching_acts,
                        candidate_reasons,
                        triage_status,
                        reason,
                        candidate_priority,
                    )
                )

            for (
                item,
                matching_acts,
                candidate_reasons,
                triage_status,
                reason,
                candidate_priority,
            ) in candidates:
                document_fetched = True
                original_fetch_error = None
                if document_fetched:
                    try:
                        pdf_url, payload, content_type = self._fetch_original(item)
                        payload_kind = "official_document"
                    except Exception as exc:
                        # Preserve this archive item even when its full text is
                        # temporarily unavailable; never drop the rest of the day.
                        pdf_url = None
                        content_type = "application/json"
                        payload = _archive_listing_payload(item, current_date)
                        payload_kind = "official_archive_listing_record"
                        document_fetched = False
                        original_fetch_error = {
                            "code": type(exc).__name__,
                            "message": str(exc)[:500],
                        }
                else:
                    pdf_url = None
                    content_type = "application/json"
                    payload = _archive_listing_payload(item, current_date)
                    payload_kind = "official_archive_listing_record"
                publications.append(
                    SourcePublication(
                        source_name=self.name,
                        external_id=item.publication_id,
                        kind=_publication_kind(item.title),
                        source_url=item.page_url,
                        published_on=datetime.combine(current_date, datetime.min.time(), MOSCOW_TZ),
                        effective_on=None,
                        related_act_external_ids=(),
                        source_metadata={
                            "official_publication_id": item.publication_id,
                            "official_title": item.title,
                            "listing_url": _listing_url(current_date, 1),
                            "pdf_url": pdf_url,
                            "pdf_content_type": content_type,
                            "document_fetched": document_fetched,
                            "document_fetch_status": (
                                "failed" if original_fetch_error else "complete"
                            ) if triage_status != "irrelevant" else "not_required",
                            "document_fetch_error": original_fetch_error,
                            "source_payload_kind": payload_kind,
                            "retrieved_at": datetime.now(UTC).isoformat(),
                            "document_form": _document_form(item.title),
                            "triage_status": triage_status,
                            "classification_reason": reason,
                            "candidate_priority": candidate_priority,
                            "candidate_act_external_ids": [
                                act.external_id for act in matching_acts
                            ],
                            "prefilter_candidate_act_external_ids": [
                                act.external_id for act in matching_acts
                            ],
                            "candidate_reasons": candidate_reasons,
                            "prefilter_scope": "watchlist_catalog_categories_profile_title_triage",
                            "prefilter_complete": False,
                            "relation_state": (
                                "needs_review" if triage_status != "irrelevant" else "unlinked"
                            ),
                        },
                        payload=payload,
                    )
                )

            if not day_complete:
                coverage_state = "incomplete"
                coverage_messages.append(diagnostic)
                break

            # A current day is still changing. It is fetched for prompt discovery but
            # is not advanced as a closed coverage interval until a later run.
            if current_date < today or end < today:
                coverage_through = current_date
            current_date += timedelta(days=1)

        if coverage_through is None:
            coverage_state = "incomplete"
            coverage_messages.append("Не удалось подтвердить охват ни одного завершённого дня.")
        elif current_date <= end:
            coverage_state = "incomplete"
        elif end == today:
            coverage_messages.append(
                f"Текущая дата {today} просмотрена предварительно и будет повторно проверена."
            )
        if triage_counts:
            summary = {
                "triage": dict(triage_counts),
                "reasons": dict(triage_reasons.most_common(8)),
            }
            coverage_messages.append("Триаж: " + json.dumps(summary, ensure_ascii=False))
        return SourceBatch(
            publications=tuple(publications),
            coverage_start=start,
            coverage_through=coverage_through,
            coverage_state=coverage_state,
            coverage_message=" ".join(coverage_messages) or None,
        )

    def _fetch_day(self, day: date) -> tuple[list[_ArchiveItem], bool, str]:
        first_page = self._fetch_listing_page(day, 1)
        if first_page.total_count == 0:
            return [], True, ""
        expected_pages = max(1, math.ceil(first_page.total_count / PAGE_SIZE))
        pages = [first_page]
        for page_number in range(2, expected_pages + 1):
            pages.append(self._fetch_listing_page(day, page_number))

        all_items: list[_ArchiveItem] = []
        seen_ids: set[str] = set()
        expected_first = 1
        for page_number, page in enumerate(pages, start=1):
            if page.total_count != first_page.total_count:
                return all_items, False, f"Счётчик архива изменился во время обхода {day}."
            expected_last = min(expected_first + PAGE_SIZE - 1, page.total_count)
            expected_items = max(0, expected_last - expected_first + 1)
            page_ids = [item.publication_id for item in page.items]
            if (
                page.first_index != expected_first
                or page.last_index != expected_last
                or len(page.items) != expected_items
                or len(page_ids) != len(set(page_ids))
                or seen_ids.intersection(page_ids)
            ):
                return (
                    all_items + list(page.items),
                    False,
                    f"Неполная пагинация {day}, страница {page_number}: "
                    f"объявлено {page.total_count}, получено {len(all_items) + len(page.items)}.",
                )
            all_items.extend(page.items)
            seen_ids.update(page_ids)
            expected_first = expected_last + 1
        if len(all_items) != first_page.total_count:
            return (
                all_items,
                False,
                f"Неполный дневной охват {day}: объявлено {first_page.total_count}, "
                f"получено {len(all_items)}.",
            )
        return all_items, True, ""

    def _fetch_listing_page(self, day: date, page_number: int) -> _ArchivePage:
        url = _listing_url(day, page_number)
        self._ensure_allowed(url)
        response = self._get(url, MAX_PAGE_BYTES)
        if "html" not in response.content_type.lower():
            raise SourceFormatError(
                f"Official archive returned unexpected content type: {response.content_type}"
            )
        return _parse_archive_page(response.body)

    def _fetch_original(self, item: _ArchiveItem) -> tuple[str, bytes, str]:
        self._ensure_allowed(item.page_url)
        page = self._get(item.page_url, MAX_PAGE_BYTES)
        if "html" not in page.content_type.lower():
            raise SourceFormatError(
                f"Document page returned unexpected content type: {page.content_type}"
            )
        pdf_url = _pdf_url_from_page(item, page.body)
        self._ensure_allowed(pdf_url)
        pdf = self._get(pdf_url, MAX_PDF_BYTES)
        if not pdf.body.startswith(b"%PDF-"):
            raise SourceFormatError(
                f"Official file for {item.publication_id} is not a PDF (type {pdf.content_type})"
            )
        return pdf_url, pdf.body, pdf.content_type

    def _get(self, url: str, max_bytes: int) -> HttpResponse:
        _require_official_host(url)
        try:
            response = self._fetcher(url, max_bytes)
        except (OSError, TimeoutError, urllib.error.URLError) as exc:
            raise SourceUnavailableError(
                f"Official source request failed for {url}: {exc}"
            ) from exc
        _require_official_host(response.final_url)
        if not response.body:
            raise SourceFormatError(f"Official source returned an empty body for {url}")
        return response

    def _ensure_allowed(self, url: str) -> None:
        _require_official_host(url)
        if self._robots is None:
            try:
                response = self._fetcher(ROBOTS_URL, MAX_PAGE_BYTES)
            except (OSError, TimeoutError, urllib.error.URLError) as exc:
                raise SourceUnavailableError(f"Could not read official robots.txt: {exc}") from exc
            _require_official_host(response.final_url)
            try:
                lines = response.body.decode("utf-8-sig").splitlines()
            except UnicodeDecodeError as exc:
                raise SourceFormatError("robots.txt is not valid UTF-8") from exc
            parser = RobotFileParser(ROBOTS_URL)
            parser.parse(lines)
            self._robots = parser
        if not self._robots.can_fetch(USER_AGENT, url):
            raise SourceUnavailableError(f"robots.txt disallows access to {url}")


def _listing_url(day: date, page_number: int) -> str:
    query = urlencode(
        {
            "date": day.strftime("%d.%m.%Y"),
            "index": page_number,
            "pageSize": PAGE_SIZE,
            "periodType": "day",
        }
    )
    return f"{BASE_URL}/documents?{query}"


def _parse_archive_page(body: bytes) -> _ArchivePage:
    try:
        html_text = body.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SourceFormatError("Official archive page is not UTF-8") from exc
    parser = _ArchiveParser()
    try:
        parser.feed(html_text)
        parser.close()
    except (ValueError, AssertionError) as exc:
        raise SourceFormatError("Official archive page has malformed HTML") from exc
    visible_text = " ".join(" ".join(parser.text_parts).split())
    match = _SUMMARY.search(visible_text)
    if not match:
        if not parser.items and _EMPTY_ARCHIVE.search(visible_text):
            return _ArchivePage((), 0, 0, 0)
        raise SourceFormatError("Official archive page has no pagination total")
    first_index, last_index, total_count = (int(value) for value in match.groups())
    if total_count == 0:
        return _ArchivePage((), first_index, last_index, total_count)
    if first_index < 1 or last_index < first_index or last_index > total_count:
        raise SourceFormatError("Official archive page has invalid pagination bounds")
    if not parser.items or any(not item.title for item in parser.items):
        raise SourceFormatError("Official archive page has an item without a title")
    return _ArchivePage(tuple(parser.items), first_index, last_index, total_count)


def _fetch_http(url: str, max_bytes: int) -> HttpResponse:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            content_length = response.headers.get("Content-Length")
            if content_length and int(content_length) > max_bytes:
                raise SourceFormatError(f"Response exceeds the {max_bytes}-byte limit: {url}")
            body = response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise SourceFormatError(f"Response exceeds the {max_bytes}-byte limit: {url}")
            content_type = response.headers.get_content_type()
            return HttpResponse(body, content_type, response.geturl())
    except urllib.error.HTTPError as exc:
        raise SourceUnavailableError(f"Official source returned HTTP {exc.code} for {url}") from exc


def _require_official_host(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or parts.hostname != "publication.pravo.gov.ru":
        raise SourceFormatError(f"Refusing non-official or unsupported URL: {url}")


def _publication_id(page_url: str) -> str:
    _require_official_host(page_url)
    parts = urlsplit(page_url)
    match = re.fullmatch(r"/document/(\d{8,30})", parts.path, re.IGNORECASE)
    if not match:
        raise SourceFormatError(f"Official item has an unsupported document URL: {page_url}")
    return match.group(1)


def _candidate_acts(title: str, watchlist: Sequence[LegalAct]) -> list[LegalAct]:
    # Portal titles can append a registration number that is unrelated to the
    # publication's own act number. A bare number is also not a legal relation:
    # numbers such as 736 repeat across authorities and subjects.
    title_scope = _candidate_title_scope(title)
    title_words = _words(title_scope)
    title_numbers = {match.group(1) for match in _EXPLICIT_NUMBER.finditer(title_scope)}
    title_authority = _authority_tokens(title_scope)
    title_categories = set(_profile_categories(title_scope)) - {
        "profile_issuer",
        "profile_subject",
    }
    candidates = []
    for act in watchlist:
        act_words = _words(act.title)
        overlap_denominator = min(len(act_words), len(title_words))
        shared = act_words & title_words
        topical_match = len(shared) >= 3 and (
            overlap_denominator >= 3 and len(shared) / overlap_denominator >= 0.60
        )
        category_and_topic = bool(title_categories.intersection(act.categories)) and len(
            shared
        ) >= 2
        act_numbers = _act_numbers(act)
        number_and_authority = bool(act_numbers & title_numbers) and bool(
            _authority_tokens(act.title) & title_authority
        )
        if topical_match or number_and_authority or category_and_topic:
            candidates.append(act)
    return candidates


def _unique_acts(acts: Sequence[LegalAct]) -> list[LegalAct]:
    by_id: dict[str, LegalAct] = {}
    for act in acts:
        by_id.setdefault(act.external_id, act)
    return list(by_id.values())


def _is_profile_normative_candidate(title: str) -> bool:
    return bool(_is_normative_title(title) and _profile_categories(title))


def _is_normative_title(title: str) -> bool:
    title_scope = _candidate_title_scope(title)
    normalized = title_scope.lower().replace("ё", "е")
    return bool(_NORMATIVE_PREFIX.search(normalized))


def _profile_categories(title: str) -> tuple[str, ...]:
    title_scope = _candidate_title_scope(title)
    normalized = title_scope.lower().replace("ё", "е")
    subject_scope = _ACT_HEADER.sub("", title_scope, count=1)
    subject = subject_scope.lower().replace("ё", "е")
    matched = []
    if any(term in normalized for term in _PROFILE_ISSUER_TERMS):
        matched.append("profile_issuer")
    for category, terms in _CATEGORY_TERMS.items():
        if any(term in subject for term in terms):
            matched.append(category)
    if any(term in subject for term in _PROFILE_SUBJECT_TERMS):
        matched.append("profile_subject")
    return tuple(dict.fromkeys(matched))


def _out_of_scope_health_admin_reason(title: str) -> str | None:
    normalized = _candidate_title_scope(title).lower().replace("ё", "е")
    has_oms_fund = (
        all(
            stem in normalized
            for stem in (
                "территориальн",
                "фонд",
                "обязательн",
                "медицинск",
                "страхован",
            )
        )
    )
    if has_oms_fund and any(
        phrase in normalized
        for phrase in (
            "бюджетной классификац",
            "оплате труда работников",
            "оплаты труда работников",
        )
    ):
        return "territorial_oms_fund_budget_or_payroll"
    if (
        "государственн" in normalized
        and "нужд" in normalized
        and any(term in normalized for term in ("закуп", "централизац"))
        and (
            "лекарственн" in normalized
            or ("медицинск" in normalized and "издел" in normalized)
        )
    ):
        return "state_medical_procurement"
    if all(
        stem in normalized
        for stem in ("государственн", "программ", "развитие", "здравоохран")
    ):
        return "regional_health_program_administration"
    if (
        "расходн" in normalized
        and "обязательств" in normalized
        and "соглашен" in normalized
        and "здравоохран" in normalized
    ):
        return "regional_health_program_financing"
    return None


def _unspecified_regional_clinic_scope_reason(title: str) -> str | None:
    if not _profile_categories(title):
        return None
    title_scope = _candidate_title_scope(title)
    header_match = _ACT_HEADER.match(title_scope)
    if header_match is None:
        return None
    normalized_header = header_match.group().lower().replace("ё", "е")
    if any(term in normalized_header for term in _REGIONAL_JURISDICTION_TERMS):
        return "regional_clinic_scope_not_configured"
    return None


def _is_clearly_unrelated(title: str) -> bool:
    normalized = _candidate_title_scope(title).lower().replace("ё", "е")
    has_clinic_signal = bool(_profile_categories(normalized))
    return not has_clinic_signal and any(
        term in normalized for term in _CLEARLY_UNRELATED_TERMS
    )


def _archive_listing_payload(item: _ArchiveItem, published_on: date) -> bytes:
    return json.dumps(
        {
            "official_publication_id": item.publication_id,
            "official_title": item.title,
            "page_url": item.page_url,
            "published_on": published_on.isoformat(),
            "record_type": "official_archive_listing_entry",
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _candidate_reasons(title: str, acts: Sequence[LegalAct]) -> dict[str, list[str]]:
    title_scope = _candidate_title_scope(title)
    title_numbers = {match.group(1) for match in _EXPLICIT_NUMBER.finditer(title_scope)}
    title_words = _words(title_scope)
    title_authority = _authority_tokens(title_scope)
    title_categories = set(_profile_categories(title_scope)) - {
        "profile_issuer",
        "profile_subject",
    }
    reasons: dict[str, list[str]] = {}
    for act in acts:
        act_numbers = _act_numbers(act)
        shared_topics = _words(act.title) & title_words
        matches: list[str] = []
        if act_numbers & title_numbers:
            matches.append("act_number_in_title")
        if title_authority & _authority_tokens(act.title):
            matches.append("issuing_authority_in_title")
        shared_categories = title_categories.intersection(act.categories)
        if shared_categories:
            matches.append("shared_catalog_categories:" + ",".join(sorted(shared_categories)))
        if len(shared_topics) >= 2:
            matches.append("shared_topic_terms:" + ",".join(sorted(shared_topics)))
        reasons[act.external_id] = matches
    return reasons


def _act_numbers(act: LegalAct) -> set[str]:
    numbers = {match.group(1) for match in _EXPLICIT_NUMBER.finditer(act.title)}
    if act.number:
        match = re.search(r"\d{1,5}", act.number)
        if match:
            numbers.add(match.group())
    if act.external_id.isdigit() and len(act.external_id) <= 5:
        numbers.add(act.external_id)
    return numbers


def _candidate_title_scope(title: str) -> str:
    """Exclude portal registration metadata from title matching and diagnostics."""
    return _REGISTRATION_NOTICE.split(title, maxsplit=1)[0]


def _authority_tokens(text: str) -> set[str]:
    return {
        token
        for token in _words(text)
        if any(token.startswith(stem) for stem in _AUTHORITY_WORDS)
    }


def _words(text: str) -> set[str]:
    return {
        word
        for word in re.findall(r"[а-яёa-z0-9]+", text.lower().replace("ё", "е"))
        if len(word) >= 3 and word not in _STOP_WORDS
    }


def _publication_kind(title: str) -> PublicationKind:
    normalized = title.lower().replace("ё", "е")
    if "о внесении изменений" in normalized:
        return PublicationKind.AMENDMENT
    return PublicationKind.OTHER


def _document_form(title: str) -> str:
    normalized = title.lower().replace("ё", "е")
    if "признании утратившим силу" in normalized or "признать утратившим силу" in normalized:
        return "repeal_act"
    if "о внесении изменений" in normalized:
        return "amendment_act"
    if "об утверждении" in normalized:
        return "new_normative_act"
    return "normative_act"


class _HrefParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        href = dict(attrs).get("href")
        if href:
            self.hrefs.append(href)


def _pdf_url_from_page(item: _ArchiveItem, body: bytes) -> str:
    try:
        html_text = body.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SourceFormatError(f"Document page for {item.publication_id} is not UTF-8") from exc
    parser = _HrefParser()
    parser.feed(html_text)
    for href in parser.hrefs:
        url = urljoin(item.page_url, href)
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        if (
            parts.hostname == "publication.pravo.gov.ru"
            and parts.path == "/file/pdf"
            and query.get("eoNumber") == [item.publication_id]
        ):
            return url
    raise SourceFormatError(
        f"Document page for {item.publication_id} has no expected official PDF link"
    )
