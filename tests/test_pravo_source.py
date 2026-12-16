from __future__ import annotations

import hashlib
import tempfile
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import select

from regulations.application import check_source, create_watch
from regulations.domain import CheckStatus, LegalAct
from regulations.infrastructure.document_processing import (
    PdfText,
    process_candidate_document,
)
from regulations.infrastructure.models import PublicationRow, SourceCheckRow
from regulations.infrastructure.source_pravo import (
    BASE_URL,
    PAGE_SIZE,
    ROBOTS_URL,
    RSS_URL,
    HttpResponse,
    PravoPublicationSource,
    _ArchiveItem,
    _candidate_acts,
    _parse_archive_page,
)

FIXTURES = Path(__file__).parent / "fixtures" / "legal_source"
CASE_659_ID = "0001202606010083"
CASE_736_ID = "0001202305120025"
CASE_DATE = date(2026, 6, 1)
CASE_PDF_HASH = "7af320a12723f96f934dfcd231e3971d80560adeeb385db058255fb1712497c2"


@pytest.fixture
def tmp_path():
    with tempfile.TemporaryDirectory(prefix="clinicos-pytest-pravo-") as temp_dir:
        yield Path(temp_dir)


def _saved_response(url: str, max_bytes: int) -> HttpResponse:
    if url == ROBOTS_URL:
        path = FIXTURES / "robots.txt"
        content_type = "text/plain"
    elif urlsplit(url).path == "/documents":
        query = parse_qs(urlsplit(url).query)
        assert query.get("date") == ["01.06.2026"]
        page = int(query["index"][0])
        path = FIXTURES / f"archive_2026-06-01_page_{page}.html"
        content_type = "text/html"
    elif url == f"{BASE_URL}/document/{CASE_659_ID}":
        path = FIXTURES / f"{CASE_659_ID}.html"
        content_type = "text/html"
    elif url == f"{BASE_URL}/file/pdf?eoNumber={CASE_659_ID}":
        path = FIXTURES / f"{CASE_659_ID}.pdf"
        content_type = "application/octet-stream"
    else:
        raise AssertionError(f"Unexpected source request: {url}")
    body = path.read_bytes()
    assert len(body) <= max_bytes
    return HttpResponse(body, content_type, url)


def _act_736() -> LegalAct:
    return LegalAct(
        external_id=CASE_736_ID,
        title=(
            "Постановление Правительства Российской Федерации от 11.05.2023 № 736 "
            "Об утверждении Правил предоставления медицинскими организациями "
            "платных медицинских услуг и признании утратившими силу некоторых актов"
        ),
    )


def _watch_act(repository, act: LegalAct) -> None:
    repository.add_act(act.external_id, act.title)
    stored_act = repository.find_act_by_external_id(act.external_id)
    create_watch(repository, stored_act.id)


def _case_659_item() -> _ArchiveItem:
    return _ArchiveItem(
        publication_id=CASE_659_ID,
        title=(
            "Постановление Правительства Российской Федерации от 30.05.2026 № 659 "
            "Об утверждении Правил предоставления медицинскими организациями "
            "платных медицинских услуг"
        ),
        page_url=f"{BASE_URL}/document/{CASE_659_ID}",
    )


def _limit_to_case_659(source: PravoPublicationSource, observed_dates=None) -> None:
    def fetch_day(day: date):
        if observed_dates is not None:
            observed_dates.append(day)
        return ([_case_659_item()] if day == CASE_DATE else []), True, ""

    source._fetch_day = fetch_day


def _monitor_item(publication_id: str, title: str) -> _ArchiveItem:
    return _ArchiveItem(
        publication_id=publication_id,
        title=title,
        page_url=f"{BASE_URL}/document/{publication_id}",
    )


def _monitor_source(monkeypatch, items: list[_ArchiveItem], fetched: list[str]):
    source = PravoPublicationSource(fetcher=_saved_response)
    source._fetch_day = lambda day: (list(items), True, "")

    def fetch_original(item: _ArchiveItem):
        fetched.append(item.publication_id)
        return (
            f"{BASE_URL}/file/pdf?eoNumber={item.publication_id}",
            b"%PDF-1.4 local monitoring fixture",
            "application/pdf",
        )

    source._fetch_original = fetch_original
    return source


def _add_catalog_act(
    repository, external_id: str, title: str, *, watched: bool = False
) -> LegalAct:
    repository.add_act(external_id, title)
    act = repository.find_act_by_external_id(external_id)
    if watched:
        create_watch(repository, act.id)
    return act


