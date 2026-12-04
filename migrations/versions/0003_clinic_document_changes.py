"""Store clinic document versions and human-reviewed change proposals."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.types import Uuid

revision = "0003_clinic_document_changes"
down_revision = "0002_coverage_and_external_id"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "clinic_documents",
        sa.Column("id", Uuid(as_uuid=True), primary_key=True),
        sa.Column("external_key", sa.String(100), nullable=False, unique=True),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("topic_tags", sa.JSON(), nullable=False),
        sa.Column("regulatory_act_external_ids", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "clinic_document_versions",
        sa.Column("id", Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "document_id",
            Uuid(as_uuid=True),
            sa.ForeignKey("clinic_documents.id"),
            nullable=False,
        ),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("change_reason", sa.Text()),
        sa.UniqueConstraint("document_id", "version_number", name="uq_clinic_document_version"),
    )
    op.create_table(
        "document_change_proposals",
        sa.Column("id", Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "publication_id",
            Uuid(as_uuid=True),
            sa.ForeignKey("regulation_publications.id"),
            nullable=False,
        ),
        sa.Column(
            "document_id",
            Uuid(as_uuid=True),
            sa.ForeignKey("clinic_documents.id"),
            nullable=False,
        ),
        sa.Column(
            "base_version_id",
            Uuid(as_uuid=True),
            sa.ForeignKey("clinic_document_versions.id"),
            nullable=False,
        ),
        sa.Column("before_text", sa.Text(), nullable=False),
        sa.Column("proposed_text", sa.Text(), nullable=False),
        sa.Column("rationale", sa.Text(), nullable=False),
        sa.Column("source_excerpt", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.Column("decision_note", sa.Text()),
        sa.UniqueConstraint(
            "publication_id",
            "document_id",
            name="uq_proposal_publication_document",
        ),
    )


def downgrade() -> None:
    op.drop_table("document_change_proposals")
    op.drop_table("clinic_document_versions")
    op.drop_table("clinic_documents")
