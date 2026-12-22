import { navigate } from "../router";
import { useState } from "react";
import type React from "react";
import { postJson } from "../api";
import type { CampaignListItem, CampaignSummary } from "../types";
import {
  Empty,
  ErrorState,
  Loading,
  PageHead,
  Panel,
  formatObserved,
  useWorkspaceData,
} from "../ui";
import { UnassignedArenas } from "./campaign-arenas";
import { CAMPAIGN_API, CAPTION } from "./campaign-finding";
import "./source-review.css";
import "./campaigns.css";

function NewCampaign() {
  const [name, setName] = useState("");
  const [product, setProduct] = useState("");
  const [note, setNote] = useState("");
  const [pending, setPending] = useState(false);
  const [message, setMessage] = useState("");
  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (pending) return;
    setPending(true);
    setMessage("");
    try {
      const created = await postJson<CampaignSummary>(CAMPAIGN_API, {
        name: name.trim(),
        product: product.trim(),
        ...(note.trim() ? { note: note.trim() } : {}),
      });
      navigate(
        `/console/research/campaigns/${encodeURIComponent(created.campaign_id)}`,
        { replace: true },
      );
    } catch (reason) {
      setMessage(
        reason instanceof Error
          ? reason.message
          : "The campaign could not be created",
      );
      setPending(false);
    }
  }
  return (
    <form className="source-review-form" onSubmit={submit}>
      <label>
        Campaign name
        <input
          required
          maxLength={120}
          value={name}
          onChange={(event) => setName(event.target.value)}
        />
      </label>
      <label>
        Product
        <input
          required
          maxLength={120}
          value={product}
          onChange={(event) => setProduct(event.target.value)}
        />
      </label>
      <label>
        Note (optional)
        <textarea
          maxLength={2000}
          rows={2}
          value={note}
          onChange={(event) => setNote(event.target.value)}
        />
      </label>
      <button className="button button-gold" disabled={pending}>
        {pending ? "Creating…" : "Create campaign"}
      </button>
      {message && (
        <p className="source-review-error" role="alert">
          {message}
        </p>
      )}
    </form>
  );
}

export function Campaigns() {
  const [before, setBefore] = useState<number | null>(null);
  const [creating, setCreating] = useState(false);
  const { value, error, loading, refresh } = useWorkspaceData<{
    campaigns: CampaignListItem[];
    next_before: number | null;
  }>(`${CAMPAIGN_API}${before ? `?before=${before}` : ""}`);
  return (
    <>
      <PageHead
        overline="WORKSPACE / RESEARCH / CAMPAIGNS"
        title="Campaigns"
        subtitle="The research on one product: its arenas, hypotheses and findings, tracked to disclosure."
        action={
          <button
            type="button"
            className="button button-gold"
            aria-expanded={creating}
            onClick={() => setCreating(!creating)}
          >
            {creating ? "Close form" : "New campaign"}
          </button>
        }
      />
      <p className="source-review-caption">{CAPTION}</p>
      {creating && (
        <Panel eyebrow="NEW" title="New campaign">
          <NewCampaign />
        </Panel>
      )}
      <Panel
        eyebrow="CAMPAIGNS"
        title="Campaigns"
        aside={
          <button type="button" className="subtle-link" onClick={refresh}>
            Refresh ↻
          </button>
        }
      >
        {error && !value ? (
          <ErrorState message={error} refresh={refresh} />
        ) : loading && !value ? (
          <Loading />
        ) : value?.campaigns.length ? (
          <ul className="source-review-sessions campaign-list">
            {value.campaigns.map((item) => (
              <li key={item.campaign_id}>
                <a
                  href={`/console/research/campaigns/${encodeURIComponent(item.campaign_id)}`}
                >
                  <span className="source-review-session-name">
                    <strong>{item.name}</strong>
                    <small>{item.product}</small>
                  </span>
                  <span>
                    {item.arenas} {item.arenas === 1 ? "arena" : "arenas"} ·{" "}
                    {item.hypotheses}{" "}
                    {item.hypotheses === 1 ? "hypothesis" : "hypotheses"} ·{" "}
                    {item.finding_groups} finding{" "}
                    {item.finding_groups === 1 ? "group" : "groups"}
                  </span>
                  <span>
                    {formatObserved(item.created_at)} · {item.actor}
                  </span>
                </a>
              </li>
            ))}
          </ul>
        ) : (
          <Empty
            title="No campaigns"
            detail="Create a campaign, then launch arenas in it. Their research stays with the campaign."
          />
        )}
        <div className="http-pagination">
          {before ? (
            <button type="button" onClick={() => setBefore(null)}>
              ← Newest campaigns
            </button>
          ) : (
            <span />
          )}
          {value?.next_before && (
            <button type="button" onClick={() => setBefore(value.next_before)}>
              Older campaigns →
            </button>
          )}
        </div>
      </Panel>
      <UnassignedArenas />
    </>
  );
}