def test_new_publication_detects_old_act_by_title_and_requires_review(runtime):
    session, repository, artifact_store = runtime
    _watch_act(repository, _act_736())
    calls: list[str] = []

    def fetcher(url: str, limit: int) -> HttpResponse:
        calls.append(url)
        return _saved_response(url, limit)

    source = PravoPublicationSource(fetcher=fetcher)
    _limit_to_case_659(source)
    result = check_source(
        repository,
        source,
        artifact_store,
        from_date=CASE_DATE,
        through_date=CASE_DATE,
    )
    session.commit()

    publication = session.scalar(select(PublicationRow))
    original = Path(publication.artifact_path).read_bytes()
    assert result.status == CheckStatus.PUBLICATIONS_FOUND
    assert result.coverage_state == "source_reported_complete"
    assert result.coverage_start == result.coverage_through == CASE_DATE
    assert publication.external_id == CASE_659_ID
    assert publication.external_id != CASE_736_ID
    assert publication.published_on.date() == CASE_DATE
    assert publication.link_state == "needs_review"
    assert publication.processing_state == "needs_review"
    assert publication.source_metadata["candidate_act_external_ids"] == [CASE_736_ID]
    assert publication.source_metadata["relation_state"] == "needs_review"
    assert publication.artifact_sha256 == hashlib.sha256(original).hexdigest() == CASE_PDF_HASH
    listing_requests = [url for url in calls if urlsplit(url).path == "/documents"]
    assert listing_requests == []
    assert calls.count(RSS_URL) == 0
    assert calls[-2:] == [
        f"{BASE_URL}/document/{CASE_659_ID}",
        f"{BASE_URL}/file/pdf?eoNumber={CASE_659_ID}",
    ]


def test_scanned_candidate_extracts_old_act_citation_and_saves_review_analysis(runtime):
    session, repository, artifact_store = runtime
    _watch_act(repository, _act_736())
    source_text = (
        "ИЗМЕНЕНИЯ, которые вносятся в постановление Правительства РФ "
        "от 11 мая 2023 г. № 736. Признать утратившим силу пункт 3."
    )
    seen: dict[str, object] = {}

    def extractor(path: Path) -> PdfText:
        assert path.read_bytes().startswith(b"%PDF-")
        return PdfText("ocr_completed", "tesseract", (source_text,))

    def analyzer(**kwargs):
        seen.update(kwargs)
        return {
            "affected_act_external_id": CASE_736_ID,
            "affected_act_title": _act_736().title,
            "change_nature": "amendment",
            "summary": "Отменяется пункт 3 постановления № 736.",
            "source_quotes": [
                {
                    "quote": "от 11 мая 2023 г. № 736. Признать утратившим силу пункт 3.",
                    "page": 1,
                    "publication_url": f"{BASE_URL}/document/{CASE_659_ID}",
                }
            ],
            "status": "needs_review",
        }

    def candidate_processor(**kwargs):
        return process_candidate_document(
            **kwargs,
            text_extractor=extractor,
            change_analyzer=analyzer,
        )

    source = PravoPublicationSource(fetcher=_saved_response)
    _limit_to_case_659(source)
    result = check_source(
        repository,
        source,
        artifact_store,
        from_date=CASE_DATE,
        through_date=CASE_DATE,
        candidate_processor=candidate_processor,
    )
    session.commit()
    publication = session.scalar(select(PublicationRow))

    assert result.publication_count == 1
    assert publication.external_id == CASE_659_ID
    assert publication.link_state == "needs_review"
    assert publication.processing_state == "needs_review"
    assert publication.source_metadata["text_extraction"]["status"] == "ocr_completed"
    assert publication.source_metadata["candidate_act_external_ids"] == [CASE_736_ID]
    assert publication.source_metadata["detected_act_mentions"][0]["page"] == 1
    assert publication.source_metadata["change_analysis"]["change_nature"] == "amendment"
    assert publication.source_metadata["change_analysis"]["status"] == "needs_review"
    assert seen["publication_id"] == CASE_659_ID
    assert seen["candidate_acts"] == [
        {
            "external_id": CASE_736_ID,
            "title": _act_736().title,
            "number": "",
            "act_type": "",
            "adopted_on": "",
            "issuing_authority": "",
        }
    ]


