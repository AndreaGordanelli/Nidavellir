"""Pinned sources and the map of opened files (ADR-0025, RE-04). Additive.

Two empty tables. Only events recorded from now on fill them, so nothing is replayed.

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-22

"""
import sqlalchemy as sa
from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "campaign_sources",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("campaign_id", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("checkout", sa.Text(), nullable=False),
        sa.Column("commit_sha", sa.Text(), nullable=False),
        sa.Column("requested_ref", sa.Text(), nullable=False),
        sa.Column("files", sa.Integer(), nullable=False),
        sa.Column("rule_pack", sa.Text()),
        sa.Column("current", sa.Integer(), nullable=False),
        sa.Column("pinned_by", sa.Text(), nullable=False),
        sa.Column("pinned_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_sources_campaign", "campaign_sources", ["campaign_id", "name"])
    op.create_table(
        "code_files",
        sa.Column("campaign_id", sa.Text(), primary_key=True),
        sa.Column("source", sa.Text(), primary_key=True),
        sa.Column("path", sa.Text(), primary_key=True),
        sa.Column("blob", sa.Text(), nullable=False),
        sa.Column("commit_sha", sa.Text(), nullable=False),
        sa.Column("total_lines", sa.Integer(), nullable=False),
        sa.Column("ranges", sa.Text(), nullable=False),
        sa.Column("by_agent", sa.Integer(), nullable=False),
        sa.Column("by_human", sa.Integer(), nullable=False),
        sa.Column("last_actor", sa.Text(), nullable=False),
        sa.Column("last_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("code_files")
    op.drop_index("ix_sources_campaign", table_name="campaign_sources")
    op.drop_table("campaign_sources")
