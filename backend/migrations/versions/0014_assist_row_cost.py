"""Claude assistant: each row's spend (assist_rows.cost_usd), for the per-row estimate

Revision ID: 0014
Revises: 0013
"""
from alembic import op
import sqlalchemy as sa

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("assist_rows", sa.Column("cost_usd", sa.Numeric(12, 6), server_default="0",
                                           nullable=False))


def downgrade() -> None:
    op.drop_column("assist_rows", "cost_usd")
