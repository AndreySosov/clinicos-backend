"""Store prepared and approved DOCX artifacts with clinic document versions."""

import sqlalchemy as sa
from alembic import op

revision = "0004_clinic_document_docx"
down_revision = "0003_clinic_document_changes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("clinic_document_versions", sa.Column("docx_path", sa.String(2000)))
    op.add_column("clinic_document_versions", sa.Column("docx_sha256", sa.String(64)))
    op.add_column("document_change_proposals", sa.Column("prepared_docx_path", sa.String(2000)))
    op.add_column("document_change_proposals", sa.Column("prepared_docx_sha256", sa.String(64)))


def downgrade() -> None:
    op.drop_column("document_change_proposals", "prepared_docx_sha256")
    op.drop_column("document_change_proposals", "prepared_docx_path")
    op.drop_column("clinic_document_versions", "docx_sha256")
    op.drop_column("clinic_document_versions", "docx_path")
