// One finding group of a campaign: its disclosure state, history and bundles.
import { useId, useState } from "react";
import type React from "react";
import { postJson } from "../api";
import type {
  CampaignFinding,
  CampaignIdentityEntry,
  CampaignSummary,
  DisclosureState,
} from "../types";
import { DisabledReason, formatObserved } from "../ui";
import { Facts, Part } from "./campaign-window";
import "./source-review.css";
import "./campaigns.css";

export const CAMPAIGN_API = "/api/console/research/campaigns";

// Shown on every campaign view. Operator state and evidence are never merged.
export const CAPTION =
  "Disclosure state is operator judgment; the outcome column is what the recorded evidence shows.";

const STATES: DisclosureState[] = [
  "internal",
  "reported",
  "fixed",
  "published",
  "regressed",
];
export const STATE_LABEL: Record<DisclosureState, string> = {
  internal: "Internal",
  reported: "Reported",
  fixed: "Fixed",
  published: "Published",
  regressed: "Regressed",
};
const OUTCOME_LABEL: Record<string, string> = {
  disappeared_under_controls: "Disappeared under controls",
  still_observed: "Still observed",
  inconclusive: "Inconclusive",
  unknown: "Unknown",
};

function StateBadge({ state }: { state: DisclosureState }) {
  return (
    <span className={`campaign-state campaign-state-${state}`}>
      {STATE_LABEL[state]}
    </span>
  );
}

function outcomeText(finding: CampaignFinding) {
  if (!finding.available) return "Finding records unavailable";
  const outcome = finding.comparison?.outcome ?? "unknown";
  return OUTCOME_LABEL[outcome] ?? outcome;
}

// Says only what the flag says: whether evidence supports a fixed / regressed state.
function supportText(finding: CampaignFinding) {
  if (finding.state_supported_by_evidence === true)
    return "Supported by recorded evidence";
  if (finding.state_supported_by_evidence === false)
    return "Not supported by recorded evidence";
  return "Evidence cannot speak to this state";
}

function identityLabel(entry: CampaignIdentityEntry) {
  const images = Object.entries(entry.identity.images || {});
  if (!entry.identity.known || !images.length)
    return entry.identity.scenario || `arena ${entry.arena_id}`;
  return images
    .map(([node, image]) => `${node}: ${image.image ?? "unknown image"}`)
    .join(", ");
}

function IdentityList({
  title,
  entries,
}: {
  title: string;
  entries: CampaignIdentityEntry[];
}) {
  return (
    <div className="campaign-identities">
      <strong>
        {title} ({entries.length})
      </strong>
      {entries.length ? (
        <ul>
          {entries.map((entry) => (
            <li key={entry.finding_id}>
              <code>{identityLabel(entry)}</code>
              <small>
                {entry.identity.scenario || "unknown scenario"} · finding{" "}
                {entry.finding_id}
              </small>
            </li>
          ))}
        </ul>
      ) : (
        <small>None recorded</small>
      )}
    </div>
  );
}

export function AddFinding({
  campaignId,
  onChanged,
}: {
  campaignId: string;
  onChanged: (summary: CampaignSummary) => void;
}) {
  const [finding, setFinding] = useState("");
  const [pending, setPending] = useState(false);
  const [message, setMessage] = useState("");
  const [status, setStatus] = useState("");
  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (pending) return;
    setStatus("");
    if (!/^[0-9a-f]{12}$/.test(finding.trim())) {
      setMessage("A finding id is 12 lowercase hex characters.");
      return;
    }
    setPending(true);
    setMessage("");
    try {
      const result = await postJson<{
        added: boolean;
        research_key: string;
        campaign: CampaignSummary;
      }>(`${CAMPAIGN_API}/${campaignId}/findings`, {
        finding_id: finding.trim(),
      });
      onChanged(result.campaign);
      setFinding("");
      setStatus(
        result.added
          ? `Added finding group ${result.research_key}.`
          : `Finding group ${result.research_key} was already in this campaign; nothing changed.`,
      );
    } catch (reason) {
      setMessage(
        reason instanceof Error
          ? reason.message
          : "The finding could not be added",
      );
    } finally {
      setPending(false);
    }
  }
  return (
    <form className="source-review-form campaign-add" onSubmit={submit}>
      <label>
        Finding id
        <input
          value={finding}
          maxLength={12}
          placeholder="12 hex characters"
          onChange={(event) => setFinding(event.target.value)}
        />
      </label>
      <p>
        Adding any finding adds its whole group: every variant linked to it
        across arenas and versions is one row.
      </p>
      <button className="button button-outline" disabled={pending}>
        {pending ? "Adding…" : "Add finding group"}
      </button>
      {message && (
        <p className="source-review-error" role="alert">
          {message}
        </p>
      )}
      {status && <p role="status">{status}</p>}
    </form>
  );
}

