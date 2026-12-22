import { useState } from "react";
import type React from "react";
import { postJson } from "../api";
import type {
  CampaignListItem,
  CampaignSummary,
  HypothesisPage,
  HypothesisView,
  UnassignedArena,
} from "../types";
import {
  Empty,
  ErrorState,
  Loading,
  Panel,
  formatObserved,
  useWorkspaceData,
} from "../ui";
import "./source-review.css";
import "./campaigns.css";

const CAMPAIGN_API = "/api/console/research/campaigns";
const UNASSIGNED_API = "/api/console/research/unassigned-arenas";

const ARENAS_SHOWN = 6;

const SOURCE_LABEL: Record<string, string> = {
  launch: "launched here",
  reset: "reset of a campaign arena",
  operator: "added by an operator",
  lineage: "joined by lineage",
  import: "imported by recorded lineage",
};

function arenaHref(id: string) {
  return `/console/arena/${encodeURIComponent(id)}`;
}

function plural(count: number, one: string, many = `${one}s`) {
  return `${count} ${count === 1 ? one : many}`;
}

// The campaign an arena is launched into. Its research outlives the arena.
export function CampaignSelect({
  value,
  onChange,
}: {
  value?: string;
  onChange?: (id: string) => void;
}) {
  const requested =
    new URLSearchParams(window.location.search).get("campaign") ?? "";
  const { value: page, error } = useWorkspaceData<{
    campaigns: CampaignListItem[];
  }>(`${CAMPAIGN_API}?limit=100`);
  const [own, setOwn] = useState(requested);
  const campaigns = page?.campaigns ?? [];
  const wanted = value ?? own;
  const known = campaigns.some((item) => item.campaign_id === wanted);
  return (
    <label>
      Campaign
      <select
        name="campaign_id"
        value={known ? wanted : ""}
        onChange={(event) => {
          setOwn(event.target.value);
          onChange?.(event.target.value);
        }}
      >
        <option value="">None — keep the research with this arena</option>
        {campaigns.map((item) => (
          <option key={item.campaign_id} value={item.campaign_id}>
            {item.name} · {item.product}
          </option>
        ))}
      </select>
      <small>
        {error
          ? "Campaigns could not be loaded; the arena can join one later."
          : "Hypotheses, findings and budgets stay with the campaign when the arena is gone."}
      </small>
    </label>
  );
}

