from __future__ import annotations

import hashlib
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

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


def test_new_publication_detects_old_act_by_title_and_requires_review(runtime):
    session, repository, artifact_store = runtime
    _watch_act(repository, _act_736())
    calls: list[str] = []

    def fetcher(url: str, limit: int) -> HttpResponse:
        calls.append(url)
        return _saved_response(url, limit)

    result = check_source(
        repository,
        PravoPublicationSource(fetcher=fetcher),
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
    assert len(listing_requests) == 4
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

    result = check_source(
        repository,
        PravoPublicationSource(fetcher=_saved_response),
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
    assert seen["candidate_acts"] == [{"external_id": CASE_736_ID, "title": _act_736().title}]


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

    result = check_source(
        repository,
        PravoPublicationSource(fetcher=_saved_response),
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
    queried_dates = {
        parse_qs(urlsplit(url).query)["date"][0]
        for url in calls
        if urlsplit(url).path == "/documents"
    }
    assert {
        "31.05.2026",
        "01.06.2026",
        "02.06.2026",
        "03.06.2026",
        "04.06.2026",
    } <= queried_dates


def test_rss_is_not_a_coverage_dependency(runtime):
    session, repository, artifact_store = runtime
    _watch_act(repository, _act_736())
    calls: list[str] = []

    def archive_only(url: str, limit: int) -> HttpResponse:
        calls.append(url)
        if url == RSS_URL:
            raise OSError("RSS unavailable")
        return _saved_response(url, limit)

    result = check_source(
        repository,
        PravoPublicationSource(fetcher=archive_only),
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

    result = check_source(
        repository,
        PravoPublicationSource(fetcher=repeated_first_page),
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
        'Приказ Департамента имущественных и земельных отношений Костромской области '
        'от 04.12.2026 № 205-од "Об установлении охранных зон газопроводов '
        'газораспределительных сетей" (Зарегистрирован 07.12.2026 № 736)'
    )

    assert _candidate_acts(title, [_act_736()]) == []


def test_repeated_number_in_unrelated_regional_amendment_is_not_a_candidate():
    title = (
        'Постановление Правительства Ленинградской области от 30.11.2026 № 912 '
        '"О внесении изменения в постановление Правительства Ленинградской области '
        'от 23 ноября 2021 года № 736 "Об утверждении перечня главных '
        'администраторов доходов областного бюджета Ленинградской области"'
    )

    assert _candidate_acts(title, [_act_736()]) == []
