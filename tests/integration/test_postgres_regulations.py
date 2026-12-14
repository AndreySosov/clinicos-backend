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
        command.upgrade(config, "0008_resumable_source_checks")
        _insert_pre_catalog_fixture_rows(engine)
        command.upgrade(config, "0012_document_regulatory_links")
        _insert_pre_analysis_link(engine)
        command.upgrade(config, "head")
        with engine.connect() as connection:
            assert connection.exec_driver_sql(
                "SELECT content FROM clinic_document_versions WHERE id = "
                "'10000000-0000-0000-0000-000000000003'"
            ).scalar_one() == "Legacy version content"
            assert connection.exec_driver_sql(
                "SELECT external_id FROM regulation_publications WHERE id = "
                "'10000000-0000-0000-0000-000000000004'"
            ).scalar_one() == "legacy-publication"
            assert connection.exec_driver_sql(
                "SELECT title FROM clinic_documents WHERE id = "
                "'10000000-0000-0000-0000-000000000002'"
            ).scalar_one() == "Legacy clinic document"
            assert connection.exec_driver_sql(
                "SELECT document_excerpt FROM clinic_document_regulatory_links "
                "WHERE id = '10000000-0000-0000-0000-000000000005'"
            ).scalar_one() == "Legacy linked excerpt"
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


def _insert_pre_catalog_fixture_rows(engine) -> None:
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO legal_acts (id, external_id, title) VALUES "
            "('10000000-0000-0000-0000-000000000001', 'legacy-act', 'Legacy act')"
        )
        connection.exec_driver_sql(
            "INSERT INTO clinic_documents "
            "(id, external_key, title, topic_tags, regulatory_act_external_ids, "
            "created_at, organization_id, archived_at) VALUES "
            "('10000000-0000-0000-0000-000000000002', 'legacy-document', "
            "'Legacy clinic document', '[]'::json, '[\"legacy-act\"]'::json, "
            "CURRENT_TIMESTAMP, '00000000-0000-0000-0000-000000000001', NULL)"
        )
        connection.exec_driver_sql(
            "INSERT INTO clinic_document_versions "
            "(id, document_id, version_number, content, content_sha256, created_at, "
            "change_reason, docx_path, docx_sha256) VALUES "
            "('10000000-0000-0000-0000-000000000003', "
            "'10000000-0000-0000-0000-000000000002', 1, 'Legacy version content', "
            "'a', CURRENT_TIMESTAMP, NULL, NULL, NULL)"
        )
        connection.exec_driver_sql(
            "INSERT INTO regulation_publications "
            "(id, source_name, external_id, dedup_key, kind, link_state, affected_act_id, "
            "source_url, published_on, effective_on, artifact_sha256, artifact_path, "
            "detected_at, processing_state, source_metadata) VALUES "
            "('10000000-0000-0000-0000-000000000004', 'legacy-source', "
            "'legacy-publication', 'legacy-key', 'regulation', 'linked', "
            "'10000000-0000-0000-0000-000000000001', 'https://example.test/legacy', "
            "NULL, NULL, 'b', '/tmp/legacy', CURRENT_TIMESTAMP, 'completed', '{}'::json)"
        )


def _insert_pre_analysis_link(engine) -> None:
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO clinic_document_regulatory_links "
            "(id, organization_id, document_id, document_version_id, act_id, "
            "legal_act_version_id, status, method, reference_text, article_refs, "
            "document_excerpt, legal_basis, explanation, uncertainty, dedupe_key, created_at) "
            "VALUES ('10000000-0000-0000-0000-000000000005', "
            "'00000000-0000-0000-0000-000000000001', "
            "'10000000-0000-0000-0000-000000000002', "
            "'10000000-0000-0000-0000-000000000003', "
            "'10000000-0000-0000-0000-000000000001', NULL, 'needs_review', "
            "'explicit', 'Legacy reference', '[]'::json, 'Legacy linked excerpt', "
            "NULL, 'Migration preservation fixture', NULL, 'c', CURRENT_TIMESTAMP)"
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
