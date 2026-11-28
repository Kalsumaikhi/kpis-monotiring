"""runs.keyed: the run was fetched with the source's key

The first fetched run that sends a key is a silent key baseline when no earlier successful
run of the source was keyed (Plan 3b M9: a key stored before its connector declared
credential_hosts). No backfill: no connector declared credential_hosts before this revision,
so no earlier run sent a source key.

Revision ID: 0012
Revises: 0011
"""
from alembic import op
import sqlalchemy as sa

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("keyed", sa.Boolean(), nullable=False,
                                    server_default=sa.text("false")))


def downgrade() -> None:
    op.drop_column("runs", "keyed")
