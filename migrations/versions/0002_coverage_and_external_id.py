"""Track verified archive coverage and uniquely identify source publications."""

import sqlalchemy as sa
from alembic import op

revision = "0002_coverage_and_external_id"
down_revision = "0001_regulations_core"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "regulation_source_checks",
        sa.Column("coverage_start", sa.Date(), nullable=True),
    )
    op.add_column(
        "regulation_source_checks",
        sa.Column("coverage_through", sa.Date(), nullable=True),
    )
    op.add_column(
        "regulation_source_checks",
        sa.Column(
            "coverage_state",
            sa.String(length=40),
            nullable=False,
            server_default="not_reported",
        ),
    )
    op.add_column(
        "regulation_source_checks",
        sa.Column("coverage_message", sa.String(length=1000), nullable=True),
    )
    with op.batch_alter_table("regulation_publications") as batch_op:
        batch_op.create_unique_constraint(
            "uq_publication_source_external_id", ["source_name", "external_id"]
        )


def downgrade() -> None:
    with op.batch_alter_table("regulation_publications") as batch_op:
        batch_op.drop_constraint("uq_publication_source_external_id", type_="unique")
    op.drop_column("regulation_source_checks", "coverage_message")
    op.drop_column("regulation_source_checks", "coverage_state")
    op.drop_column("regulation_source_checks", "coverage_through")
    op.drop_column("regulation_source_checks", "coverage_start")
