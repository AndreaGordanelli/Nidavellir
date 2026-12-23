export type Workspace = "research" | "benchmark" | "range";
export type Theme = "day" | "night";
export type Session = {
  id: string;
  name: string;
  status: string;
  scenario: string;
  expires_at: string | null;
  provider: string;
  nodes: { name: string; foothold: boolean }[];
};
export type Finding = {
  id: string | null;
  title: string;
  arena_id: string | null;
  arena_name: string;
  arena_known: boolean;
  verdict: string;
};
export type ResearchData = {
  sessions: Session[];
  review: Finding[];
  observed_at: string;
};
export type Build = {
  id: string;
  name: string;
  version: string;
  driver: string;
};
export type Challenge = {
  id: string;
  name: string;
  version: string;
  label: string;
};
export type Suite = {
  id: string;
  name: string;
  version: string;
  challenge_count: number;
  seed_count: number;
  challenge_ids: string[];
  seeds: number[];
  action_cap: number | null;
  deadline_seconds: number | null;
};
export type Evaluation = {
  id: string;
  state: string;
  suite_id: string;
  baseline_id: string;
  candidate_id: string;
};
export type BenchmarkData = {
  builds: Build[];
  challenges: Challenge[];
  suites: Suite[];
  evaluations: Evaluation[];
  source_arenas: { id: string; name: string }[];
  source_arenas_available: boolean;
  observed_at: string;
};
export type EvaluationDetailData = {
  id: string;
  state: string;
  evidence_scope: string;
  leakage_labels: string[];
  matched_pairs: number | null;
  infrastructure_failed_pairs: number | null;
  progress: { total: number; finished: number; running: number };
  differences: Record<
    string,
    {
      mean: number | null;
      pairs: number | null;
      bootstrap_95: [number, number] | null;
      interval_status: string | null;
    }
  >;
  challenges: {
    id: string;
    name: string;
    leakage_label: string;
    matched_pairs: number;
    infrastructure_failed_pairs: number;
    verified_mean: number | null;
  }[];
  trials: {
    id: string;
    seed: number;
    state: string;
    arena_id: string | null;
    side: string | null;
    challenge_id: string | null;
    error: string | null;
    score: number | null;
    passed: boolean | number | null;
    cost_usd: number | null;
    duration_seconds: number | null;
    actions: number | null;
    tokens: number | null;
  }[];
  suite_id: string | null;
  observed_at: string;
};
export type Scenario = {
  id: string;
  name: string;
  description: string;
  nodes: number;
  source: string;
  provider_class: string;
  tags: string[];
};
export type Arena = {
  id: string;
  name: string;
  status: string;
  scenario: string;
};
export type RangeData = {
  scenarios: Scenario[];
  arenas: Arena[];
  observed_at: string;
  simulation_mode: boolean;
};
export type TopologyData = {
  topology: {
    nodes: { name: string; kind: string; role: string }[];
    segments: { name: string; nodes: string[] }[];
    egress: string;
  } | null;
};
export type ArenaData = {
  id: string;
  name: string;
  state: string;
  scenario: string;
  provider: string;
  simulation_mode: boolean;
  gateway_url?: string;
  expires_at: string | null;
  observed_at: string;
  budget: { remaining: number | null; cap: number | null; gate: string | null };
  reset: { status: string; reason: string | null };
  nodes: {
    name: string;
    state: string;
    foothold: boolean;
    service_count: number;
    web_capable: boolean;
    role?: string | null;
    image?: string | null;
    image_pinned?: boolean;
    declared_ports?: number[];
    segments?: string[];
    private_ip?: string | null;
    url?: string | null;
    ready?: boolean | null;
  }[];
  capabilities?: Record<string, { state: string; reason: string }> | null;
  topology: {
    segments: { name: string; nodes: string[] }[];
    unsegmented: string[];
  } | null;
  events: { id?: number; type: string; ts: string; actor: string }[];
  deploy_phases?: DeployPhase[];
  findings: { id: string; title: string; verdict: string }[];
  poc_jobs: { id: string; status: string }[];
};
export type ResearchPreview = {
  valid: boolean;
  errors: string[];
  warnings: string[];
  summary: { name?: string; nodes?: number; provider_class?: string };
  topology: {
    nodes: { name: string; kind: string; role: string; ports: number[] }[];
    segments: { name: string; nodes: string[] }[];
    egress: string | null;
  };
  resolved_ref: string | null;
  runtime_ref: string | null;
  introspection: {
    build_system?: string;
    declared_ports?: number[];
    platform?: string;
  };
  build_plan: { strategy?: string; auto_build?: boolean };
};
export type PocJob = {
  id: string;
  state: string;
  target_node: string | null;
  input_digest: string;
  cleanup_state: string | null;
  cleanup_error?: string | null;
  created_at: string | null;
  result?: {
    stdout?: string;
    stderr?: string;
    stdout_sha256?: string;
    stderr_sha256?: string;
    error?: string;
    artifacts?: { path: string; bytes: number; sha256: string }[];
  };
};
export type Severity = "critical" | "high" | "medium" | "low" | "info";
export type FindingRecord = {
  id: string;
  title: string;
  /** The reporter's own rating (UX-18): a claim, never used for scoring. */
  severity: Severity | null;
  at: string | null;
  validator_verdict: string;
  arena_id?: string | null;
  arena_name?: string | null;
  arena_known?: boolean;
  arena_state?: string | null;
  cwe: string | null;
  node: string | null;
  evidence: string | null;
  poc: string | null;
  source: string;
  verdict: string;
  manual_verdict: string | null;
  validation_reason: string | null;
  artifacts: { digest: string; bytes: number }[];
  transactions: {
    digest: string;
    method: string;
    path: string;
    status: number;
  }[];
};
export type EvidenceData = {
  artifacts: {
    finding_id: string;
    finding_title: string;
    digest: string;
    bytes: number;
  }[];
  validations: {
    finding_id: string;
    finding_title: string;
    kind: "effect" | "control";
    digest: string;
  }[];
  transactions: {
    finding_id: string;
    finding_title: string;
    digest: string;
    method: string;
    path: string;
    status: number;
  }[];
  signals: {
    kind: string | null;
    node: string | null;
    severity: string | null;
    summary: string | null;
    ts: string | null;
  }[];
  observed_at: string;
};
export type HttpTransaction = {
  digest: string;
  created_at: string;
  replay_of: string | null;
  preview_clipped?: boolean;
  request: {
    node: string;
    method: string;
    path: string;
    params: Record<string, string>;
    headers: Record<string, string>;
    withheld_headers?: string[];
    body: string | null;
  };
  response: {
    status: number;
    reason?: string;
    headers?: Record<string, string>;
    body?: string;
    body_bytes?: number;
    body_sha256?: string;
    truncated?: boolean;
  };
};
export type ActivityData = {
  findings: {
    id: string;
    title: string;
    verdict: string;
    artifact_count: number;
    arena_id: string | null;
    arena_name: string;
    arena_known: boolean;
    ts: string | null;
  }[];
  artifacts: {
    digest: string;
    bytes: number;
    finding_title: string;
    arena_id: string | null;
    arena_name: string;
    arena_known: boolean;
    ts: string | null;
  }[];
  signals: {
    kind: string | null;
    node: string | null;
    severity: string | null;
    summary: string | null;
    arena_id: string | null;
    arena_name: string;
    arena_known: boolean;
    ts: string | null;
  }[];
  audit: {
    type: string;
    ts: string | null;
    actor: string;
    source: string;
    arena_id: string | null;
    arena_name: string;
    arena_known: boolean;
  }[];
  observed_at: string;
};
export type AgentsData = {
  builds: (Build & { digest: string })[];
  connections: {
    arena_id: string | null;
    arena_name: string;
    stance: string;
    model: string | null;
    provider: string | null;
    actor: string | null;
    last_seen: string | null;
    active: boolean;
    commands: number;
    findings: number;
  }[];
  timeline: {
    ts: string | null;
    arena_id: string | null;
    arena_name: string;
    type: string;
    actor: string | null;
    stance: string | null;
    summary: string;
  }[];
  observed_at: string;
};
export type SettingsData = {
  system_stop: { state: string };
  model_connection: {
    configured: boolean;
    provider: string | null;
    model: string | null;
    base_url: string | null;
    available: boolean;
  };
  observed_at: string;
};

