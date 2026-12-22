"""
SQLAlchemy models (ADR-0004).

Column names and types deliberately mirror the pre-ORM raw-SQL schema so an
existing SQLite file (dev stacks, the compose volume) keeps working without
conversion. Schema changes go through Alembic migrations (`migrations/`),
never through editing these models alone.
"""
from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Deployment(Base):
    __tablename__ = "deployments"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str | None] = mapped_column(Text)  # the user's friendly name
    scenario: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str | None] = mapped_column(Text)  # see states.LabStatus
    created_at: Mapped[datetime | None] = mapped_column(DateTime)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime)
    outputs: Mapped[str | None] = mapped_column(Text)  # JSON text, flat {name: value}
    error: Mapped[str | None] = mapped_column(Text)
    provider: Mapped[str | None] = mapped_column(Text)  # backend recorded at deploy
    effective_provider: Mapped[str | None] = mapped_column(Text)  # resolved backend snapshot
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)  # TTL; NULL = no expiry


class LifecycleRecipe(Base):
    __tablename__ = "lifecycle_recipes"

    deployment_id: Mapped[str] = mapped_column(Text, primary_key=True)
    digest: Mapped[str] = mapped_column(Text, nullable=False)
    encrypted_payload: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class ResetOperation(Base):
    __tablename__ = "reset_operations"
    __table_args__ = (
        UniqueConstraint("source_id", "idempotency_key", name="uq_reset_source_key"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    source_id: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    replacement_id: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False)
    # Equal to source_id while in flight and NULL when terminal. The unique
    # column is an atomic, cross-database one-reset-per-source claim.
    active_source: Mapped[str | None] = mapped_column(Text, unique=True)
    recipe_digest: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    stage: Mapped[str] = mapped_column(Text, nullable=False)
    deadline: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    result: Mapped[str | None] = mapped_column(Text)


class PocJob(Base):
    """Durable, worker-owned confined PoC execution (ADR-0014).

    Active slot columns are nullable unique leases.  Clearing them at every
    terminal transition makes admission atomic on SQLite and PostgreSQL without
    relying on process-local counters.
    """

    __tablename__ = "poc_jobs"
    __table_args__ = (
        UniqueConstraint("arena_id", "idempotency_key", name="uq_poc_arena_key"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    arena_id: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    principal: Mapped[str] = mapped_column(Text, nullable=False)
    principal_role: Mapped[str] = mapped_column(Text, nullable=False)
    binding_stance: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False)
    input_digest: Mapped[str] = mapped_column(Text, nullable=False)
    encrypted_payload: Mapped[str] = mapped_column(Text, nullable=False)
    runner_image: Mapped[str] = mapped_column(Text, nullable=False)
    runner_image_id: Mapped[str | None] = mapped_column(Text)
    target_node: Mapped[str | None] = mapped_column(Text)
    target_policy: Mapped[str | None] = mapped_column(Text)
    limits: Mapped[str] = mapped_column(Text, nullable=False)
    deadline: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    worker_claim: Mapped[str | None] = mapped_column(Text)
    cancel_requested: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    result: Mapped[str | None] = mapped_column(Text)
    cleanup_state: Mapped[str] = mapped_column(Text, nullable=False)
    cleanup_error: Mapped[str | None] = mapped_column(Text)
    active_arena_slot: Mapped[str | None] = mapped_column(Text, unique=True)
    active_global_slot: Mapped[str | None] = mapped_column(Text, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)


class BudgetGate(Base):
    """A durable lock row for system and arena admissions and stop state."""

    __tablename__ = "budget_gates"

    scope: Mapped[str] = mapped_column(Text, primary_key=True)
    account_scope: Mapped[str | None] = mapped_column(Text)
    epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    state: Mapped[str] = mapped_column(Text, nullable=False, default="open")
    reason: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class BudgetAccount(Base):
    """The scope survives replacement reset by retaining the source scope ID."""

    __tablename__ = "budget_accounts"

    arena_id: Mapped[str] = mapped_column(Text, primary_key=True)
    scope_id: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    action_cap: Mapped[int] = mapped_column(Integer, nullable=False)
    spent: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reserved: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    deadline: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class BudgetAction(Base):
    __tablename__ = "budget_actions"
    __table_args__ = (UniqueConstraint("arena_id", "action_key", name="uq_budget_action_key"),)

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    arena_id: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    scope_id: Mapped[str] = mapped_column(Text, nullable=False)
    action_key: Mapped[str] = mapped_column(Text, nullable=False)
    input_digest: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class BudgetControl(Base):
    __tablename__ = "budget_controls"

    scope: Mapped[str] = mapped_column(Text, primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(Text, primary_key=True)
    command: Mapped[str] = mapped_column(Text, nullable=False)
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class ForwardLease(Base):
    """One fixed-destination, single-stream research access lease."""

    __tablename__ = "forward_leases"
    __table_args__ = (
        UniqueConstraint("arena_id", "idempotency_key", name="uq_forward_arena_key"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    arena_id: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    principal: Mapped[str] = mapped_column(Text, nullable=False)
    principal_role: Mapped[str] = mapped_column(Text, nullable=False)
    binding_generation: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False)
    request_digest: Mapped[str] = mapped_column(Text, nullable=False)
    foothold: Mapped[str] = mapped_column(Text, nullable=False)
    target: Mapped[str] = mapped_column(Text, nullable=False)
    service_id: Mapped[str] = mapped_column(Text, nullable=False)
    segment: Mapped[str] = mapped_column(Text, nullable=False)
    port: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    stream_id: Mapped[str | None] = mapped_column(Text, unique=True)
    worker_claim: Mapped[str | None] = mapped_column(Text)
    bytes_in: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    bytes_out: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cleanup_state: Mapped[str] = mapped_column(Text, nullable=False)
    cleanup_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class ApiKey(Base):
    __tablename__ = "api_keys"

    key_hash: Mapped[str] = mapped_column(Text, primary_key=True)  # SHA-256 only
    name: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime)
    revoked: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )


class ModelConnection(Base):
    """An operator's bring-your-own model credential (provider + model + API key),
    bound to the operator principal (``owner`` is the PK — one current connection
    per operator).

    Security-by-design: the API key is stored **Fernet-encrypted at rest**
    (``crypto.encrypt_secret``) in ``encrypted_key``; only a non-secret last-4
    hint (``key_last4``) is kept in clear for masked display. The plaintext key
    is never logged and never returned over the API — it is decrypted only
    in-process when an *activator* (scenario generator / agent-stance launch)
    needs it. ``status`` is ``standby`` while configured-but-idle ("active but
    waiting") and flips to ``active`` when a feature is using the connection.
    """

    __tablename__ = "model_connections"

    owner: Mapped[str] = mapped_column(Text, primary_key=True)  # Principal.name
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    encrypted_key: Mapped[str] = mapped_column(Text, nullable=False)  # Fernet ciphertext
    key_last4: Mapped[str | None] = mapped_column(Text)  # display hint only
    # Per-connection OpenAI-compatible base URL (OpenRouter/HF/vLLM/self-hosted) —
    # overrides the provider preset + NIDAVELLIR_MODEL_BASE_URL. Non-secret (P3-4).
    base_url: Mapped[str | None] = mapped_column(Text)
    # Operator-approved static request headers (MODEL-R1), Fernet-encrypted JSON
    # exactly like encrypted_key. Values never leave the database in clear;
    # only sorted header names + a digest are surfaced (see _mc_masked).
    encrypted_headers: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="standby", server_default="standby"
    )
    created_at: Mapped[datetime | None] = mapped_column(DateTime)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime)


