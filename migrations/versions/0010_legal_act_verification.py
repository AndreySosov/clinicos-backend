"""Track verification state of shared legal act cards."""

import sqlalchemy as sa
from alembic import op

revision = "0010_legal_act_verification"
down_revision = "0009_legal_act_catalog"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "legal_acts",
        sa.Column(
            "verification_status", sa.String(50), nullable=False, server_default="unverified"
        ),
    )


def downgrade() -> None:
    op.drop_column("legal_acts", "verification_status")
