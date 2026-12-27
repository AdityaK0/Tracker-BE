"""drop telegram_links.focus_tracker_id (the bot's focus mode was removed)

Revision ID: l8e2a6c9d5f0
Revises: k7d1f5b8c4e9
Create Date: 2026-12-27
"""
from alembic import op
import sqlalchemy as sa

revision = "l8e2a6c9d5f0"
down_revision = "k7d1f5b8c4e9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("telegram_links") as batch:
        batch.drop_column("focus_tracker_id")


def downgrade() -> None:
    with op.batch_alter_table("telegram_links") as batch:
        batch.add_column(sa.Column("focus_tracker_id", sa.Integer(), nullable=True))
        batch.create_foreign_key("telegram_links_focus_tracker_id_fkey", "trackers", ["focus_tracker_id"], ["id"], ondelete="SET NULL")
