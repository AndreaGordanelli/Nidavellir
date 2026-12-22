"""Messages between the operator and agents (ADR-0023, RE-06). Additive: two tables.

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-22

"""
import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "directions",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("campaign_id", sa.Text()),
        sa.Column("arena_id", sa.Text()),
        sa.Column("agent", sa.Text()),
        sa.Column("author", sa.Text(), nullable=False),
        sa.Column("author_kind", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("hypothesis_id", sa.Integer()),
        sa.Column("step_id", sa.Integer()),
        sa.Column("reply_to", sa.Integer()),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("sent_at", sa.DateTime(), nullable=False),
        sa.Column("closed_by", sa.Text()),
        sa.Column("closed_at", sa.DateTime()),
    )
    op.create_index("ix_directions_campaign", "directions", ["campaign_id", "state", "id"])
    op.create_index("ix_directions_arena", "directions", ["arena_id", "state", "id"])
    op.create_table(
        "direction_receipts",
        sa.Column("direction_id", sa.Integer(), primary_key=True),
        sa.Column("agent", sa.Text(), primary_key=True),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("reply", sa.Text()),
        sa.Column("delivered_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("direction_receipts")
    op.drop_table("directions")
