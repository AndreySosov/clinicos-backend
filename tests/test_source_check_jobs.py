from datetime import UTC, date, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import api.routes.source_checks as source_checks
from api.schemas import SourceCheckRequest
from regulations.domain import CheckResult, CheckStatus
from regulations.infrastructure.models import Base, SourceCheckRow
from regulations.infrastructure.storage import FileArtifactStore


def _running_check(start: date, through: date, *, processed: date | None = None):
    return SourceCheckRow(
        id=uuid4(),
        source_name="pravo_rss",
        status="running",
        started_at=datetime.now(UTC),
        finished_at=None,
        publication_count=0,
        coverage_start=start,
        coverage_through=processed,
        coverage_state="source_reported_complete" if processed else "running",
        coverage_message=None,
        requested_from=start,
        requested_through=through,
        processed_through=processed,
    )


def test_job_resumes_after_last_committed_day_and_commits_daily_progress(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    start = date(2026, 6, 1)
    through = date(2026, 6, 3)
    with Session(engine) as session:
        check = _running_check(start, through, processed=date(2026, 6, 1))
        session.add(check)
        session.commit()
        check_id = check.id

    fetched_days: list[date] = []
    check_options: list[dict] = []

    def checked_day(repository, source, artifact_store, *, from_date, through_date, **kwargs):
        assert from_date == through_date
        fetched_days.append(from_date)
        check_options.append(kwargs)
        return CheckResult(
            id=uuid4(),
            status=CheckStatus.CHECKED_NO_CHANGES,
            publication_count=0,
            coverage_start=from_date,
            coverage_through=from_date,
            coverage_state="source_reported_complete",
        )

    monkeypatch.setattr(source_checks, "check_source", checked_day)
    source_checks.run_source_check_job(
        engine, FileArtifactStore(tmp_path / "artifacts"), check_id
    )

    with Session(engine) as session:
        completed = session.get(SourceCheckRow, check_id)
        assert completed is not None
        assert completed.status == CheckStatus.CHECKED_NO_CHANGES.value
        assert completed.processed_through == through
        assert completed.coverage_through == through
        assert completed.finished_at is not None
    assert fetched_days == [date(2026, 6, 2), date(2026, 6, 3)]
    assert all("candidate_processor" not in options for options in check_options)
    engine.dispose()


def test_failed_day_keeps_last_successful_cursor_and_is_not_reported_as_empty(
    tmp_path, monkeypatch
):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    start = date(2026, 6, 1)
    through = date(2026, 6, 3)
    with Session(engine) as session:
        check = _running_check(start, through)
        session.add(check)
        session.commit()
        check_id = check.id

    fetched_days: list[date] = []

    def checked_day(repository, source, artifact_store, *, from_date, through_date, **kwargs):
        assert from_date == through_date
        fetched_days.append(from_date)
        if from_date == date(2026, 6, 2):
            return CheckResult(
                id=uuid4(),
                status=CheckStatus.FAILED,
                publication_count=0,
                error_message="Архив портала временно недоступен",
                coverage_state="unavailable",
            )
        return CheckResult(
            id=uuid4(),
            status=CheckStatus.CHECKED_NO_CHANGES,
            publication_count=0,
            coverage_start=from_date,
            coverage_through=from_date,
            coverage_state="source_reported_complete",
        )

    monkeypatch.setattr(source_checks, "check_source", checked_day)
    source_checks.run_source_check_job(
        engine, FileArtifactStore(tmp_path / "artifacts"), check_id
    )

    with Session(engine) as session:
        failed = session.get(SourceCheckRow, check_id)
        assert failed is not None
        assert failed.status == CheckStatus.FAILED.value
        assert failed.processed_through == date(2026, 6, 1)
        assert failed.error_message == "Архив портала временно недоступен"
        assert failed.coverage_state == "unavailable"
        assert failed.finished_at is not None
    assert fetched_days == [date(2026, 6, 1), date(2026, 6, 2)]
    engine.dispose()


def test_api_accepts_check_and_exposes_persisted_status_without_waiting(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = Session(engine)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(engine=engine)))
    background = BackgroundTasks()
    check_id_seen = []

    def queued_job(engine, artifact_store, check_id):
        check_id_seen.append(check_id)

    monkeypatch.setattr(source_checks, "run_source_check_job", queued_job)
    payload = SourceCheckRequest(from_date=date(2026, 6, 1), through_date=date(2026, 6, 10))
    result = source_checks.create_source_check(
        payload,
        request,
        background,
        session,
        FileArtifactStore(tmp_path / "artifacts"),
    )

    assert result["status"] == "running"
    assert result["requested_from"] == "2026-06-01"
    assert result["requested_through"] == "2026-06-10"
    assert result["processed_through"] is None
    assert len(background.tasks) == 1
    assert background.tasks[0].func is queued_job
    post_route = next(
        route
        for route in source_checks.router.routes
        if route.path == "/api/source-checks" and "POST" in route.methods
    )
    assert post_route.status_code == 202
    assert session.get(SourceCheckRow, UUID(result["id"])) is not None
    assert source_checks.get_source_check(UUID(result["id"]), session)["status"] == "running"
    assert source_checks.get_current_source_check(session)["id"] == result["id"]
    session.close()
    engine.dispose()


def test_concurrent_source_check_is_rejected_by_database_constraint(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(engine=engine)))
    payload = SourceCheckRequest(from_date=date(2026, 6, 1), through_date=date(2026, 6, 1))
    monkeypatch.setattr(source_checks, "run_source_check_job", lambda *args: None)

    with Session(engine) as session:
        source_checks.create_source_check(
            payload,
            request,
            BackgroundTasks(),
            session,
            FileArtifactStore(tmp_path / "artifacts"),
        )
        with pytest.raises(HTTPException) as error:
            source_checks.create_source_check(
                payload,
                request,
                BackgroundTasks(),
                session,
                FileArtifactStore(tmp_path / "artifacts"),
            )
    assert error.value.status_code == 409
    engine.dispose()
