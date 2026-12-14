"""Persist regulatory associations against a specific clinic document version."""

import sqlalchemy as sa
from alembic import op

revision = "0012_document_regulatory_links"
down_revision = "0011_legal_act_article_refs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "clinic_documents",
        sa.Column("document_kind", sa.String(length=40), server_default="internal", nullable=False),
    )
    op.add_column("clinic_documents", sa.Column("source_url", sa.String(length=2000)))
    op.add_column(
        "clinic_document_versions",
        sa.Column(
            "regulatory_analysis_status",
            sa.String(length=40),
            server_default="not_started",
            nullable=False,
        ),
    )
    op.add_column(
        "clinic_document_versions", sa.Column("regulatory_analysis_error", sa.JSON())
    )
    op.create_table(
        "clinic_document_regulatory_links",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("organization_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("document_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("document_version_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("act_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("legal_act_version_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("status", sa.String(length=40), nullable=False),
        sa.Column("method", sa.String(length=20), nullable=False),
        sa.Column("reference_text", sa.Text()),
        sa.Column("article_refs", sa.JSON(), nullable=False),
        sa.Column("document_excerpt", sa.Text()),
        sa.Column("legal_basis", sa.Text()),
        sa.Column("explanation", sa.Text()),
        sa.Column("uncertainty", sa.Text()),
        sa.Column("dedupe_key", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["act_id"], ["legal_acts.id"]),
        sa.ForeignKeyConstraint(["document_id"], ["clinic_documents.id"]),
        sa.ForeignKeyConstraint(["document_version_id"], ["clinic_document_versions.id"]),
        sa.ForeignKeyConstraint(["legal_act_version_id"], ["legal_act_versions.id"]),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "document_version_id", "dedupe_key", name="uq_clinic_doc_reg_link_version_dedupe"
        ),
    )
    op.create_index(
        "ix_clinic_doc_reg_links_org_document",
        "clinic_document_regulatory_links",
        ["organization_id", "document_id"],
    )
    op.create_index(
        "ix_clinic_doc_reg_links_version",
        "clinic_document_regulatory_links",
        ["document_version_id"],
    )
    op.create_index(
        "ix_clinic_doc_reg_links_act", "clinic_document_regulatory_links", ["act_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_clinic_doc_reg_links_act", table_name="clinic_document_regulatory_links")
    op.drop_index(
        "ix_clinic_doc_reg_links_version", table_name="clinic_document_regulatory_links"
    )
    op.drop_index(
        "ix_clinic_doc_reg_links_org_document", table_name="clinic_document_regulatory_links"
    )
    op.drop_table("clinic_document_regulatory_links")
    op.drop_column("clinic_document_versions", "regulatory_analysis_error")
    op.drop_column("clinic_document_versions", "regulatory_analysis_status")
    op.drop_column("clinic_documents", "source_url")
    op.drop_column("clinic_documents", "document_kind")
