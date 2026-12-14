from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect


def test_alembic_upgrade_creates_regulations_and_review_tables(tmp_path: Path):
    database = tmp_path / "migration.sqlite3"
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", f"sqlite:///{database.as_posix()}")
    command.upgrade(config, "head")
    command.downgrade(config, "base")
    command.upgrade(config, "head")

    engine = create_engine(f"sqlite:///{database.as_posix()}")
    names = set(inspect(engine).get_table_names())
    inspector = inspect(engine)
    check_columns = {column["name"] for column in inspector.get_columns("regulation_source_checks")}
    version_columns = {
        column["name"] for column in inspector.get_columns("clinic_document_versions")
    }
    proposal_columns = {
        column["name"] for column in inspector.get_columns("document_change_proposals")
    }
    link_columns = {
        column["name"] for column in inspector.get_columns("clinic_document_regulatory_links")
    }
    link_columns = {
        column["name"] for column in inspector.get_columns("clinic_document_regulatory_links")
    }
    unique_names = {
        constraint["name"]
        for constraint in inspector.get_unique_constraints("regulation_publications")
    }
    engine.dispose()
    assert names == {
        "alembic_version",
        "legal_acts",
        "regulation_watchlist",
        "regulation_source_checks",
        "regulation_publications",
        "clinic_documents",
        "clinic_document_versions",
        "clinic_document_regulatory_links",
        "document_change_proposals",
        "organizations",
        "users",
        "auth_sessions",
        "legal_act_relations",
        "legal_act_versions",
    }
    assert {
        "coverage_start",
        "coverage_through",
        "coverage_state",
        "coverage_message",
        "requested_from",
        "requested_through",
        "processed_through",
    } <= check_columns
    check_indexes = {index["name"] for index in inspector.get_indexes("regulation_source_checks")}
    assert "uq_regulation_source_checks_one_running" in check_indexes
    assert "uq_publication_source_dedup" in unique_names
    assert "uq_publication_source_external_id" in unique_names
    assert {"docx_path", "docx_sha256"} <= version_columns
    assert {
        "regulatory_analysis_status",
        "regulatory_analysis_error",
        "regulatory_analysis_result",
    } <= version_columns
    document_columns = {column["name"] for column in inspector.get_columns("clinic_documents")}
    assert {"document_kind", "source_url"} <= document_columns
    assert {
        "prepared_docx_path",
        "prepared_docx_sha256",
        "additional_outputs",
        "decided_by_user_id",
    } <= proposal_columns
    proposal_foreign_keys = inspect(engine).get_foreign_keys("document_change_proposals")
    assert any(
        foreign_key["constrained_columns"] == ["decided_by_user_id"]
        and foreign_key["referred_table"] == "users"
        for foreign_key in proposal_foreign_keys
    )
    assert {
        "organization_id",
        "document_id",
        "document_version_id",
        "act_id",
        "legal_act_version_id",
        "status",
        "method",
        "reference_text",
        "article_refs",
        "document_excerpt",
        "legal_basis",
        "uncertainty",
        "dedupe_key",
    } <= link_columns
    assert {
        "organization_id",
        "document_id",
        "document_version_id",
        "act_id",
        "legal_act_version_id",
        "status",
        "method",
        "reference_text",
        "article_refs",
        "document_excerpt",
        "legal_basis",
        "uncertainty",
        "dedupe_key",
    } <= link_columns
