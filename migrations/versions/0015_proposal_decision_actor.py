"""Persist the reviewer who accepted or rejected a document proposal."""

import sqlalchemy as sa
from alembic import op

revision = "0015_proposal_decision_actor"
down_revision = "0014_proposal_additional_outputs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("document_change_proposals") as batch_op:
        batch_op.add_column(sa.Column("decided_by_user_id", sa.Uuid(as_uuid=True), nullable=True))
        batch_op.create_foreign_key(
            "fk_proposal_decided_by_user",
            "users",
            ["decided_by_user_id"],
            ["id"],
        )


def downgrade() -> None:
    with op.batch_alter_table("document_change_proposals") as batch_op:
        batch_op.drop_constraint("fk_proposal_decided_by_user", type_="foreignkey")
        batch_op.drop_column("decided_by_user_id")
