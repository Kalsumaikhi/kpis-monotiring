"""Claude assistant: settings, batches, rows and usage ledger

assistant_settings is a single row (id = 1), created on first read. Deleting the chosen key
unsets it (ON DELETE SET NULL). At most one batch is queued or running at a time (partial
unique index on a constant). Statuses are plain text, as for runs.

Revision ID: 0013
Revises: 0012
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def _ts(name: str, **kw) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), **kw)


def _now(name: str) -> sa.Column:
    return _ts(name, server_default=sa.func.now(), nullable=False)


def _count(name: str) -> sa.Column:
    return sa.Column(name, sa.BigInteger(), server_default="0", nullable=False)


def upgrade() -> None:
    op.create_table(
        "assistant_settings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("credential_id", sa.BigInteger(),
                  sa.ForeignKey("credentials.id", ondelete="SET NULL")),
        sa.Column("model", sa.Text(), server_default="claude-opus-5-5", nullable=False),
        sa.Column("web_search", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("monthly_cap_usd", sa.Numeric(12, 2), server_default="20", nullable=False),
        _now("updated_at"),
        sa.CheckConstraint("id = 1", name="ck_assistant_settings_singleton"),
        sa.CheckConstraint("monthly_cap_usd >= 0", name="ck_assistant_settings_cap"),
    )
    op.create_table(
        "assist_batches",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        _now("created_at"),
        sa.Column("status", sa.Text(), server_default="draft", nullable=False),
        sa.Column("error", sa.Text()),
        sa.Column("budget_usd", sa.Numeric(12, 6)),
        sa.Column("estimate_usd", sa.Numeric(12, 6)),
        _count("input_tokens"),
        _count("output_tokens"),
        _count("search_requests"),
        sa.Column("cost_usd", sa.Numeric(12, 6), server_default="0", nullable=False),
        _ts("started_at"),
        _ts("finished_at"),
    )
    op.create_index("uq_assist_batches_one_active", "assist_batches", [sa.text("(true)")],
                    unique=True, postgresql_where="status IN ('queued', 'running')")
    op.create_index("ix_assist_batches_created_at", "assist_batches", ["created_at"])
    op.create_table(
        "assist_rows",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("batch_id", sa.BigInteger(),
                  sa.ForeignKey("assist_batches.id", ondelete="CASCADE"), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("kpi_name", sa.Text(), nullable=False),
        sa.Column("source_name", sa.Text(), nullable=False),
        sa.Column("notes", sa.Text()),
        sa.Column("status", sa.Text(), server_default="queued", nullable=False),
        sa.Column("proposal", JSONB()),
        sa.Column("test", JSONB()),
        sa.Column("advice", sa.Text()),
        sa.Column("confidence", sa.Text()),
        sa.Column("error", sa.Text()),
        _ts("added_at"),
        _now("updated_at"),
    )
    op.create_index("ix_assist_rows_batch_position", "assist_rows", ["batch_id", "position"])
    op.create_table(
        "assist_usage",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        _now("at"),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("model", sa.Text()),
        sa.Column("subject", sa.Text()),  # e.g. the source slug of an advice call
        sa.Column("cost_usd", sa.Numeric(12, 6), nullable=False),
        _count("input_tokens"),
        _count("output_tokens"),
    )
    op.create_index("ix_assist_usage_at", "assist_usage", ["at"])


def downgrade() -> None:
    op.drop_table("assist_usage")
    op.drop_table("assist_rows")
    op.drop_table("assist_batches")
    op.drop_table("assistant_settings")