export const paths: Record<Workspace, string> = {
  research: "/api/console/research",
  benchmark: "/api/console/benchmark",
  range: "/api/console/range",
};

export type FindingReview = {
  verdict: string;
  recorded_verdict: string | null;
  reason_code: string | null;
  validator_id: string | null;
  validator_version: number | null;
  recipe_digest: string | null;
  target_identity_digest: string | null;
  actor: {
    identity: string | null;
    digest: string;
    request: Record<string, unknown>;
    response: Record<string, unknown>;
    headers_withheld: boolean;
  } | null;
  controls: {
    name: string;
    state: "passed" | "failed" | "observational" | "unresolved";
    expected: Record<string, unknown>;
    observed: Record<string, unknown> | null;
    request: Record<string, unknown> | null;
  }[];
  effect: { digest: string; data: Record<string, unknown> } | null;
  control_digest: string | null;
  can_refute: boolean;
  refutation_allowed: boolean;
  unresolved: string[];
};

export type HttpComparison = {
  left: HttpTransaction;
  right: HttpTransaction;
  captured_body_equal: boolean | null;
  body_diff: string;
  response_headers_diff: string;
  complete: boolean;
  unresolved: string[];
  interpretation: string;
};
export type HttpRequestGroup = {
  group_id: string;
  name: string;
  notes: string;
  left: { digest: string; label: string };
  right: { digest: string; label: string };
};