def test_unavailable_ocr_is_saved_as_failure_not_no_changes(runtime):
    session, repository, artifact_store = runtime
    _watch_act(repository, _act_736())

    def candidate_processor(**kwargs):
        return process_candidate_document(
            **kwargs,
            text_extractor=lambda path: PdfText(
                "ocr_unavailable", None, error="Tesseract is not installed"
            ),
            change_analyzer=lambda **values: None,
        )

    source = PravoPublicationSource(fetcher=_saved_response)
    _limit_to_case_659(source)
    result = check_source(
        repository,
        source,
        artifact_store,
        from_date=CASE_DATE,
        through_date=CASE_DATE,
        candidate_processor=candidate_processor,
    )
    session.commit()
    publication = session.scalar(select(PublicationRow))

    assert result.status == CheckStatus.PUBLICATIONS_FOUND
    assert publication.link_state == "needs_review"
    assert publication.processing_state == "ocr_unavailable"
    assert publication.source_metadata["text_extraction"]["status"] == "ocr_unavailable"
    assert publication.source_metadata["analysis_status"] == "not_run"
    assert publication.source_metadata["analysis_error"]["message"] == "Tesseract is not installed"


def test_archive_pagination_reconciles_source_total(runtime):
    del runtime
    pages = [
        _parse_archive_page((FIXTURES / f"archive_2026-06-01_page_{page}.html").read_bytes())
        for page in range(1, 5)
    ]
    assert [len(page.items) for page in pages] == [200, 200, 200, 150]
    assert [page.total_count for page in pages] == [750, 750, 750, 750]
    all_ids = [item.publication_id for page in pages for item in page.items]
    assert len(set(all_ids)) == 750
    assert CASE_659_ID in all_ids
    assert PAGE_SIZE == 200


def test_official_empty_archive_day_is_a_complete_zero_result():
    empty_day = (FIXTURES / "archive_empty_day.html").read_bytes()
    robots = (FIXTURES / "robots.txt").read_bytes()
    requested_listing = []

    def empty_day_response(url: str, limit: int) -> HttpResponse:
        parts = urlsplit(url)
        if url == ROBOTS_URL:
            body, content_type = robots, "text/plain"
        elif parts.path == "/documents":
            query = parse_qs(parts.query)
            assert query.get("date") == ["07.06.2026"]
            requested_listing.append(url)
            body, content_type = empty_day, "text/html"
        else:
            raise AssertionError(f"Unexpected source request: {url}")
        assert len(body) <= limit
        return HttpResponse(body, content_type, url)

    batch = PravoPublicationSource(fetcher=empty_day_response).fetch_publications(
        from_date=date(2026, 6, 7),
        through_date=date(2026, 6, 7),
    )

    assert len(requested_listing) == 1
    assert batch.publications == ()
    assert batch.coverage_state == "source_reported_complete"
    assert batch.coverage_start == date(2026, 6, 7)
    assert batch.coverage_through == date(2026, 6, 7)


def test_backfill_replays_overlap_after_missed_runs_without_duplicates(runtime):
    session, repository, artifact_store = runtime
    _watch_act(repository, _act_736())
    calls: list[str] = []

    def multi_day_response(url: str, limit: int) -> HttpResponse:
        calls.append(url)
        parts = urlsplit(url)
        if parts.path == "/documents":
            query = parse_qs(parts.query)
            page = int(query["index"][0])
            fixture = FIXTURES / f"archive_2026-06-01_page_{page}.html"
            body = fixture.read_bytes()
            assert len(body) <= limit
            return HttpResponse(body, "text/html", url)
        return _saved_response(url, limit)

    source = PravoPublicationSource(fetcher=multi_day_response)
    observed_dates: list[date] = []
    _limit_to_case_659(source, observed_dates)
    first = check_source(
        repository,
        source,
        artifact_store,
        from_date=CASE_DATE,
        through_date=CASE_DATE,
    )
    session.commit()
    assert first.coverage_through == CASE_DATE
    assert session.scalar(select(PublicationRow.external_id)) == CASE_659_ID

    # Simulate missed scheduled runs: the next invocation catches up to June 4.
    second = check_source(repository, source, artifact_store, through_date=date(2026, 6, 4))
    session.commit()

    assert second.status == CheckStatus.CHECKED_NO_CHANGES
    assert second.coverage_start == date(2026, 5, 31)  # one-day overlap
    assert second.coverage_through == date(2026, 6, 4)
    assert len(list(session.scalars(select(PublicationRow.id)))) == 1
    assert observed_dates == [
        CASE_DATE,
        date(2026, 5, 31),
        date(2026, 6, 1),
        date(2026, 6, 2),
        date(2026, 6, 3),
        date(2026, 6, 4),
    ]


