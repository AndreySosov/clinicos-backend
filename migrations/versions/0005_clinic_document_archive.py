"""Allow documents to be archived without removing version history."""

import sqlalchemy as sa
from alembic import op

revision = "0005_clinic_document_archive"
down_revision = "0004_clinic_document_docx"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "clinic_documents",
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("clinic_documents", "archived_at")
