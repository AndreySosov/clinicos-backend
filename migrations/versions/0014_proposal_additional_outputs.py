"""Persist related DOCX outputs as one approval proposal."""

import sqlalchemy as sa
from alembic import op

revision = "0014_proposal_additional_outputs"
down_revision = "0013_document_regulatory_analysis_result"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "document_change_proposals",
        sa.Column("additional_outputs", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("document_change_proposals", "additional_outputs")