def test_rss_is_not_a_coverage_dependency(runtime):
    session, repository, artifact_store = runtime
    _watch_act(repository, _act_736())
    calls: list[str] = []

    def archive_only(url: str, limit: int) -> HttpResponse:
        calls.append(url)
        if url == RSS_URL:
            raise OSError("RSS unavailable")
        return _saved_response(url, limit)

    source = PravoPublicationSource(fetcher=archive_only)
    _limit_to_case_659(source)
    result = check_source(
        repository,
        source,
        artifact_store,
        from_date=CASE_DATE,
        through_date=CASE_DATE,
    )
    session.commit()
    assert result.status == CheckStatus.PUBLICATIONS_FOUND
    assert result.coverage_state == "source_reported_complete"
    assert RSS_URL not in calls


def test_unavailable_archive_is_a_recorded_failure(runtime):
    session, repository, artifact_store = runtime
    _watch_act(repository, _act_736())

    def unavailable(url: str, limit: int) -> HttpResponse:
        if url == ROBOTS_URL:
            return _saved_response(url, limit)
        raise OSError("archive unavailable")

    result = check_source(
        repository,
        PravoPublicationSource(fetcher=unavailable),
        artifact_store,
        from_date=CASE_DATE,
        through_date=CASE_DATE,
    )
    session.commit()
    check = session.get(SourceCheckRow, result.id)
    assert result.status == CheckStatus.FAILED
    assert check.status == "failed"
    assert check.coverage_state == "unavailable"


def test_incomplete_pagination_is_visible_and_does_not_advance_cursor(runtime):
    session, repository, artifact_store = runtime
    _watch_act(repository, _act_736())

    def repeated_first_page(url: str, limit: int) -> HttpResponse:
        if url == ROBOTS_URL:
            return _saved_response(url, limit)
        if urlsplit(url).path == "/documents":
            body = (FIXTURES / "archive_2026-06-01_page_1.html").read_bytes()
            return HttpResponse(body, "text/html", url)
        return _saved_response(url, limit)

    source = PravoPublicationSource(fetcher=repeated_first_page)
    source._fetch_day = lambda day: (
        [_case_659_item()],
        False,
        "Неполная пагинация 2026-06-01, страница 2: объявлено 750, получено 200.",
    )
    result = check_source(
        repository,
        source,
        artifact_store,
        from_date=CASE_DATE,
        through_date=CASE_DATE,
    )
    session.commit()

    check = session.get(SourceCheckRow, result.id)
    assert result.status == CheckStatus.INCOMPLETE_COVERAGE
    assert result.publication_count == 1
    assert result.coverage_state == "incomplete"
    assert result.coverage_through is None
    assert "Неполная пагинация" in result.coverage_message
    assert repository.last_coverage_through("pravo_rss") is None
    assert check.status == "incomplete_coverage"


def test_monitoring_scenario_1_watchlisted_act_change_is_processed(runtime, monkeypatch):
    session, repository, artifact_store = runtime
    act = _add_catalog_act(
        repository,
        "2020-01-01-42",
        "Приказ Министерства здравоохранения Российской Федерации № 42 "
        "Об утверждении Порядка оказания медицинской помощи при терапии",
        watched=True,
    )
    item = _monitor_item(
        "0001202606010011",
        "Приказ Министерства здравоохранения Российской Федерации от 01.02.2026 "
        "№ 99н О внесении изменений в приказ от 01.01.2020 № 42 Об утверждении "
        "Порядка оказания медицинской помощи при терапии",
    )
    fetched: list[str] = []
    source = _monitor_source(monkeypatch, [item], fetched)
    result = check_source(
        repository, source, artifact_store, from_date=CASE_DATE, through_date=CASE_DATE
    )
    session.commit()
    publication = session.scalar(select(PublicationRow))

    assert result.publication_count == 1
    assert fetched == [item.publication_id]
    assert publication.source_metadata["triage_status"] == "candidate"
    assert publication.source_metadata["candidate_priority"] == "watchlist"
    assert publication.source_metadata["candidate_act_external_ids"] == [act.external_id]


def test_monitoring_scenario_2_catalog_act_outside_watchlist_is_processed(runtime, monkeypatch):
    session, repository, artifact_store = runtime
    act = _add_catalog_act(
        repository,
        "2020-01-01-42",
        "Приказ Министерства здравоохранения Российской Федерации № 42 "
        "Об утверждении Порядка оказания медицинской помощи при терапии",
    )
    item = _monitor_item(
        "0001202606010012",
        "Приказ Министерства здравоохранения Российской Федерации от 01.02.2026 "
        "№ 99н О внесении изменений в приказ от 01.01.2020 № 42 Об утверждении "
        "Порядка оказания медицинской помощи при терапии",
    )
    fetched: list[str] = []
    source = _monitor_source(monkeypatch, [item], fetched)
    result = check_source(
        repository, source, artifact_store, from_date=CASE_DATE, through_date=CASE_DATE
    )
    session.commit()
    publication = session.scalar(select(PublicationRow))

    assert result.publication_count == 1
    assert fetched == [item.publication_id]
    assert publication.source_metadata["candidate_priority"] == "catalog"
    assert publication.source_metadata["candidate_act_external_ids"] == [act.external_id]


