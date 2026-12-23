import { useState } from "react";
import type React from "react";
import { postJson } from "../api";
import type { CampaignListItem, UnassignedArena } from "../types";
import { Loading, Panel, useWorkspaceData } from "../ui";
import "./source-review.css";
import "./campaigns.css";

const CAMPAIGN_API = "/api/console/research/campaigns";
const UNASSIGNED_API = "/api/console/research/unassigned-arenas";

export function arenaHref(id: string) {
  return `/console/arena/${encodeURIComponent(id)}`;
}

export function plural(count: number, one: string, many = `${one}s`) {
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

// An arena that already holds research, added to a campaign.
export function JoinArena({
  campaignId,
  onChanged,
}: {
  campaignId: string;
  onChanged: () => void;
}) {
  const [arena, setArena] = useState("");
  const [pending, setPending] = useState(false);
  const [message, setMessage] = useState("");
  const { value: unassigned, refresh } = useWorkspaceData<{
    arenas: UnassignedArena[];
  }>(UNASSIGNED_API);
  async function join(event: React.FormEvent) {
    event.preventDefault();
    if (pending || !arena) return;
    setPending(true);
    setMessage("");
    try {
      await postJson(`${CAMPAIGN_API}/${campaignId}/arenas`, {
        arena_id: arena,
      });
      setArena("");
      onChanged();
      refresh();
    } catch (reason) {
      setMessage(
        reason instanceof Error ? reason.message : "The arena could not join",
      );
    } finally {
      setPending(false);
    }
  }
  if (!unassigned) return <Loading />;
  if (!unassigned.arenas.length)
    return (
      <p>
        Every arena with research is in a campaign. A new one joins when you
        launch it here.
      </p>
    );
  return (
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
      <button className="button button-outline" disabled={pending || !arena}>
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
