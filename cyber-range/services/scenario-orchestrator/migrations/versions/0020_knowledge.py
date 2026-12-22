"""What a campaign knows, with its citations of the code (ADR-0026, RE-05). Additive.

Two empty tables and an index on one of them. Only events recorded from now on fill
them, so nothing is replayed.

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-22

"""
import sqlalchemy as sa
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "knowledge",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        *[sa.Column(name, sa.Text(), nullable=False) for name in (
            "campaign_id", "kind", "state", "title", "body", "search_text", "digest", "author",
            "author_kind")],
        sa.Column("arena_id", sa.Text()),
        sa.Column("hypothesis_id", sa.Integer()),
        sa.Column("steps", sa.Text(), nullable=False),
        sa.Column("source_file", sa.Text()),
        sa.Column("source_heading", sa.Text()),
        sa.Column("replaced_by", sa.Integer()),
        sa.Column("recorded_at", sa.DateTime(), nullable=False),
        sa.Column("reviewed_by", sa.Text()),
        sa.Column("reviewed_at", sa.DateTime()),
        sa.Column("review_note", sa.Text()),
        sa.UniqueConstraint("campaign_id", "digest", name="uq_knowledge_digest"),
    )
    op.create_index("ix_knowledge_campaign", "knowledge", ["campaign_id", "state", "kind"])
    op.create_table(
        "knowledge_cites",
        sa.Column("knowledge_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("position", sa.Integer(), primary_key=True, autoincrement=False),
        *[sa.Column(name, sa.Text(), nullable=False) for name in (
            "source", "path", "commit_sha", "blob")],
        sa.Column("start_line", sa.Integer()),
        sa.Column("end_line", sa.Integer()),
        sa.Column("symbol", sa.Text()),
        sa.Column("stale", sa.Integer(), nullable=False),
        sa.Column("stale_since", sa.DateTime()),
    )
    op.create_index("ix_knowledge_cites_path", "knowledge_cites", ["source", "path"])
    if op.get_bind().dialect.name == "postgresql":  # as knowledge.FTS
        op.execute("CREATE INDEX ix_knowledge_search ON knowledge USING gin "
                   "(to_tsvector('simple', regexp_replace(search_text, "
                   "'[^[:alnum:]_]+', ' ', 'g')))")


def downgrade() -> None:
    op.drop_table("knowledge_cites")
    op.drop_table("knowledge")
