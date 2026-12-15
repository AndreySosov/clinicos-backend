"""Store append-only human decisions for document impact results."""

import sqlalchemy as sa
from alembic import op

revision = "0016_document_impact_reviews"
down_revision = "0015_proposal_decision_actor"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "document_impact_reviews",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("analysis_result_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("publication_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("organization_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("document_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("document_version_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("decision", sa.String(length=40), nullable=False),
        sa.Column("rationale", sa.Text(), nullable=False),
        sa.Column("reviewer_user_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("evidence_description", sa.Text(), nullable=True),
        sa.Column("evidence_links", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(["publication_id"], ["regulation_publications.id"]),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"]),
        sa.ForeignKeyConstraint(["document_id"], ["clinic_documents.id"]),
        sa.ForeignKeyConstraint(["document_version_id"], ["clinic_document_versions.id"]),
        sa.ForeignKeyConstraint(["reviewer_user_id"], ["users.id"]),
    )
    op.create_index(
        "ix_document_impact_reviews_result_created",
        "document_impact_reviews",
        ["analysis_result_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_document_impact_reviews_result_created", table_name="document_impact_reviews")
    op.drop_table("document_impact_reviews")