def test_monitoring_scenario_3_one_publication_matches_multiple_acts(runtime, monkeypatch):
    session, repository, artifact_store = runtime
    first = _add_catalog_act(
        repository,
        "2020-01-01-42",
        "Приказ Министерства здравоохранения Российской Федерации № 42 "
        "Об утверждении Порядка оказания медицинской помощи при терапии",
    )
    second = _add_catalog_act(
        repository,
        "2021-02-02-55",
        "Приказ Министерства здравоохранения Российской Федерации № 55 "
        "Об утверждении Порядка ведения медицинской документации лаборатории",
    )
    item = _monitor_item(
        "0001202606010013",
        "Приказ Министерства здравоохранения Российской Федерации № 100н "
        "О внесении изменений в приказ № 42 Об утверждении Порядка оказания "
        "медицинской помощи при терапии и приказ № 55 Об утверждении Порядка "
        "ведения медицинской документации лаборатории",
    )
    fetched: list[str] = []
    result = check_source(
        repository,
        _monitor_source(monkeypatch, [item], fetched),
        artifact_store,
        from_date=CASE_DATE,
        through_date=CASE_DATE,
    )
    session.commit()
    publication = session.scalar(select(PublicationRow))

    assert result.publication_count == 1
    assert fetched == [item.publication_id]
    assert set(publication.source_metadata["candidate_act_external_ids"]) == {
        first.external_id,
        second.external_id,
    }
    assert publication.link_state == "needs_review"


def test_monitoring_scenario_4_new_minzdrav_order_is_candidate_without_catalog_entry(
    runtime, monkeypatch
):
    session, repository, artifact_store = runtime
    item = _monitor_item(
        "0001202606010014",
        "Приказ Минздрава России от 01.06.2026 № 100н Об утверждении нового "
        "Порядка дистанционного наблюдения за врачами",
    )
    fetched: list[str] = []
    result = check_source(
        repository,
        _monitor_source(monkeypatch, [item], fetched),
        artifact_store,
        from_date=CASE_DATE,
        through_date=CASE_DATE,
    )
    session.commit()
    publication = session.scalar(select(PublicationRow))

    assert result.publication_count == 1
    assert fetched == [item.publication_id]
    assert publication.source_metadata["triage_status"] == "candidate"
    assert publication.source_metadata["classification_reason"].startswith(
        "profile_category_title_match:"
    )
    assert publication.link_state == "needs_review"
    assert publication.source_metadata["analysis_status"] == "not_configured"


@pytest.mark.parametrize(
    "title",
    [
        (
            "Приказ Министерства финансов и бюджетного контроля Курской области "
            "от 23.11.2026 № 100н О внесении изменений в коды бюджетной "
            "классификации областного бюджета и бюджета территориального фонда "
            "обязательного медицинского страхования Курской области"
        ),
        (
            "Постановление Правительства Удмуртской Республики от 10.11.2026 "
            "№ 736 Об утверждении Положения об оплате труда работников "
            "Территориального фонда обязательного медицинского страхования "
            "Удмуртской Республики"
        ),
        (
            "Постановление Правительства Российской Федерации от 12.06.2026 "
            "№ 736 О централизации закупок лекарственных препаратов и "
            "медицинских изделий для обеспечения государственных нужд"
        ),
        (
            "Постановление Правительства Архангельской области от 30.09.2026 "
            "№ 736-пп О внесении изменений в паспорт государственной программы "
            "Архангельской области Развитие здравоохранения"
        ),
        (
            "Приказ Министерства здравоохранения Мурманской области от "
            "25.11.2026 № 613 О внесении изменения в приказ от 30.12.2025 № 736"
        ),
        (
            "Приказ Министерства здравоохранения Республики Алтай от 25.08.2026 "
            "№ П-02-01/194 Об утверждении правил предоставления медицинскими "
            "организациями платных медицинских услуг"
        ),
        (
            "Приказ Министерства здравоохранения Калужской области от 14.08.2026 "
            "№ 987 О порядке расходования средств от платных услуг и формирования цен"
        ),
        (
            "Приказ Министерства здравоохранения Свердловской области от "
            "10.09.2026 № 1277-п О реализации правил предоставления платных "
            "медицинских услуг"
        ),
    ],
)
def test_health_fund_finance_and_state_program_titles_are_not_clinic_candidates(
    runtime, monkeypatch, title
):
    session, repository, artifact_store = runtime
    item = _monitor_item("0001202606010018", title)
    fetched: list[str] = []

    result = check_source(
        repository,
        _monitor_source(monkeypatch, [item], fetched),
        artifact_store,
        from_date=CASE_DATE,
        through_date=CASE_DATE,
    )
    session.commit()

    assert result.publication_count == 0
    assert fetched == []
    assert session.scalar(select(PublicationRow)) is None


