"""Every step linked to its hypothesis (ADR-0022, RE-02).

Additive: two tables and one nullable column. ``migrate.py`` fills them from the
recorded events after the schema step.

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-22

"""
import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("findings", sa.Column("hypothesis_id", sa.Integer()))
    op.create_table(
        "finding_evidence",
        sa.Column("finding_id", sa.Text(), primary_key=True),
        sa.Column("digest", sa.Text(), primary_key=True),
        sa.Column("role", sa.Text(), primary_key=True),
        sa.Column("arena_id", sa.Text(), nullable=False),
    )
    op.create_table(
        "research_steps",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("arena_id", sa.Text(), nullable=False),
        sa.Column("campaign_id", sa.Text()),
        sa.Column("hypothesis_id", sa.Integer()),
        sa.Column("basis", sa.Text(), nullable=False),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("actor_kind", sa.Text(), nullable=False),
        sa.Column("tool", sa.Text(), nullable=False),
        sa.Column("node", sa.Text()),
        sa.Column("method", sa.Text()),
        sa.Column("target", sa.Text()),
        sa.Column("result", sa.Text(), nullable=False),
        sa.Column("status", sa.Integer()),
        sa.Column("response_bytes", sa.Integer()),
        sa.Column("elapsed_ms", sa.Integer()),
        sa.Column("digest", sa.Text()),
        sa.Column("job_id", sa.Text()),
        sa.Column("replay_of", sa.Text()),
        sa.Column("at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_steps_arena_tool", "research_steps", ["arena_id", "tool", "id"])
    op.create_index("ix_steps_campaign", "research_steps", ["campaign_id", "id"])
    op.create_index("ix_steps_hypothesis", "research_steps", ["hypothesis_id", "id"])
    op.create_index("ix_steps_digest", "research_steps", ["digest"])
    op.create_index("ix_steps_job", "research_steps", ["job_id"])


def downgrade() -> None:
    op.drop_table("research_steps")
    op.drop_table("finding_evidence")
    op.drop_column("findings", "hypothesis_id")
