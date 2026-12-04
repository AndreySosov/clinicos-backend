"""Create the regulations monitoring vertical slice."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.types import Uuid

revision = "0001_regulations_core"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "legal_acts",
        sa.Column("id", Uuid(as_uuid=True), primary_key=True),
        sa.Column("external_id", sa.String(255), nullable=False, unique=True),
        sa.Column("title", sa.String(1000), nullable=False),
    )
    op.create_table(
        "regulation_watchlist",
        sa.Column("id", Uuid(as_uuid=True), primary_key=True),
        sa.Column("act_id", Uuid(as_uuid=True), sa.ForeignKey("legal_acts.id"), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("act_id", name="uq_watchlist_act"),
    )
    op.create_table(
        "regulation_source_checks",
        sa.Column("id", Uuid(as_uuid=True), primary_key=True),
        sa.Column("source_name", sa.String(100), nullable=False),
        sa.Column("status", sa.String(40), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("publication_count", sa.Integer(), nullable=False),
        sa.Column("error_code", sa.String(100)),
        sa.Column("error_message", sa.String(1000)),
    )
    op.create_table(
        "regulation_publications",
        sa.Column("id", Uuid(as_uuid=True), primary_key=True),
        sa.Column("source_name", sa.String(100), nullable=False),
        sa.Column("external_id", sa.String(500)),
        sa.Column("dedup_key", sa.String(600), nullable=False),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("link_state", sa.String(30), nullable=False),
        sa.Column("affected_act_id", Uuid(as_uuid=True), sa.ForeignKey("legal_acts.id")),
        sa.Column("source_url", sa.String(2000)),
        sa.Column("published_on", sa.DateTime(timezone=True)),
        sa.Column("effective_on", sa.DateTime(timezone=True)),
        sa.Column("artifact_sha256", sa.String(64), nullable=False),
        sa.Column("artifact_path", sa.String(2000), nullable=False),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("processing_state", sa.String(30), nullable=False),
        sa.Column("source_metadata", sa.JSON(), nullable=False),
        sa.UniqueConstraint("source_name", "dedup_key", name="uq_publication_source_dedup"),
    )


def downgrade() -> None:
    op.drop_table("regulation_publications")
    op.drop_table("regulation_source_checks")
    op.drop_table("regulation_watchlist")
    op.drop_table("legal_acts")