def test_regional_publication_is_candidate_when_explicitly_watchlisted(runtime, monkeypatch):
    session, repository, artifact_store = runtime
    title = (
        "Приказ Министерства здравоохранения Свердловской области от "
        "10.09.2026 № 1277-п О реализации правил предоставления платных "
        "медицинских услуг"
    )
    _add_catalog_act(repository, "regional-paid-services-2010", title, watched=True)
    item = _monitor_item("0001202606010019", title)
    fetched: list[str] = []

    result = check_source(
        repository,
        _monitor_source(monkeypatch, [item], fetched),
        artifact_store,
        from_date=CASE_DATE,
        through_date=CASE_DATE,
    )
    session.commit()
    publication = session.scalar(select(PublicationRow))

    assert result.publication_count == 1
    assert fetched == [item.publication_id]
    assert publication.source_metadata["triage_status"] == "candidate"
    assert publication.source_metadata["classification_reason"] == "watchlist_title_match"


def test_monitoring_scenario_5_replacement_act_keeps_repeal_relation_candidate(
    runtime, monkeypatch
):
    session, repository, artifact_store = runtime
    old_act = _add_catalog_act(
        repository,
        "2020-01-01-42",
        "Приказ Министерства здравоохранения Российской Федерации № 42 "
        "Об утверждении Порядка оказания медицинской помощи при терапии",
    )
    item = _monitor_item(
        "0001202606010015",
        "Приказ Министерства здравоохранения Российской Федерации № 123н "
        "Об утверждении нового Порядка оказания медицинской помощи при терапии "
        "и признании утратившим силу приказа № 42 Об утверждении Порядка оказания "
        "медицинской помощи при терапии",
    )
    fetched: list[str] = []
    result = check_source(
        repository,
        _monitor_source(monkeypatch, [item], fetched),
        artifact_store,
        from_date=CASE_DATE,
        through_date=CASE_DATE,
    )
    session.commit()
    publication = session.scalar(select(PublicationRow))

    assert result.publication_count == 1
    assert fetched == [item.publication_id]
    assert old_act.external_id in publication.source_metadata["candidate_act_external_ids"]
    assert publication.source_metadata["document_form"] == "repeal_act"


def test_monitoring_scenario_6_act_title_match_without_number(runtime, monkeypatch):
    session, repository, artifact_store = runtime
    act = _add_catalog_act(
        repository,
        "2020-01-01-42",
        "Приказ Министерства здравоохранения Российской Федерации № 42 "
        "Об утверждении Порядка оказания медицинской помощи при терапии",
    )
    item = _monitor_item(
        "0001202606010016",
        "Приказ Министерства здравоохранения Российской Федерации "
        "О внесении изменений в Порядок оказания медицинской помощи при терапии",
    )
    fetched: list[str] = []
    result = check_source(
        repository,
        _monitor_source(monkeypatch, [item], fetched),
        artifact_store,
        from_date=CASE_DATE,
        through_date=CASE_DATE,
    )
    session.commit()
    publication = session.scalar(select(PublicationRow))

    assert result.publication_count == 1
    assert fetched == [item.publication_id]
    assert publication.source_metadata["triage_status"] == "candidate"
    assert publication.source_metadata["candidate_act_external_ids"] == [act.external_id]