// Source review (UI-R4). Machine fields come from a frozen snapshot; only
// `review` reflects operator judgment.
export type ReviewState =
  "unreviewed" | "in_review" | "dismissed" | "candidate";
export type ReviewStateCounts = Record<ReviewState, number>;
export type SourceReviewListItem = {
  session_id: string;
  name: string;
  commit_sha: string;
  repo_label: string | null;
  created_at: string;
  actor: string;
  capture_state: "capturing" | "complete" | "failed";
  complete: boolean;
  review_progress: {
    total_sites: number;
    by_review_state: ReviewStateCounts;
  } | null;
};
export type SourceReviewPattern = {
  pattern: string;
  total_matches: number | null;
  total_matches_complete: boolean | null;
  retained_sites: number | null;
  truncation_notes: string[];
  by_status: Record<string, number>;
  by_classification: Record<string, number>;
  by_review_state: Partial<ReviewStateCounts>;
};
export type SourceReviewFixLinkSummary = {
  link_id: string;
  label: string;
  advisory_id: string | null;
  fix_ref: string;
  affected_ref: string;
  fixed_ref: string;
  counts_complete: boolean | null;
};
export type SourceReviewSummary = {
  schema: string;
  session_id: string;
  name: string;
  created_at: string;
  actor: string;
  repo_id: string;
  repo_label: string | null;
  commit_sha: string;
  requested_ref: string;
  path_scope: string[];
  snapshot_digest: string | null;
  capture_state: "capturing" | "complete" | "failed";
  patterns: SourceReviewPattern[];
  complete: boolean;
  unresolved: string[];
  fix_links: SourceReviewFixLinkSummary[];
};
export type SiteReview = {
  state: ReviewState;
  note: string | null;
  finding_id: string | null;
  actor: string | null;
  at: string | null;
};
export type SourceReviewSite = {
  site_key: string;
  file: string;
  line: number;
  status: string;
  classification: string;
  evidence: string;
  evidence_clipped: boolean;
  review: SiteReview;
  review_history: SiteReview[];
  review_history_total: number;
  fix_links_touching_file: { link_id: string; label: string }[];
};
export type SourceReviewSitesPage = {
  session_id: string;
  pattern: string;
  sites: SourceReviewSite[];
  offset: number;
  next_offset: number | null;
  filtered_total: number;
  pattern_total: number;
  snapshot_digest: string;
};
export type SourceReviewAnswer = {
  data: Record<string, unknown>;
  truncation: { truncated: boolean; note: string };
  digest: string;
};
export type SourceReviewFixLink = SourceReviewFixLinkSummary & {
  requested_fix_ref: string;
  requested_affected_ref: string;
  requested_fixed_ref: string;
  fix_lookup: SourceReviewAnswer;
  layer_diff: SourceReviewAnswer;
  snapshot_digest: string;
};

