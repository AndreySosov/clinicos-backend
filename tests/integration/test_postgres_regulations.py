from __future__ import annotations

import os
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from regulations.infrastructure.models import PublicationRow, SourceCheckRow
from regulations.infrastructure.repositories import (
    SourceCheckAlreadyRunning,
    source_check_connection,
)

pytestmark = pytest.mark.integration


def test_postgresql_migration_constraints_and_concurrent_check_lock():
    database_url = os.environ.get("CLINICOS_TEST_DATABASE_URL")
    if os.environ.get("CLINICOS_RUN_POSTGRES_TESTS") != "1" or not database_url:
        pytest.skip("set CLINICOS_RUN_POSTGRES_TESTS=1 and CLINICOS_TEST_DATABASE_URL")
    parsed_url = make_url(database_url)
    if (
        parsed_url.get_backend_name() != "postgresql"
        or "test" not in (parsed_url.database or "").lower()
    ):
        pytest.fail(
            "PostgreSQL integration tests require a disposable database with 'test' in its name"
        )

    engine = create_engine(database_url)
    try:
        if inspect(engine).get_table_names():
            pytest.fail("Refusing to run PostgreSQL migration test against a non-empty database")
        config = Config("alembic.ini")
        config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
        command.upgrade(config, "head")
        command.downgrade(config, "base")
        command.upgrade(config, "head")
        names = {
            item["name"]
            for item in inspect(engine).get_unique_constraints("regulation_publications")
        }
        assert "uq_publication_source_dedup" in names
        assert "uq_publication_source_external_id" in names
        indexes = {
            item["name"] for item in inspect(engine).get_indexes("regulation_source_checks")
        }
        assert "uq_regulation_source_checks_one_running" in indexes

        with Session(engine) as session:
            session.add(_running_check())
            session.commit()
            session.add(_running_check())
            with pytest.raises(IntegrityError):
                session.flush()
            session.rollback()

        source_name = "postgres_lock_test"
        with source_check_connection(engine, source_name):
            with pytest.raises(SourceCheckAlreadyRunning):
                with source_check_connection(engine, source_name):
                    pytest.fail("A second same-source lock unexpectedly succeeded")

        first = _publication("stable-id")
        with Session(engine) as session:
            session.add(first)
            session.commit()
            session.add(_publication("stable-id", dedup_key="id:different-key"))
            with pytest.raises(IntegrityError):
                session.flush()
            session.rollback()
    finally:
        engine.dispose()


def _publication(external_id: str, *, dedup_key: str | None = None) -> PublicationRow:
    return PublicationRow(
        id=uuid4(),
        source_name="postgres_test_source",
        external_id=external_id,
        dedup_key=dedup_key or f"id:{external_id}",
        kind="other",
        link_state="needs_review",
        affected_act_id=None,
        source_url="http://publication.pravo.gov.ru/document/0001202606010083",
        published_on=None,
        effective_on=None,
        artifact_sha256="0" * 64,
        artifact_path="/tmp/test-artifact",
        detected_at=datetime.now(UTC),
        processing_state="needs_review",
        source_metadata={},
    )


def _running_check() -> SourceCheckRow:
    return SourceCheckRow(
        id=uuid4(),
        source_name="pravo_rss",
        status="running",
        started_at=datetime.now(UTC),
        publication_count=0,
        coverage_state="running",
        requested_from=None,
        requested_through=None,
        processed_through=None,
    )
