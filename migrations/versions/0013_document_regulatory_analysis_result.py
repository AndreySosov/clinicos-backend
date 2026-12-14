"""Persist validated content analysis on the immutable document version."""

import sqlalchemy as sa
from alembic import op

revision = "0013_document_regulatory_analysis_result"
down_revision = "0012_document_regulatory_links"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "clinic_document_versions",
        sa.Column("regulatory_analysis_result", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("clinic_document_versions", "regulatory_analysis_result")
