"""Add shared legal act metadata, text versions, and sourced relations."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.types import Uuid

revision = "0009_legal_act_catalog"
down_revision = "0008_resumable_source_checks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("legal_acts") as batch:
        batch.add_column(sa.Column("act_type", sa.String(80), nullable=True))
        batch.add_column(sa.Column("number", sa.String(100), nullable=True))
        batch.add_column(sa.Column("adopted_on", sa.Date(), nullable=True))
        batch.add_column(sa.Column("issuing_authority", sa.String(500), nullable=True))
        batch.add_column(
            sa.Column("jurisdiction", sa.String(30), nullable=False, server_default="federal")
        )
        batch.add_column(sa.Column("categories", sa.JSON(), nullable=False, server_default="[]"))
        batch.add_column(sa.Column("official_source_url", sa.String(2000), nullable=True))
        batch.add_column(
            sa.Column("legal_status", sa.String(40), nullable=False, server_default="unknown")
        )
        batch.add_column(sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True))

    op.create_table(
        "legal_act_versions",
        sa.Column("id", Uuid(as_uuid=True), primary_key=True),
        sa.Column("act_id", Uuid(as_uuid=True), sa.ForeignKey("legal_acts.id"), nullable=False),
        sa.Column("valid_from", sa.Date(), nullable=True),
        sa.Column("valid_through", sa.Date(), nullable=True),
        sa.Column("text_content", sa.Text(), nullable=True),
        sa.Column("original_path", sa.String(2000), nullable=True),
        sa.Column("source_url", sa.String(2000), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("retrieved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("verification_status", sa.String(40), nullable=False),
        sa.Column("completeness_status", sa.String(40), nullable=False),
        sa.Column("version_kind", sa.String(40), nullable=False),
        sa.UniqueConstraint("act_id", "content_sha256", name="uq_legal_act_version_hash"),
    )
    op.create_index("ix_legal_act_versions_act_id", "legal_act_versions", ["act_id"])
    op.create_table(
        "legal_act_relations",
        sa.Column("id", Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "source_act_id", Uuid(as_uuid=True), sa.ForeignKey("legal_acts.id"), nullable=False
        ),
        sa.Column(
            "target_act_id", Uuid(as_uuid=True), sa.ForeignKey("legal_acts.id"), nullable=False
        ),
        sa.Column("relation_type", sa.String(40), nullable=False),
        sa.Column("source_url", sa.String(2000), nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "source_act_id", "target_act_id", "relation_type", name="uq_legal_act_relation"
        ),
    )
    op.create_index(
        "ix_legal_act_relations_source_act_id", "legal_act_relations", ["source_act_id"]
    )
    op.create_index(
        "ix_legal_act_relations_target_act_id", "legal_act_relations", ["target_act_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_legal_act_relations_target_act_id", table_name="legal_act_relations")
    op.drop_index("ix_legal_act_relations_source_act_id", table_name="legal_act_relations")
    op.drop_table("legal_act_relations")
    op.drop_index("ix_legal_act_versions_act_id", table_name="legal_act_versions")
    op.drop_table("legal_act_versions")
    with op.batch_alter_table("legal_acts") as batch:
        for column in (
            "last_checked_at",
            "legal_status",
            "official_source_url",
            "categories",
            "jurisdiction",
            "issuing_authority",
            "adopted_on",
            "number",
            "act_type",
        ):
            batch.drop_column(column)
