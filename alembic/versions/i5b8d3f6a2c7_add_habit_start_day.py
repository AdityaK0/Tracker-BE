"""add start_day to tracker habits

Habits added to a running tracker count only from the day they were added, so
earlier (locked) days aren't scored as misses for them.

Revision ID: i5b8d3f6a2c7
Revises: h4a7c2e9d5f1
Create Date: 2026-12-24
"""
from alembic import op
import sqlalchemy as sa

revision = "i5b8d3f6a2c7"
down_revision = "h4a7c2e9d5f1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tracker_habits",
        sa.Column("start_day", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("tracker_habits", "start_day")