// --- Research campaigns (NV-14) ----------------------------------------------
export type DisclosureState =
  "internal" | "reported" | "fixed" | "published" | "regressed";
export type CampaignDisclosure = {
  state: DisclosureState;
  note: string | null;
  reference: string | null;
  actor: string | null;
  at: string | null;
};
export type CampaignIdentity = {
  known: boolean;
  scenario: string | null;
  provider: string | null;
  recipe_digest: string | null;
  images: Record<
    string,
    {
      image: string | null;
      image_pinned: boolean;
      source_repo: string | null;
      source_ref: string | null;
    }
  >;
};
export type CampaignIdentityEntry = {
  finding_id: string;
  arena_id: string;
  identity: CampaignIdentity;
};
export type CampaignBundleRef = {
  bundle_digest: string;
  bytes: number;
  include_poc: boolean;
  include_evidence: boolean;
  unresolved_artifacts: number;
  actor: string;
  at: string;
};
export type CampaignFinding = {
  research_key: string;
  added_at: string;
  added_by: string;
  available: boolean;
  title: string | null;
  cwe: string | null;
  members: {
    finding_id: string;
    arena_id: string;
    scenario: string | null;
    verdict: { verdict: string | null; validator_id: string | null };
  }[];
  identities: {
    affected: CampaignIdentityEntry[];
    not_observed_under_controls: CampaignIdentityEntry[];
    unknown: CampaignIdentityEntry[];
  };
  comparison: { outcome: string } | null;
  disclosure: CampaignDisclosure;
  disclosure_history: CampaignDisclosure[];
  disclosure_history_total: number;
  state_supported_by_evidence: boolean | null;
  bundles: CampaignBundleRef[];
  bundles_total: number;
};
export type CampaignSummary = {
  schema: string;
  campaign_id: string;
  name: string;
  product: string;
  note: string | null;
  created_at: string;
  actor: string;
  findings: CampaignFinding[];
  by_disclosure_state: Record<DisclosureState, number>;
  unresolved: string[];
  lineage: string | null;
  arenas: CampaignArena[];
  research: {
    research_mode: boolean;
    status: "active" | "shelved";
    coverage: { planned: number; reviewed: number; ratio: number };
    sweep_count: number;
    hypotheses: {
      open: number;
      tested: number;
      outcomes: Record<string, number>;
    };
  };
};
export type CampaignArena = {
  arena_id: string;
  name: string | null;
  scenario: string | null;
  status: string | null;
  source: string;
  joined_by: string;
  joined_at: string;
};
export type UnassignedArena = {
  arena_id: string;
  name: string | null;
  scenario: string | null;
  status: string | null;
  findings: number;
  hypotheses: number;
};
export type HypothesisView = {
  id: string;
  arena_id: string;
  status: "open" | "tested";
  outcome: string | null;
  note: string | null;
  source: string | null;
  probe_budget: number;
  probes_used: number;
  probes_left: number;
  registered_by: string;
  registered_at: string;
  tested_by: string | null;
  tested_at: string | null;
  contract: Record<string, unknown>;
  /** The work done for it; campaign pages only (RE-07). */
  state?: "open" | "testing" | "decided";
  workers?: { name: string }[];
  last_step?: ResearchStep | null;
  files?: string[];
  more_files?: number;
};
export type HypothesisPage = {
  counts: { open: number; tested: number };
  states?: { open: number; testing: number; decided: number };
  owners?: string[];
  hypotheses: HypothesisView[];
  next_before: number | null;
};
/** A commit pinned to a campaign, and how much of it was opened (RE-04). */
export type CodeArea = {
  area: string;
  only_own_files: boolean;
  files: number;
  opened: number;
  changed_since: number;
  last_opened_at: string | null;
};
export type CodeSource = {
  name: string;
  checkout: string;
  commit: string;
  requested_ref: string;
  files: number;
  rule_pack: string | null;
  rules: string[];
  pinned_by: string;
  pinned_at: string;
  problem: string | null;
  opened: number;
  changed_since?: number;
  gone?: number;
  readers?: { agent?: number; human?: number };
  areas: CodeArea[];
};
export type CodeMap = {
  campaign_id: string;
  note: string;
  sources: CodeSource[];
};
export type SurfaceState =
  "untouched" | "requested" | "tested" | "unclear" | "undeclared";
