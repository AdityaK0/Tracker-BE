"""measurable habits (kind/target/unit + logged value) and AI tracker reviews

Revision ID: j6c9e4a7b3d8
Revises: i5b8d3f6a2c7
Create Date: 2026-12-27
"""
from alembic import op
import sqlalchemy as sa

revision = "j6c9e4a7b3d8"
down_revision = "i5b8d3f6a2c7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tracker_habits", sa.Column("kind", sa.String(length=20), nullable=False, server_default="check"))
    op.add_column("tracker_habits", sa.Column("target", sa.Integer(), nullable=True))
    op.add_column("tracker_habits", sa.Column("unit", sa.String(length=20), nullable=True))
    op.add_column("tracker_progress", sa.Column("value", sa.Integer(), nullable=True))

    op.create_table(
        "tracker_reviews",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("tracker_id", sa.Integer(), nullable=False),
        sa.Column("conversation_id", sa.Integer(), nullable=True),
        sa.Column("proposal_id", sa.Integer(), nullable=True),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("period_end", sa.Date(), nullable=False),
        sa.Column("content", sa.JSON(), nullable=False),
        sa.Column("stats", sa.JSON(), nullable=False),
        sa.Column("model", sa.String(length=100), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["tracker_id"], ["trackers.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["conversation_id"], ["ai_conversations.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["proposal_id"], ["ai_proposals.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_tracker_reviews_tracker_id", "tracker_reviews", ["tracker_id"])
    op.create_index("ix_tracker_reviews_user_id", "tracker_reviews", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_tracker_reviews_user_id", table_name="tracker_reviews")
    op.drop_index("ix_tracker_reviews_tracker_id", table_name="tracker_reviews")
    op.drop_table("tracker_reviews")
    op.drop_column("tracker_progress", "value")
    op.drop_column("tracker_habits", "unit")
    op.drop_column("tracker_habits", "target")
    op.drop_column("tracker_habits", "kind")