/** What the operator can record about a finding group. The window shows ``body``
 *  and keeps ``notice`` and the form's button in sight. */
export function useDisclosure({
  campaignId,
  finding,
  onChanged,
}: {
  campaignId: string;
  finding: CampaignFinding;
  onChanged: (summary: CampaignSummary) => void;
}) {
  const formId = useId();
  const [state, setState] = useState<DisclosureState>(finding.disclosure.state);
  const [note, setNote] = useState("");
  const [reference, setReference] = useState("");
  const [includePoc, setIncludePoc] = useState(false);
  const [includeEvidence, setIncludeEvidence] = useState(false);
  const [pending, setPending] = useState(false);
  const [message, setMessage] = useState("");
  const [saved, setSaved] = useState("");
  const base = `${CAMPAIGN_API}/${campaignId}/findings/${encodeURIComponent(finding.research_key)}`;
  async function refreshSummary() {
    const response = await fetch(`${CAMPAIGN_API}/${campaignId}`, {
      credentials: "same-origin",
      headers: { Accept: "application/json" },
    });
    if (response.ok) onChanged((await response.json()) as CampaignSummary);
  }
  async function save(event: React.FormEvent) {
    event.preventDefault();
    if (pending) return;
    setSaved("");
    if (
      (state === "regressed" || state === "internal") &&
      note.trim().length < 10
    ) {
      setMessage(
        `${STATE_LABEL[state]} needs a note of at least 10 characters.`,
      );
      return;
    }
    setPending(true);
    setMessage("");
    try {
      const summary = await postJson<CampaignSummary>(`${base}/disclosure`, {
        state,
        ...(note.trim() ? { note: note.trim() } : {}),
        ...(reference.trim() ? { reference: reference.trim() } : {}),
      });
      onChanged(summary);
      setNote("");
      setReference("");
      setSaved(`Recorded as ${STATE_LABEL[state].toLowerCase()}.`);
    } catch (reason) {
      setMessage(
        reason instanceof Error
          ? reason.message
          : "The disclosure state could not be saved",
      );
    } finally {
      setPending(false);
    }
  }
  async function bundle() {
    if (pending) return;
    setPending(true);
    setMessage("");
    setSaved("");
    try {
      const result = await postJson<{ bundle_digest: string }>(
        `${base}/bundles`,
        { include_poc: includePoc, include_evidence: includeEvidence },
      );
      await refreshSummary();
      setSaved(`Bundle ${result.bundle_digest.slice(0, 19)}… generated.`);
    } catch (reason) {
      setMessage(
        reason instanceof Error
          ? reason.message
          : "The bundle could not be generated",
      );
    } finally {
      setPending(false);
    }
  }
  const form = (
    <Part title="Disclosure state">
      <form id={formId} className="camp-form" onSubmit={save}>
        <div
          className="camp-tabs"
          role="radiogroup"
          aria-label="Disclosure state"
        >
          {STATES.map((value) => (
            <label key={value} className={state === value ? "on" : ""}>
              <input
                type="radio"
                name="disclosure-state"
                checked={state === value}
                onChange={() => setState(value)}
              />
              {STATE_LABEL[value]}
            </label>
          ))}
        </div>
        <input
          aria-label="Note"
          placeholder="Note (required for regressed and for a return to internal)"
          maxLength={2000}
          value={note}
          onChange={(event) => setNote(event.target.value)}
        />
        <input
          aria-label="Reference"
          placeholder="Reference (optional, for example an advisory id)"
          maxLength={120}
          value={reference}
          onChange={(event) => setReference(event.target.value)}
        />
        <small>
          Each save adds an entry. Earlier entries and the evidence are never
          changed.
        </small>
      </form>
    </Part>
  );
  const record = (
    <>
      <Part title="What the evidence shows">
        <Facts
          facts={[
            ["Outcome", outcomeText(finding)],
            ["Your state", supportText(finding)],
            [
              "Group",
              <>
                <code>{finding.research_key}</code>, {finding.members.length}{" "}
                member{finding.members.length === 1 ? "" : "s"}
              </>,
            ],
          ]}
        />
      </Part>
      <Part title="Identities by verdict">
        <IdentityList title="Affected" entries={finding.identities.affected} />
        <IdentityList
          title="Not observed under controls"
          entries={finding.identities.not_observed_under_controls}
        />
        <IdentityList title="Unknown" entries={finding.identities.unknown} />
        <small>A version that was not run is not listed anywhere.</small>
      </Part>
      <Part title="Disclosure history">
        {finding.disclosure_history.length ? (
          <ul className="source-review-history">
            {finding.disclosure_history.map((entry, index) => (
              <li key={`${entry.at}-${index}`}>
                <StateBadge state={entry.state} />
                {entry.note && <p>{entry.note}</p>}
                {entry.reference && <p>Reference: {entry.reference}</p>}
                <span>
                  {entry.at ? formatObserved(entry.at) : ""} · {entry.actor}
                </span>
              </li>
            ))}
          </ul>
        ) : (
          <p>No entry yet; the state is internal by default.</p>
        )}
        {finding.disclosure_history_total >
          finding.disclosure_history.length && (
          <p>
            Showing the newest {finding.disclosure_history.length} of{" "}
            {finding.disclosure_history_total} entries.
          </p>
        )}
      </Part>
      <Part title="Disclosure bundle">
        <div className="source-review-form campaign-bundle">
          <p>
            A bundle is a file for you to review. Nothing is sent anywhere. By
            default it carries digests only.
          </p>
          <div className="source-review-checks">
            <label>
              <input
                type="checkbox"
                checked={includePoc}
                onChange={(event) => setIncludePoc(event.target.checked)}
              />
              Include PoC text (redacted)
            </label>
            <label>
              <input
                type="checkbox"
                checked={includeEvidence}
                onChange={(event) => setIncludeEvidence(event.target.checked)}
              />
              Include evidence bodies (redacted)
            </label>
          </div>
          {(includePoc || includeEvidence) && (
            <p className="campaign-limit">
              Redaction is pattern-based. Read the bundle before sharing it.
            </p>
          )}
          <button
            type="button"
            className="button button-outline"
            disabled={pending || !finding.available}
            aria-describedby={
              !finding.available
                ? `bundle-why-${finding.research_key}`
                : undefined
            }
            onClick={bundle}
          >
            {pending ? "Working…" : "Generate bundle"}
          </button>
          {!finding.available && (
            <DisabledReason id={`bundle-why-${finding.research_key}`}>
              The finding records are unavailable, so there is nothing to
              bundle. Reopen the source arena to restore them.
            </DisabledReason>
          )}
        </div>
        {finding.bundles.length ? (
          <ul className="source-review-history campaign-bundles">
            {finding.bundles.map((item, index) => (
              <li key={`${item.bundle_digest}-${index}`}>
                <a
                  href={`${CAMPAIGN_API}/${campaignId}/bundles/${encodeURIComponent(item.bundle_digest)}`}
                  download={`disclosure-bundle-${item.bundle_digest.slice(7, 19)}.json`}
                >
                  <code>{item.bundle_digest}</code>
                </a>
                <p>
                  {item.include_poc ? "PoC text included" : "PoC digest only"} ·{" "}
                  {item.include_evidence
                    ? "evidence bodies included"
                    : "evidence digests only"}{" "}
                  · {item.bytes} bytes
                </p>
                {item.unresolved_artifacts > 0 && (
                  <p className="source-review-cut">
                    {item.unresolved_artifacts} artifact
                    {item.unresolved_artifacts === 1 ? "" : "s"} did not resolve
                  </p>
                )}
                <span>
                  {formatObserved(item.at)} · {item.actor}
                </span>
              </li>
            ))}
          </ul>
        ) : (
          <p>No bundle generated yet.</p>
        )}
      </Part>
    </>
  );
  const notice = message ? (
    <p className="camp-notice camp-bad" role="alert">
      {message}
    </p>
  ) : saved ? (
    <p className="camp-notice" role="status">
      {saved}
    </p>
  ) : null;
  return { form, record, notice, formId, pending };
}
