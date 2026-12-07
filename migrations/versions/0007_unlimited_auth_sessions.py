"""Make authentication sessions non-expiring by default."""

import sqlalchemy as sa
from alembic import op

revision = "0007_unlimited_auth_sessions"
down_revision = "0006_auth_organizations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sa.text("UPDATE auth_sessions SET expires_at = NULL"))
    with op.batch_alter_table("auth_sessions") as batch_op:
        batch_op.alter_column(
            "expires_at",
            existing_type=sa.DateTime(timezone=True),
            nullable=True,
        )


def downgrade() -> None:
    # A finite expiry cannot be reconstructed for sessions made non-expiring.
    op.execute(sa.text("UPDATE auth_sessions SET expires_at = CURRENT_TIMESTAMP"))
    with op.batch_alter_table("auth_sessions") as batch_op:
        batch_op.alter_column(
            "expires_at",
            existing_type=sa.DateTime(timezone=True),
            nullable=False,
        )