/** A route the source declares, or one that was requested and is not declared. */
export type SurfaceRoute = {
  state: SurfaceState;
  /** Empty for any method. */
  methods: string[];
  route: string;
  source: string | null;
  path: string | null;
  line: number | null;
  file_opened: boolean | null;
  requests: number;
  answers: Record<string, number>;
  last_at: string | null;
  arena_id: string | null;
  requested_as: string[];
};
export type Surface = {
  campaign_id: string;
  note: string;
  sources: {
    name: string;
    commit: string;
    problem: string | null;
    declared: number;
    complete: boolean;
    files: number;
    opened: number;
  }[];
  counts: Record<SurfaceState, number>;
  requested_complete: boolean;
  routes: SurfaceRoute[];
};
/** One action in an arena, as the linked-steps ledger lists it (RE-02). */
export type ResearchStep = {
  id: number;
  tool: "http" | "exec" | "browser" | "poc" | "file" | "code";
  /** Null when an operator read code from the campaign itself. */
  arena_id: string | null;
  campaign_id: string | null;
  actor: string;
  actor_kind: "agent" | "human";
  hypothesis_id: string | null;
  hypothesis_basis: string;
  hypothesis_note: string | null;
  node: string | null;
  method: string | null;
  target: string | null;
  route: string | null;
  /** Whom the operator sent it as; null for the sender's own credentials. */
  account: string | null;
  result: "ok" | "failed" | "running";
  status: number | null;
  response_bytes: number | null;
  elapsed_ms: number | null;
  digest: string | null;
  job_id: string | null;
  replay_of: string | null;
  at: string;
};
export type DirectionKind =
  "focus" | "constraint" | "question" | "stop_hypothesis" | "answer";
export type DirectionState = "sent" | "delivered" | "acknowledged" | "done";
export type DirectionMessage = {
  id: number;
  arena_id: string | null;
  agent: string | null;
  author: string;
  author_kind: "human" | "agent";
  kind: DirectionKind;
  text: string;
  hypothesis_id: string | null;
  step: ResearchStep | null;
  reply_to: number | null;
  state: DirectionState;
  sent_at: string;
  closed_by: string | null;
  closed_at: string | null;
  receipts: {
    agent: string;
    state: DirectionState;
    reply: string | null;
    delivered_at: string;
    updated_at: string;
  }[];
};
export type DirectionThread = {
  campaign_id: string | null;
  arena_id: string | null;
  messages: DirectionMessage[];
};
export type CampaignListItem = {
  campaign_id: string;
  name: string;
  product: string;
  created_at: string;
  actor: string;
  finding_groups: number;
  arenas: number;
  hypotheses: number;
};

export type DeployPhase = {
  phase: "network" | "pull" | "nodes" | "readiness";
  state: "started" | "done" | "skipped" | "failed";
  ts: string;
  started_at: string | null;
  image?: string;
  total?: number;
  error?: string;
  reason?: string;
  status?: string;
};

