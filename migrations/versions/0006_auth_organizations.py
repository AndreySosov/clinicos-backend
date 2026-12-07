"""Add organizations, users, sessions, and document tenant ownership."""

from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from alembic import op
from sqlalchemy.types import Uuid

revision = "0006_auth_organizations"
down_revision = "0005_clinic_document_archive"
branch_labels = None
depends_on = None

DEFAULT_ORGANIZATION_ID = UUID("00000000-0000-0000-0000-000000000001")


def upgrade() -> None:
    op.create_table(
        "organizations",
        sa.Column("id", Uuid(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(300), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.bulk_insert(
        sa.table(
            "organizations",
            sa.column("id", Uuid(as_uuid=True)),
            sa.column("name", sa.String()),
            sa.column("created_at", sa.DateTime(timezone=True)),
        ),
        [
            {
                "id": DEFAULT_ORGANIZATION_ID,
                "name": "ClinicOS Demo",
                "created_at": datetime.now(UTC),
            }
        ],
    )
    op.create_table(
        "users",
        sa.Column("id", Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            Uuid(as_uuid=True),
            sa.ForeignKey("organizations.id"),
            nullable=False,
        ),
        sa.Column("email", sa.String(320), nullable=False, unique=True),
        sa.Column("password_hash", sa.String(500), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_users_organization_id", "users", ["organization_id"])
    op.create_table(
        "auth_sessions",
        sa.Column("id", Uuid(as_uuid=True), primary_key=True),
        sa.Column("user_id", Uuid(as_uuid=True), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("token_sha256", sa.String(64), nullable=False, unique=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_auth_sessions_user_id", "auth_sessions", ["user_id"])

    op.add_column(
        "clinic_documents",
        sa.Column("organization_id", Uuid(as_uuid=True), nullable=True),
    )
    op.execute(
        sa.text("UPDATE clinic_documents SET organization_id = :organization_id").bindparams(
            sa.bindparam(
                "organization_id",
                value=DEFAULT_ORGANIZATION_ID,
                type_=Uuid(as_uuid=True),
            )
        )
    )
    with op.batch_alter_table("clinic_documents") as batch_op:
        batch_op.alter_column("organization_id", nullable=False)
        batch_op.create_foreign_key(
            "fk_clinic_documents_organization_id",
            "organizations",
            ["organization_id"],
            ["id"],
        )
        batch_op.create_index("ix_clinic_documents_organization_id", ["organization_id"])


def downgrade() -> None:
    with op.batch_alter_table("clinic_documents") as batch_op:
        batch_op.drop_index("ix_clinic_documents_organization_id")
        batch_op.drop_constraint("fk_clinic_documents_organization_id", type_="foreignkey")
        batch_op.drop_column("organization_id")
    op.drop_index("ix_auth_sessions_user_id", table_name="auth_sessions")
    op.drop_table("auth_sessions")
    op.drop_index("ix_users_organization_id", table_name="users")
    op.drop_table("users")
    op.drop_table("organizations")