export function CampaignArenas({
  summary,
  onChanged,
}: {
  summary: CampaignSummary;
  onChanged: (summary: CampaignSummary) => void;
}) {
  const [arena, setArena] = useState("");
  const [pending, setPending] = useState(false);
  const [message, setMessage] = useState("");
  const [all, setAll] = useState(false);
  const arenas = all ? summary.arenas : summary.arenas.slice(0, ARENAS_SHOWN);
  const { value: unassigned, refresh } = useWorkspaceData<{
    arenas: UnassignedArena[];
  }>(UNASSIGNED_API);
  async function join(event: React.FormEvent) {
    event.preventDefault();
    if (pending || !arena) return;
    setPending(true);
    setMessage("");
    try {
      onChanged(
        await postJson<CampaignSummary>(
          `${CAMPAIGN_API}/${summary.campaign_id}/arenas`,
          { arena_id: arena },
        ),
      );
      setArena("");
      refresh();
    } catch (reason) {
      setMessage(
        reason instanceof Error ? reason.message : "The arena could not join",
      );
    } finally {
      setPending(false);
    }
  }
  return (
    <Panel
      eyebrow="02 / ARENAS"
      title="Arenas"
      aside={
        <a
          className="subtle-link"
          href={`/console/research/new?campaign=${summary.campaign_id}`}
        >
          Launch an arena in this campaign ↗
        </a>
      }
    >
      {summary.arenas.length ? (
        <div className="source-review-scroll">
          <table className="source-review-table">
            <thead>
              <tr>
                <th scope="col">Arena</th>
                <th scope="col">State</th>
                <th scope="col">Scenario</th>
                <th scope="col">Joined</th>
              </tr>
            </thead>
            <tbody>
              {arenas.map((item) => (
                <tr key={item.arena_id}>
                  <th scope="row" data-label="Arena">
                    <a href={arenaHref(item.arena_id)}>
                      {item.name || item.arena_id}
                    </a>
                  </th>
                  <td data-label="State">{item.status ?? "record removed"}</td>
                  <td data-label="Scenario">{item.scenario ?? "—"}</td>
                  <td data-label="Joined">
                    {formatObserved(item.joined_at)}
                    <small>
                      {SOURCE_LABEL[item.source] ?? item.source} ·{" "}
                      {item.joined_by}
                    </small>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <Empty
          title="No arenas yet"
          detail="Launch one in this campaign, or add an arena that already holds research."
        />
      )}
      {summary.arenas.length > ARENAS_SHOWN && (
        <div className="http-pagination">
          <button type="button" onClick={() => setAll(!all)}>
            {all
              ? "Show the newest only"
              : `Show all ${summary.arenas.length} arenas`}
          </button>
        </div>
      )}
      {!!unassigned?.arenas.length && (
        <form className="source-review-form campaign-add" onSubmit={join}>
          <label>
            Add an arena without a campaign
            <select
              value={arena}
              onChange={(event) => setArena(event.target.value)}
            >
              <option value="">Choose an arena</option>
              {unassigned.arenas.map((item) => (
                <option key={item.arena_id} value={item.arena_id}>
                  {item.name || item.arena_id} ·{" "}
                  {plural(item.hypotheses, "hypothesis", "hypotheses")},{" "}
                  {plural(item.findings, "finding")}
                </option>
              ))}
            </select>
          </label>
          <button
            className="button button-outline"
            disabled={pending || !arena}
          >
            {pending ? "Adding…" : "Add arena"}
          </button>
          <p className="campaign-limit">
            It brings everything it recorded and stays in this campaign. Agents
            bound to it can then read the campaign&apos;s hypotheses.
          </p>
          {message && (
            <p className="source-review-error" role="alert">
              {message}
            </p>
          )}
        </form>
      )}
    </Panel>
  );
}

function hypothesisState(item: HypothesisView) {
  return item.status === "open" ? "Open" : `Tested: ${item.outcome}`;
}

export function CampaignHypotheses({ campaignId }: { campaignId: string }) {
  const [status, setStatus] = useState("");
  const [before, setBefore] = useState<number | null>(null);
  const query = new URLSearchParams({ limit: "25" });
  if (status) query.set("status", status);
  if (before) query.set("before", String(before));
  const { value, error, loading, refresh } = useWorkspaceData<HypothesisPage>(
    `${CAMPAIGN_API}/${campaignId}/hypotheses?${query}`,
  );
  return (
    <Panel
      eyebrow="03 / HYPOTHESES"
      title="Hypotheses"
      aside={
        <label className="campaign-filter">
          Show
          <select
            value={status}
            onChange={(event) => {
              setStatus(event.target.value);
              setBefore(null);
            }}
          >
            <option value="">All</option>
            <option value="open">Open ({value?.counts.open ?? 0})</option>
            <option value="tested">Tested ({value?.counts.tested ?? 0})</option>
          </select>
        </label>
      }
    >
      {error && !value ? (
        <ErrorState message={error} refresh={refresh} />
      ) : loading && !value ? (
        <Loading />
      ) : value?.hypotheses.length ? (
        <div className="source-review-scroll" aria-busy={loading}>
          <table className="source-review-table campaign-hypotheses">
            <thead>
              <tr>
                <th scope="col">Hypothesis</th>
                <th scope="col">Result</th>
                <th scope="col">Probes</th>
                <th scope="col">Registered</th>
              </tr>
            </thead>
            <tbody>
              {value.hypotheses.map((item) => (
                <tr key={item.id}>
                  <th scope="row" data-label="Hypothesis">
                    <span className="campaign-claim">
                      {String(item.contract.invariant ?? item.id)}
                    </span>
                    <small>{item.id}</small>
                  </th>
                  <td data-label="Result">
                    {hypothesisState(item)}
                    {item.note && <small>{item.note}</small>}
                  </td>
                  <td data-label="Probes">
                    {item.probes_used} of {item.probe_budget}
                  </td>
                  <td data-label="Registered">
                    {formatObserved(item.registered_at)}
                    <small>
                      {item.registered_by} ·{" "}
                      <a href={arenaHref(item.arena_id)}>arena</a>
                    </small>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <Empty
          title={status ? `No ${status} hypotheses` : "No hypotheses"}
          detail="Agents and operators register them from an arena of this campaign."
        />
      )}
      <div className="http-pagination">
        {before ? (
          <button type="button" onClick={() => setBefore(null)}>
            ← Newest hypotheses
          </button>
        ) : (
          <span />
        )}
        {value?.next_before && (
          <button type="button" onClick={() => setBefore(value.next_before)}>
            Older hypotheses →
          </button>
        )}
      </div>
    </Panel>
  );
}

// Arenas with research records that no recorded lineage could place.
export function UnassignedArenas() {
  const { value } = useWorkspaceData<{ arenas: UnassignedArena[] }>(
    UNASSIGNED_API,
  );
  if (!value?.arenas.length) return null;
  return (
    <Panel eyebrow="WITHOUT A CAMPAIGN" title="Arenas to assign">
      <p className="campaign-limit">
        These arenas hold research but name no lineage. Open a campaign to add
        them.
      </p>
      <div className="source-review-scroll">
        <table className="source-review-table">
          <thead>
            <tr>
              <th scope="col">Arena</th>
              <th scope="col">Scenario</th>
              <th scope="col">State</th>
              <th scope="col">Research</th>
            </tr>
          </thead>
          <tbody>
            {value.arenas.map((item) => (
              <tr key={item.arena_id}>
                <th scope="row" data-label="Arena">
                  <a href={arenaHref(item.arena_id)}>
                    {item.name || item.arena_id}
                  </a>
                </th>
                <td data-label="Scenario">{item.scenario ?? "—"}</td>
                <td data-label="State">{item.status ?? "record removed"}</td>
                <td data-label="Research">
                  {plural(item.hypotheses, "hypothesis", "hypotheses")},{" "}
                  {plural(item.findings, "finding")}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Panel>
  );
}