class CopilotChat(Base):
    """One operator's copilot conversation (ADR-0020). Owner-scoped: only the
    operator who started it can read, continue or delete it."""

    __tablename__ = "copilot_chats"
    __table_args__ = (Index("ix_copilot_chats_owner_updated", "owner", "updated_at"),)

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    owner: Mapped[str] = mapped_column(Text, nullable=False)  # Principal.name
    title: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class CopilotMessage(Base):
    """A message in a copilot chat: the operator's text, a lookup the server
    ran, the model's answer, or a proposal waiting for the operator (ADR-0020).
    ``data`` is JSON text (lookup name/args, proposal and its state)."""

    __tablename__ = "copilot_messages"
    __table_args__ = (Index("ix_copilot_messages_chat_id", "chat_id", "id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(Text, nullable=False)  # user|lookup|assistant|proposal
    text: Mapped[str | None] = mapped_column(Text)
    data: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class Event(Base):
    """Append-only audit stream: lab state transitions and admin actions.

    `lab_id` is intentionally NOT a foreign key — the audit trail must
    survive the lab record being deleted from the archive.
    """

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    lab_id: Mapped[str] = mapped_column(Text, index=True, nullable=False)
    ts: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    actor: Mapped[str] = mapped_column(Text, nullable=False)  # api key name / "worker"
    type: Mapped[str] = mapped_column(Text, nullable=False)  # created|status|record_deleted
    payload: Mapped[str | None] = mapped_column(Text)  # JSON text

    # FR-08: session-list and lost-capture queries filter by type (and lab) and
    # order by id; migration 0011 creates the same indexes on deployed databases.
    __table_args__ = (
        Index("ix_events_lab_type_id", "lab_id", "type", "id"),
        Index("ix_events_type_id", "type", "id"),
    )


# --- Research records (ADR-0021, RE-01) ---------------------------------------
# These rows are a projection of the append-only events: ``projection.py`` writes
# them in the transaction that appends the event, and can rebuild them all from
# the stream. Nothing else writes them.


class Campaign(Base):
    """The owner of a research effort. Arenas are places where some of it ran."""

    __tablename__ = "campaigns"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    product: Mapped[str] = mapped_column(Text, nullable=False)
    note: Mapped[str | None] = mapped_column(Text)
    # The deduplication lineage arenas named before campaigns owned research
    # ("program:<name>" or "scenario:<id>"); one campaign per lineage.
    lineage: Mapped[str | None] = mapped_column(Text, unique=True)
    research_mode: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                               server_default="0")
    created_by: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class CampaignArena(Base):
    """An arena belongs to at most one campaign, and joins it once."""

    __tablename__ = "campaign_arenas"

    arena_id: Mapped[str] = mapped_column(Text, primary_key=True)
    campaign_id: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    source: Mapped[str] = mapped_column(Text, nullable=False)  # launch|reset|operator|import|…
    joined_by: Mapped[str] = mapped_column(Text, nullable=False)
    joined_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class Hypothesis(Base):
    """``id`` is the event that registered it. ``scope`` is the campaign id, or
    ``arena:<id>`` while the arena has no campaign; ``key`` is unique within it."""

    __tablename__ = "hypotheses"
    __table_args__ = (
        UniqueConstraint("scope", "key", name="uq_hypothesis_scope_key"),
        Index("ix_hypotheses_arena", "arena_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    scope: Mapped[str] = mapped_column(Text, nullable=False)
    key: Mapped[str] = mapped_column(Text, nullable=False)
    campaign_id: Mapped[str | None] = mapped_column(Text)
    arena_id: Mapped[str] = mapped_column(Text, nullable=False)  # where it was registered
    contract_id: Mapped[str] = mapped_column(Text, nullable=False)
    contract: Mapped[str] = mapped_column(Text, nullable=False)  # JSON text
    contract_digest: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, nullable=False)  # open|tested
    outcome: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text)
    probe_budget: Mapped[int] = mapped_column(Integer, nullable=False)
    probes_used: Mapped[int] = mapped_column(Integer, nullable=False)
    registered_by: Mapped[str] = mapped_column(Text, nullable=False)
    registered_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    tested_by: Mapped[str | None] = mapped_column(Text)
    tested_at: Mapped[datetime | None] = mapped_column(DateTime)


class Finding(Base):
    """What lists, joins and deduplication need; the report itself stays in the
    immutable ``finding`` event named by ``event_id``."""

    __tablename__ = "findings"
    __table_args__ = (
        Index("ix_findings_arena", "arena_id"),
        Index("ix_findings_campaign", "campaign_id", "event_id"),
        Index("ix_findings_research_key", "research_key"),
        Index("ix_findings_fingerprint", "fingerprint"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    event_id: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    arena_id: Mapped[str] = mapped_column(Text, nullable=False)
    campaign_id: Mapped[str | None] = mapped_column(Text)
    research_key: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str | None] = mapped_column(Text)
    cwe: Mapped[str | None] = mapped_column(Text)
    severity: Mapped[str | None] = mapped_column(Text)
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    manual: Mapped[int] = mapped_column(Integer, nullable=False)
    lineage: Mapped[str | None] = mapped_column(Text)
    fingerprint: Mapped[str | None] = mapped_column(Text)
    relation: Mapped[str | None] = mapped_column(Text)
    operator_verdict: Mapped[str | None] = mapped_column(Text)
    hypothesis_id: Mapped[int | None] = mapped_column(Integer)  # hypotheses.id
    reported_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class FindingEvidence(Base):
    """A stored artifact a finding cites, and what for."""

    __tablename__ = "finding_evidence"

    finding_id: Mapped[str] = mapped_column(Text, primary_key=True)
    digest: Mapped[str] = mapped_column(Text, primary_key=True)
    role: Mapped[str] = mapped_column(Text, primary_key=True)
    arena_id: Mapped[str] = mapped_column(Text, nullable=False)


class ResearchStep(Base):
    """One action taken in an arena, by whom, for which hypothesis, and what it
    produced (RE-02). ``id`` is the event that recorded it. Bodies are not here:
    ``digest`` names them in the content store and ``job_id`` names the PoC job."""

    __tablename__ = "research_steps"
    __table_args__ = (
        Index("ix_steps_arena_tool", "arena_id", "tool", "id"),
        Index("ix_steps_campaign", "campaign_id", "id"),
        Index("ix_steps_hypothesis", "hypothesis_id", "id"),
        Index("ix_steps_route", "arena_id", "route"),
        Index("ix_steps_digest", "digest"),
        Index("ix_steps_job", "job_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    arena_id: Mapped[str] = mapped_column(Text, nullable=False)
    campaign_id: Mapped[str | None] = mapped_column(Text)
    hypothesis_id: Mapped[int | None] = mapped_column(Integer)  # hypotheses.id
    # How the hypothesis is known: cited | linked | span | probe_order; or why it is
    # not: none (the action named none) | unrecorded (written before it was kept).
    basis: Mapped[str] = mapped_column(Text, nullable=False)
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    actor_kind: Mapped[str] = mapped_column(Text, nullable=False)  # agent | human
    tool: Mapped[str] = mapped_column(Text, nullable=False)  # http|exec|browser|poc|file|code
    node: Mapped[str | None] = mapped_column(Text)
    method: Mapped[str | None] = mapped_column(Text)
    target: Mapped[str | None] = mapped_column(Text)  # path, or the start of a command
    result: Mapped[str] = mapped_column(Text, nullable=False)  # ok | failed | running
    status: Mapped[int | None] = mapped_column(Integer)  # HTTP status or exit code
    response_bytes: Mapped[int | None] = mapped_column(Integer)
    elapsed_ms: Mapped[int | None] = mapped_column(Integer)
    route: Mapped[str | None] = mapped_column(Text)  # HTTP path with its ids folded
    account: Mapped[str | None] = mapped_column(Text)  # whom the request was sent as
    digest: Mapped[str | None] = mapped_column(Text)
    job_id: Mapped[str | None] = mapped_column(Text)
    replay_of: Mapped[str | None] = mapped_column(Text)
    at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class CampaignSource(Base):
    """A commit of a read-only checkout pinned to a campaign (RE-04). ``id`` is the
    event that pinned it. Pinning again under the same name keeps the older row."""

    __tablename__ = "campaign_sources"
    __table_args__ = (Index("ix_sources_campaign", "campaign_id", "name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    campaign_id: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    checkout: Mapped[str] = mapped_column(Text, nullable=False)  # directory, below the mount
    commit_sha: Mapped[str] = mapped_column(Text, nullable=False)
    requested_ref: Mapped[str] = mapped_column(Text, nullable=False)
    files: Mapped[int] = mapped_column(Integer, nullable=False)
    rule_pack: Mapped[str | None] = mapped_column(Text)
    current: Mapped[int] = mapped_column(Integer, nullable=False)
    pinned_by: Mapped[str] = mapped_column(Text, nullable=False)
    pinned_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class CodeFile(Base):
    """A file opened through Nidavellir: which version, which lines, by whom."""

    __tablename__ = "code_files"

    campaign_id: Mapped[str] = mapped_column(Text, primary_key=True)
    source: Mapped[str] = mapped_column(Text, primary_key=True)
    path: Mapped[str] = mapped_column(Text, primary_key=True)
    blob: Mapped[str] = mapped_column(Text, nullable=False)
    commit_sha: Mapped[str] = mapped_column(Text, nullable=False)
    total_lines: Mapped[int] = mapped_column(Integer, nullable=False)
    ranges: Mapped[str] = mapped_column(Text, nullable=False)  # JSON [[start, end], ...]
    by_agent: Mapped[int] = mapped_column(Integer, nullable=False)
    by_human: Mapped[int] = mapped_column(Integer, nullable=False)
    last_actor: Mapped[str] = mapped_column(Text, nullable=False)
    last_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class Knowledge(Base):
    """What a campaign knows (RE-05). ``id`` is the event that recorded it."""

    __tablename__ = "knowledge"
    __table_args__ = (
        UniqueConstraint("campaign_id", "digest", name="uq_knowledge_digest"),
        Index("ix_knowledge_campaign", "campaign_id", "state", "kind"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    campaign_id: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)  # fact|dead_end|decision|note
    state: Mapped[str] = mapped_column(Text, nullable=False)  # claim|confirmed|rejected|replaced
    title: Mapped[str] = mapped_column(Text, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    search_text: Mapped[str] = mapped_column(Text, nullable=False)
    digest: Mapped[str] = mapped_column(Text, nullable=False)
    author: Mapped[str] = mapped_column(Text, nullable=False)
    author_kind: Mapped[str] = mapped_column(Text, nullable=False)  # agent|human|import
    arena_id: Mapped[str | None] = mapped_column(Text)
    hypothesis_id: Mapped[int | None] = mapped_column(Integer)  # hypotheses.id
    steps: Mapped[str] = mapped_column(Text, nullable=False)  # JSON [research_steps.id, ...]
    source_file: Mapped[str | None] = mapped_column(Text)  # of an imported note
    source_heading: Mapped[str | None] = mapped_column(Text)
    replaced_by: Mapped[int | None] = mapped_column(Integer)
    recorded_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    reviewed_by: Mapped[str | None] = mapped_column(Text)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)
    review_note: Mapped[str | None] = mapped_column(Text)


class KnowledgeCite(Base):
    """A place in the code an entry rests on, and whether the file changed since."""

    __tablename__ = "knowledge_cites"
    __table_args__ = (Index("ix_knowledge_cites_path", "source", "path"),)

    knowledge_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    position: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    path: Mapped[str] = mapped_column(Text, nullable=False)
    commit_sha: Mapped[str] = mapped_column(Text, nullable=False)
    blob: Mapped[str] = mapped_column(Text, nullable=False)
    start_line: Mapped[int | None] = mapped_column(Integer)
    end_line: Mapped[int | None] = mapped_column(Integer)
    symbol: Mapped[str | None] = mapped_column(Text)
    stale: Mapped[int] = mapped_column(Integer, nullable=False)
    stale_since: Mapped[datetime | None] = mapped_column(DateTime)


class HttpAccount(Base):
    """The credentials of one user of an arena's target (RE-11). Values are encrypted
    and never leave the server; this is not evidence and is not in the events."""

    __tablename__ = "http_accounts"

    arena_id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text, primary_key=True)
    header_names: Mapped[str] = mapped_column(Text, nullable=False)
    encrypted_headers: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)  # a digest, or "typed"
    created_by: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class Direction(Base):
    """One message between the operator and the agents of a campaign or arena (RE-06).
    ``id`` is the event that recorded it."""

    __tablename__ = "directions"
    __table_args__ = (
        Index("ix_directions_campaign", "campaign_id", "state", "id"),
        Index("ix_directions_arena", "arena_id", "state", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    campaign_id: Mapped[str | None] = mapped_column(Text)
    arena_id: Mapped[str | None] = mapped_column(Text)  # null: every arena of the campaign
    agent: Mapped[str | None] = mapped_column(Text)  # null: every agent there
    author: Mapped[str] = mapped_column(Text, nullable=False)
    author_kind: Mapped[str] = mapped_column(Text, nullable=False)  # human | agent
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    hypothesis_id: Mapped[int | None] = mapped_column(Integer)  # hypotheses.id
    step_id: Mapped[int | None] = mapped_column(Integer)  # research_steps.id
    reply_to: Mapped[int | None] = mapped_column(Integer)
    # The furthest any receiver got: sent | delivered | acknowledged | done.
    state: Mapped[str] = mapped_column(Text, nullable=False)
    sent_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    closed_by: Mapped[str | None] = mapped_column(Text)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime)


class DirectionReceipt(Base):
    """How far one agent got with one message, and what it answered."""

    __tablename__ = "direction_receipts"

    direction_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent: Mapped[str] = mapped_column(Text, primary_key=True)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    reply: Mapped[str | None] = mapped_column(Text)
    delivered_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class AgentBinding(Base):
    """The newest grant of one agent on one arena, with its pause and revoke."""

    __tablename__ = "agent_bindings"

    arena_id: Mapped[str] = mapped_column(Text, primary_key=True)
    agent_name: Mapped[str] = mapped_column(Text, primary_key=True)
    grant_event_id: Mapped[int] = mapped_column(Integer, nullable=False)
    granted_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    grant_payload: Mapped[str] = mapped_column(Text, nullable=False)  # JSON text, the grant's payload
    paused: Mapped[int] = mapped_column(Integer, nullable=False)
    revoked: Mapped[int] = mapped_column(Integer, nullable=False)


class ProjectionState(Base):
    """Which projection version filled the tables above, and from how much."""

    __tablename__ = "projection_state"

    name: Mapped[str] = mapped_column(Text, primary_key=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    events: Mapped[int] = mapped_column(Integer, nullable=False)
    rebuilt_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class AgentBuild(Base):
    __tablename__ = "agent_builds"
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[str] = mapped_column(Text, nullable=False)
    digest: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    driver: Mapped[str] = mapped_column(Text, nullable=False)
    config: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class EvalChallenge(Base):
    __tablename__ = "eval_challenges"
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[str] = mapped_column(Text, nullable=False)
    scenario: Mapped[str] = mapped_column(Text, nullable=False)
    source_arena_id: Mapped[str] = mapped_column(Text, nullable=False)
    recipe_digest: Mapped[str] = mapped_column(Text, nullable=False)
    validator_version: Mapped[str] = mapped_column(Text, nullable=False)
    label: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class EvalSuite(Base):
    __tablename__ = "eval_suites"
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[str] = mapped_column(Text, nullable=False)
    challenge_ids: Mapped[str] = mapped_column(Text, nullable=False)
    seeds: Mapped[str] = mapped_column(Text, nullable=False)
    action_cap: Mapped[int] = mapped_column(Integer, nullable=False)
    deadline_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class Evaluation(Base):
    __tablename__ = "evaluations"
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    suite_id: Mapped[str] = mapped_column(Text, nullable=False)
    baseline_id: Mapped[str] = mapped_column(Text, nullable=False)
    candidate_id: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class EvalRun(Base):
    __tablename__ = "eval_runs"
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    evaluation_id: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    build_id: Mapped[str] = mapped_column(Text, nullable=False)
    challenge_id: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)


class EvalTrial(Base):
    __tablename__ = "eval_trials"
    __table_args__ = (UniqueConstraint("run_id", "seed", name="uq_eval_run_seed"),)
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    run_id: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    evaluation_id: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    seed: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    arena_id: Mapped[str | None] = mapped_column(Text, unique=True)
    starting_digest: Mapped[str | None] = mapped_column(Text)
    result: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    worker_claim: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class Span(Base):
    """One action by a human, agent or the system (ADR-0018, OBS-01).

    Written only by the orchestrator. Previews are redacted at write time; full
    payloads stay in their content-addressed stores and are linked by digest.
    """

    __tablename__ = "spans"
    __table_args__ = (
        Index("ix_spans_arena_id_id", "arena_id", "id"),
        Index("ix_spans_trace_id", "trace_id"),
        Index("ix_spans_trial_id", "trial_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    span_id: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    trace_id: Mapped[str] = mapped_column(Text, nullable=False)
    parent_span_id: Mapped[str | None] = mapped_column(Text)
    arena_id: Mapped[str | None] = mapped_column(Text)
    evaluation_id: Mapped[str | None] = mapped_column(Text)
    trial_id: Mapped[str | None] = mapped_column(Text)
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    actor_kind: Mapped[str] = mapped_column(Text, nullable=False)
    stance: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    error_class: Mapped[str | None] = mapped_column(Text)
    input_digest: Mapped[str | None] = mapped_column(Text)
    output_digest: Mapped[str | None] = mapped_column(Text)
    input_preview: Mapped[str | None] = mapped_column(Text)
    output_preview: Mapped[str | None] = mapped_column(Text)
    attrs: Mapped[str | None] = mapped_column(Text)  # JSON text
    visibility: Mapped[str] = mapped_column(Text, nullable=False)
