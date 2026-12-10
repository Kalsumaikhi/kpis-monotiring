"""Claude assistant: remember that the web search tool was refused for the key/org
(assistant_settings.web_search_unavailable_at)

Revision ID: 0015
Revises: 0014
"""
from alembic import op
import sqlalchemy as sa

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("assistant_settings",
                  sa.Column("web_search_unavailable_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("assistant_settings", "web_search_unavailable_at")