def test_monitoring_scenario_7_future_effective_date_remains_cited(runtime, monkeypatch):
    session, repository, artifact_store = runtime
    _add_catalog_act(
        repository,
        "2020-01-01-42",
        "Приказ Министерства здравоохранения Российской Федерации № 42 "
        "Об утверждении Порядка оказания медицинской помощи при терапии",
    )
    item = _monitor_item(
        "0001202606010017",
        "Приказ Министерства здравоохранения Российской Федерации № 101н "
        "О внесении изменений в Порядок оказания медицинской помощи при терапии",
    )

    def mocked_analysis(**kwargs):
        metadata = dict(kwargs["source_metadata"])
        metadata["analysis_status"] = "completed"
        metadata["change_analysis"] = {
            "source_facts": [
                {
                    "kind": "effective_date",
                    "date": "2027-01-01",
                    "quote": "Настоящий приказ вступает в силу с 1 января 2027 г.",
                    "page": 1,
                }
            ]
        }
        return metadata, "needs_review"

    fetched: list[str] = []
    result = check_source(
        repository,
        _monitor_source(monkeypatch, [item], fetched),
        artifact_store,
        from_date=CASE_DATE,
        through_date=CASE_DATE,
        candidate_processor=mocked_analysis,
    )
    session.commit()
    publication = session.scalar(select(PublicationRow))

    assert result.publication_count == 1
    assert publication.effective_on is None
    assert publication.source_metadata["change_analysis"]["source_facts"][0]["date"] == "2027-01-01"


def test_monitoring_scenario_8_irrelevant_document_is_not_stored_or_fetched(
    runtime, monkeypatch
):
    session, repository, artifact_store = runtime
    item = _monitor_item(
        "0001202606010018",
        "Приказ Минтранса России от 01.06.2026 № 101 "
        "Об утверждении правил содержания автомобильных дорог",
    )
    fetched: list[str] = []

    def forbidden_analysis(**_kwargs):
        raise AssertionError("clearly irrelevant publications must not enter analysis")

    result = check_source(
        repository,
        _monitor_source(monkeypatch, [item], fetched),
        artifact_store,
        from_date=CASE_DATE,
        through_date=CASE_DATE,
        candidate_processor=forbidden_analysis,
    )
    session.commit()
    publication = session.scalar(select(PublicationRow))

    assert result.publication_count == 0
    assert fetched == []
    assert publication is None


def test_monitoring_scenario_9_uncertain_publication_is_not_stored_or_fetched(
    runtime, monkeypatch
):
    session, repository, artifact_store = runtime
    item = _monitor_item(
        "0001202606010019",
        "Постановление Правительства Российской Федерации № 800 "
        "Об установлении порядка межведомственного информационного обмена",
    )
    fetched: list[str] = []
    result = check_source(
        repository,
        _monitor_source(monkeypatch, [item], fetched),
        artifact_store,
        from_date=CASE_DATE,
        through_date=CASE_DATE,
    )
    session.commit()
    publication = session.scalar(select(PublicationRow))

    assert result.publication_count == 0
    assert fetched == []
    assert publication is None


def test_monitoring_scenario_11_empty_watchlist_still_detects_catalog_act(runtime, monkeypatch):
    session, repository, artifact_store = runtime
    act = _add_catalog_act(
        repository,
        "2020-01-01-42",
        "Приказ Министерства здравоохранения Российской Федерации № 42 "
        "Об утверждении Порядка оказания медицинской помощи при терапии",
    )
    assert repository.list_watched_acts() == []
    item = _monitor_item(
        "0001202606010030",
        "Приказ Министерства здравоохранения Российской Федерации № 99н "
        "О внесении изменений в приказ № 42 Об утверждении Порядка оказания "
        "медицинской помощи при терапии",
    )
    fetched: list[str] = []
    result = check_source(
        repository,
        _monitor_source(monkeypatch, [item], fetched),
        artifact_store,
        from_date=CASE_DATE,
        through_date=CASE_DATE,
    )
    session.commit()
    publication = session.scalar(select(PublicationRow))

    assert result.publication_count == 1
    assert fetched == [item.publication_id]
    assert publication.source_metadata["candidate_act_external_ids"] == [act.external_id]
    assert publication.source_metadata["triage_status"] == "candidate"


def test_uncertain_publication_is_not_sent_to_full_text_analysis(runtime, monkeypatch):
    session, repository, artifact_store = runtime
    item = _monitor_item(
        "0001202606010031",
        "Постановление Правительства Российской Федерации № 801 "
        "Об установлении порядка межведомственного информационного обмена",
    )
    fetched: list[str] = []
    analyzed: list[str] = []

    def analyze(**kwargs):
        analyzed.append(kwargs["publication_id"])
        return kwargs["source_metadata"], "needs_review"

    result = check_source(
        repository,
        _monitor_source(monkeypatch, [item], fetched),
        artifact_store,
        from_date=CASE_DATE,
        through_date=CASE_DATE,
        candidate_processor=analyze,
    )
    session.commit()
    publication = session.scalar(select(PublicationRow))

    assert result.publication_count == 0
    assert publication is None
    assert analyzed == []


