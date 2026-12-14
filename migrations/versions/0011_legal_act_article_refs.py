"""Store referenced statutory articles on their parent act cards."""

import sqlalchemy as sa
from alembic import op

revision = "0011_legal_act_article_refs"
down_revision = "0010_legal_act_verification"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "legal_acts",
        sa.Column("article_refs", sa.JSON(), nullable=False, server_default="[]"),
    )


def downgrade() -> None:
    op.drop_column("legal_acts", "article_refs")
