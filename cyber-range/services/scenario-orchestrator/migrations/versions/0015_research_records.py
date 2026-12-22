"""Research records owned by campaigns (ADR-0021, RE-01).

Additive: six new tables, no change to an existing one. They are a projection of
the ``events`` table; ``migrate.py`` fills them after the schema step, so an
adopted (unversioned) database takes the same path as an upgraded one.

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-22

"""
import sqlalchemy as sa
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "campaigns",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("product", sa.Text(), nullable=False),
        sa.Column("note", sa.Text()),
        sa.Column("lineage", sa.Text(), unique=True),
        sa.Column("research_mode", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "campaign_arenas",
        sa.Column("arena_id", sa.Text(), primary_key=True),
        sa.Column("campaign_id", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("joined_by", sa.Text(), nullable=False),
        sa.Column("joined_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_campaign_arenas_campaign_id", "campaign_arenas", ["campaign_id"])
    op.create_table(
        "hypotheses",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("campaign_id", sa.Text()),
        sa.Column("arena_id", sa.Text(), nullable=False),
        sa.Column("contract_id", sa.Text(), nullable=False),
        sa.Column("contract", sa.Text(), nullable=False),
        sa.Column("contract_digest", sa.Text()),
        sa.Column("source", sa.Text()),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("outcome", sa.Text()),
        sa.Column("note", sa.Text()),
        sa.Column("probe_budget", sa.Integer(), nullable=False),
        sa.Column("probes_used", sa.Integer(), nullable=False),
        sa.Column("registered_by", sa.Text(), nullable=False),
        sa.Column("registered_at", sa.DateTime(), nullable=False),
        sa.Column("tested_by", sa.Text()),
        sa.Column("tested_at", sa.DateTime()),
        sa.UniqueConstraint("scope", "key", name="uq_hypothesis_scope_key"),
    )
    op.create_index("ix_hypotheses_arena", "hypotheses", ["arena_id"])
    op.create_table(
        "findings",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("event_id", sa.Integer(), nullable=False, unique=True),
        sa.Column("arena_id", sa.Text(), nullable=False),
        sa.Column("campaign_id", sa.Text()),
        sa.Column("research_key", sa.Text(), nullable=False),
        sa.Column("title", sa.Text()),
        sa.Column("cwe", sa.Text()),
        sa.Column("severity", sa.Text()),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("manual", sa.Integer(), nullable=False),
        sa.Column("lineage", sa.Text()),
        sa.Column("fingerprint", sa.Text()),
        sa.Column("relation", sa.Text()),
        sa.Column("operator_verdict", sa.Text()),
        sa.Column("reported_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_findings_arena", "findings", ["arena_id"])
    op.create_index("ix_findings_campaign", "findings", ["campaign_id", "event_id"])
    op.create_index("ix_findings_research_key", "findings", ["research_key"])
    op.create_index("ix_findings_fingerprint", "findings", ["fingerprint"])
    op.create_table(
        "agent_bindings",
        sa.Column("arena_id", sa.Text(), primary_key=True),
        sa.Column("agent_name", sa.Text(), primary_key=True),
        sa.Column("grant_event_id", sa.Integer(), nullable=False),
        sa.Column("granted_at", sa.DateTime(), nullable=False),
        sa.Column("grant_payload", sa.Text(), nullable=False),
        sa.Column("paused", sa.Integer(), nullable=False),
        sa.Column("revoked", sa.Integer(), nullable=False),
    )
    op.create_table(
        "projection_state",
        sa.Column("name", sa.Text(), primary_key=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("events", sa.Integer(), nullable=False),
        sa.Column("rebuilt_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    for table in ("projection_state", "agent_bindings", "findings", "hypotheses",
                  "campaign_arenas", "campaigns"):
        op.drop_table(table)
