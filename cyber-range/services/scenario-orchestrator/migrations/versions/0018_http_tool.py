"""Routes and accounts for the HTTP tool (ADR-0024, RE-11). Additive.

``migrate.py`` fills the new columns by replaying the events afterwards.

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-22

"""
import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("research_steps", sa.Column("route", sa.Text()))
    op.add_column("research_steps", sa.Column("account", sa.Text()))
    op.create_index("ix_steps_route", "research_steps", ["arena_id", "route"])
    op.create_table(
        "http_accounts",
        sa.Column("arena_id", sa.Text(), primary_key=True),
        sa.Column("name", sa.Text(), primary_key=True),
        sa.Column("header_names", sa.Text(), nullable=False),
        sa.Column("encrypted_headers", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("http_accounts")
    op.drop_index("ix_steps_route", table_name="research_steps")
    op.drop_column("research_steps", "account")
    op.drop_column("research_steps", "route")
