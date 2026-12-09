"""Persist source-check ranges and resumable daily progress."""

import sqlalchemy as sa
from alembic import op

revision = "0008_resumable_source_checks"
down_revision = "0007_unlimited_auth_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("regulation_source_checks") as batch_op:
        batch_op.add_column(sa.Column("requested_from", sa.Date(), nullable=True))
        batch_op.add_column(sa.Column("requested_through", sa.Date(), nullable=True))
        batch_op.add_column(sa.Column("processed_through", sa.Date(), nullable=True))
    op.create_index(
        "uq_regulation_source_checks_one_running",
        "regulation_source_checks",
        ["source_name"],
        unique=True,
        postgresql_where=sa.text("status = 'running'"),
        sqlite_where=sa.text("status = 'running'"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_regulation_source_checks_one_running", table_name="regulation_source_checks"
    )
    with op.batch_alter_table("regulation_source_checks") as batch_op:
        batch_op.drop_column("processed_through")
        batch_op.drop_column("requested_through")
        batch_op.drop_column("requested_from")