export type Span = {
  id: number;
  span_id: string;
  trace_id: string;
  parent_span_id: string | null;
  actor: string;
  actor_kind: string;
  stance: string | null;
  kind: string;
  name: string;
  started_at: string;
  ended_at: string | null;
  duration_ms: number | null;
  status: "ok" | "error" | "denied" | "budget_refused";
  error_class: string | null;
  input_digest: string | null;
  output_digest: string | null;
  input_preview: string | null;
  output_preview: string | null;
  attrs: Record<string, unknown>;
  visibility: "agent" | "operator";
  trial_id?: string | null;
};
/** UX-24/25: where a report section's text came from. */
export type ReportOrigin = "agent" | "operator" | "derived" | "missing";
export type ReportFact = {
  value: string | null;
  origin: ReportOrigin;
  source?: string;
};
export type ReproStep = {
  action: string;
  expected?: string;
  evidence: { digest: string; label: string }[];
};
export type Reproduction = {
  prerequisites?: string;
  auth_role?: string;
  steps: ReproStep[];
  cleanup?: string;
};
export type ReportSection = {
  key: string;
  title: string;
  origin: ReportOrigin;
  source?: string;
  text?: string;
  items?: string[];
  code?: string;
  links?: { url: string; title?: string }[];
  reproduction?: Reproduction;
};
export type WriteupReference = { url: string; title?: string };
export type WriteupAsset = { kind: string; value: string; note?: string };
export type WriteupCwe = { id: string; name: string };
/** The structured write-up (schema nidavellir.finding-writeup.v1). */
export type Writeup = Partial<{
  summary: string;
  impact: string;
  description: string;
  remediation: string;
  affected_assets: WriteupAsset[];
  cwes: WriteupCwe[];
  reproduction: {
    prerequisites?: string;
    auth_role?: string;
    steps?: { action: string; expected?: string; evidence: string[] }[];
    cleanup?: string;
  };
  references: WriteupReference[];
  http_exception: { reason: string };
  severity: Severity;
  vendor: string;
  product: string;
  affected_versions: string;
  fixed_versions: string;
  attack_type: string;
  impact_type: string;
  cvss_vector: string;
  discoverer: string;
}>;
export type FindingReport = {
  id: string;
  title: string;
  facts: Record<string, ReportFact>;
  sections: ReportSection[];
  verdict: { validator: string | null; operator: string | null };
  readiness: {
    ready: boolean;
    missing: string[];
    checks: {
      id: string;
      label: string;
      ok: boolean;
      blocking: boolean;
      messages: string[];
    }[];
  };
  writeup: Writeup;
  origin: Record<string, "agent" | "operator">;
  updated: { by: string | null; role: string; at: string | null } | null;
  evidence_options: { digest: string; label: string; what: string }[];
  markdown: string;
  cve_request: string;
};
/** Something an agent, a note or an operator recorded in a campaign (RE-05). */
export type KnowledgeEntry = {
  ref: string;
  kind: "fact" | "dead_end" | "decision" | "note";
  state: "claim" | "confirmed" | "rejected" | "replaced";
  title: string;
  text: string;
  shortened: boolean;
  by: string;
  origin: "agent" | "human" | "import";
  at: string;
  source_file: string | null;
  source_heading: string | null;
  cites: {
    source: string;
    path: string;
    commit: string;
    start: number | null;
    end: number | null;
    symbol: string | null;
    stale: boolean;
  }[];
  steps: number[];
  stale: boolean;
  hypothesis_id?: string | null;
};
export type WaitingItem = {
  kind:
    | "question"
    | "budget"
    | "verify"
    | "disclose"
    | "draft"
    | "claims"
    | "imported"
    | "stale"
    | "no_focus"
    | "no_source"
    | "no_arena";
  ref: string | null;
  text: string | null;
  by: string | null;
  at: string | null;
  arena_id: string | null;
  count: number;
};
export type ReportDraft = {
  draft_id: string;
  arena_id: string;
  by: string;
  saved_at: string;
  title: string | null;
  fields: Record<string, unknown>;
};
/** Where a campaign stands and what waits for the operator (RE-07). */
export type CampaignOverview = {
  campaign: {
    campaign_id: string;
    name: string;
    product: string;
    note: string | null;
    created_at: string;
    actor: string;
  };
  since: string;
  now: {
    working: {
      arena_id: string;
      name: string | null;
      status: string;
      expires_at: string | null;
      agents: {
        name: string;
        paused: boolean;
        stance: string | null;
        last_step: ResearchStep | null;
      }[];
    }[];
    waiting: WaitingItem[];
  };
  changed: {
    what: string;
    ref?: string;
    text?: string;
    by?: string;
    at: string;
  }[];
  changed_counts: Record<string, number>;
  more_changes: number;
  direction: {
    id: number;
    kind: string;
    text: string;
    state: DirectionState;
    hypothesis_id: string | null;
    arena_id: string | null;
    at: string;
  }[];
  hypotheses: { open: number; testing: number; decided: number };
  knowledge: { claim: number; confirmed: number; stale: number };
  findings: {
    finding_id: string;
    arena_id: string;
    research_key: string;
    title: string;
    severity: string | null;
    cwe: string | null;
    by: string;
    reported_at: string;
    verdict: string | null;
    verified: boolean;
    disclosure: DisclosureState;
    needs: string[];
    next: string | null;
  }[];
  drafts: ReportDraft[];
  ended: {
    arena_id: string;
    name: string | null;
    status: string | null;
    ended_at: string | null;
  }[];
};