def test_original_download_failure_keeps_publication_and_archive_metadata(runtime, monkeypatch):
    session, repository, artifact_store = runtime
    item = _monitor_item(
        "0001202606010032",
        "Приказ Минздрава России № 123н Об утверждении порядка лицензирования "
        "медицинской деятельности",
    )
    fetched: list[str] = []
    source = _monitor_source(monkeypatch, [item], fetched)

    def fail_original(_item):
        fetched.append(_item.publication_id)
        raise OSError("temporary document download failure")

    source._fetch_original = fail_original
    result = check_source(
        repository, source, artifact_store, from_date=CASE_DATE, through_date=CASE_DATE
    )
    session.commit()
    publication = session.scalar(select(PublicationRow))
    listing_bytes = Path(publication.artifact_path).read_bytes()

    assert result.publication_count == 1
    assert publication.external_id == item.publication_id
    assert publication.source_metadata["official_title"] == item.title
    assert publication.source_metadata["document_fetch_status"] == "failed"
    assert publication.source_metadata["analysis_status"] == "deferred_original_fetch_failed"
    assert publication.processing_state == "needs_review"
    assert b"official_archive_listing_entry" in listing_bytes
    assert result.coverage_state == "source_reported_complete"


def test_monitoring_scenario_10_repeat_deduplicates_metadata_and_original(runtime, monkeypatch):
    session, repository, artifact_store = runtime
    _add_catalog_act(
        repository,
        "2020-01-01-42",
        "Приказ Министерства здравоохранения Российской Федерации № 42 "
        "Об утверждении Порядка оказания медицинской помощи при терапии",
    )
    items = [
        _monitor_item(
            "0001202606010020",
            "Приказ Министерства здравоохранения Российской Федерации № 101н "
            "О внесении изменений в Порядок оказания медицинской помощи при терапии",
        ),
        _monitor_item(
            "0001202606010021",
            "Приказ Минтранса России № 101 Об утверждении правил содержания автомобильных дорог",
        ),
    ]
    fetched: list[str] = []
    source = _monitor_source(monkeypatch, items, fetched)
    first = check_source(
        repository, source, artifact_store, from_date=CASE_DATE, through_date=CASE_DATE
    )
    session.commit()
    second = check_source(
        repository, source, artifact_store, from_date=CASE_DATE, through_date=CASE_DATE
    )
    session.commit()

    assert first.publication_count == 1
    assert second.publication_count == 0
    assert len(list(session.scalars(select(PublicationRow.id)))) == 1
    assert fetched == [items[0].publication_id]


def test_title_candidate_uses_the_old_act_reference_text():
    candidate = _ArchiveItem(
        publication_id=CASE_659_ID,
        title=(
            "Постановление Правительства Российской Федерации от 30.05.2026 № 659 "
            "Об утверждении Правил предоставления медицинскими организациями "
            "платных медицинских услуг"
        ),
        page_url=f"{BASE_URL}/document/{CASE_659_ID}",
    )
    assert [act.external_id for act in _candidate_acts(candidate.title, [_act_736()])] == [
        CASE_736_ID
    ]


def test_registration_number_does_not_make_unrelated_publication_a_candidate():
    title = (
        "Приказ Департамента имущественных и земельных отношений Костромской области "
        'от 04.12.2026 № 205-од "Об установлении охранных зон газопроводов '
        'газораспределительных сетей" (Зарегистрирован 07.12.2026 № 736)'
    )

    assert _candidate_acts(title, [_act_736()]) == []


def test_repeated_number_in_unrelated_regional_amendment_is_not_a_candidate():
    title = (
        "Постановление Правительства Ленинградской области от 30.11.2026 № 912 "
        '"О внесении изменения в постановление Правительства Ленинградской области '
        'от 23 ноября 2021 года № 736 "Об утверждении перечня главных '
        'администраторов доходов областного бюджета Ленинградской области"'
    )

    assert _candidate_acts(title, [_act_736()]) == []


def test_federal_law_boilerplate_does_not_match_medical_watchlist_authority():
    title = (
        "Закон Тверской области от 29.05.2026 № 24-ЗО \"О внесении изменений в закон "
        "Тверской области о наделении органов местного самоуправления полномочиями "
        "по обеспечению жилыми помещениями граждан в соответствии с Федеральным "
        "законом от 08.12.2010 № 342-ФЗ о статусе военнослужащих\""
    )

    assert _candidate_acts(title, [_act_736()]) == []
