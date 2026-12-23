// RE-07: what opens beside a list: a hypothesis, a finding, a kept report or an entry.
import { useEffect, useState } from "react";
import type React from "react";
import { getJson, postJson } from "../api";
import { openDirection } from "../shared/direction";
import type {
  CampaignFinding,
  CampaignOverview,
  CampaignSummary,
  HypothesisView,
  KnowledgeEntry,
  ReportDraft,
  ResearchStep,
} from "../types";
import { ErrorState, Loading, formatObserved, useWorkspaceData } from "../ui";
import { arenaHref } from "./campaign-arenas";
import {
  CAMPAIGN_API,
  CAPTION,
  STATE_LABEL,
  useDisclosure,
} from "./campaign-finding";
import { Step, capital, day } from "./campaign-text";
import { Facts, Part, Window, type Address } from "./campaign-window";

const text = (value: unknown) => (typeof value === "string" ? value : "");
const codeHref = (
  campaignId: string,
  source: string,
  path: string,
  line?: number | null,
) =>
  `/console/research/campaigns/${campaignId}/code?${new URLSearchParams({
    source,
    path,
    ...(line ? { line: String(line) } : {}),
  })}`;

type HypothesisRecord = HypothesisView & {
  last_steps: ResearchStep[];
  steps_total: number;
  knowledge: { ref: string; title: string }[];
};

export function HypothesisDetail({
  campaignId,
  id,
  tick,
  address,
}: {
  campaignId: string;
  id: string;
  tick: number;
  address: Address;
}) {
  const { value, error, refresh } = useWorkspaceData<HypothesisRecord>(
    `${CAMPAIGN_API}/${campaignId}/context/${encodeURIComponent(`hypothesis:${id}`)}`,
  );
  useEffect(() => {
    if (tick) refresh();
  }, [tick]);
  const state = value
    ? value.status === "tested"
      ? (value.outcome ?? "decided")
      : value.steps_total || value.probes_used
        ? "testing"
        : "open"
    : "";
  const flow = value?.contract.source_sink as
    { source?: string; sink?: string } | undefined;
  const files = [
    ...new Map(
      (value?.last_steps ?? [])
        .filter((step) => step.tool === "code" && step.method !== "search")
        .map((step) => {
          const path = (step.target ?? "").replace(/:\d+-\d+$/, "");
          return [`${step.node} ${path}`, { source: step.node ?? "", path }];
        }),
    ).values(),
  ];
  return (
    <Window
      id="detail"
      address={address}
      title={id}
      count={capital(state)}
      onClose={() => address.change({ item: null, big: null })}
      foot={
        value && (
          <>
            <button
              type="button"
              className="camp-button gold"
              onClick={() => openDirection({ hypothesis: id })}
            >
              Direct the agents
            </button>
            {value.status === "open" && (
              <button
                type="button"
                className="camp-button"
                onClick={() =>
                  openDirection({ kind: "stop_hypothesis", hypothesis: id })
                }
              >
                Stop hypothesis
              </button>
            )}
          </>
        )
      }
    >
      {error && !value ? (
        <ErrorState message={error} refresh={refresh} />
      ) : !value ? (
        <Loading />
      ) : (
        <div className="camp-detail">
          <div>
            <h3>{text(value.contract.invariant) || id}</h3>
            <small>
              Registered by {value.registered_by}, {day(value.registered_at)}
            </small>
          </div>
          <Facts
            facts={[
              [
                "State",
                `${capital(state)}${value.note ? `. ${value.note}` : ""}`,
              ],
              ["Probes left", `${value.probes_left} of ${value.probe_budget}`],
              [
                "From, to",
                flow?.source && (
                  <>
                    <code>{flow.source}</code> to <code>{flow.sink}</code>
                  </>
                ),
              ],
              ["Sign of a flaw", text(value.contract.expected_observable)],
              ["Control", text(value.contract.negative_control)],
              ["Stops when", text(value.contract.stop_condition)],
              [
                "Arena",
                <a href={arenaHref(value.arena_id)}>Open where it began</a>,
              ],
            ]}
          />
          <Part
            title={`Last steps (${value.last_steps.length} of ${value.steps_total})`}
          >
            {value.last_steps.length ? (
              <ul className="camp-steps">
                {value.last_steps.map((step) => (
                  <li key={step.id}>
                    <span>
                      <Step step={step} />
                    </span>
                    <small>
                      {step.actor}, {day(step.at)}
                    </small>
                  </li>
                ))}
              </ul>
            ) : (
              <small>Not started</small>
            )}
          </Part>
          <Part title={`Code read in these steps (${files.length})`}>
            {files.length ? (
              <ul>
                {files.map((file) => (
                  <li key={`${file.source} ${file.path}`}>
                    <a
                      href={codeHref(campaignId, file.source, file.path)}
                      title={file.path}
                    >
                      <code>{file.path.split("/").slice(-2).join("/")}</code>
                    </a>
                  </li>
                ))}
              </ul>
            ) : (
              <small>None</small>
            )}
          </Part>
          <Part title={`Written down for it (${value.knowledge.length})`}>
            {value.knowledge.length ? (
              <ul>
                {value.knowledge.map((entry) => (
                  <li key={entry.ref}>
                    <button
                      type="button"
                      className="camp-link"
                      onClick={() =>
                        address.go({
                          view: "knowledge",
                          show: "all",
                          item: entry.ref,
                        })
                      }
                    >
                      {entry.title}
                    </button>
                  </li>
                ))}
              </ul>
            ) : (
              <small>Nothing yet</small>
            )}
          </Part>
        </div>
      )}
    </Window>
  );
}

export type FindingRow = CampaignOverview["findings"][number] & {
  /** Added by id from outside this campaign, whose record has no report of it. */
  elsewhere?: boolean;
};

const need = (name: string) =>
  name === "Technically verified" ? "Your verification" : name;

function FindingReport({
  campaignId,
  row,
  address,
}: {
  campaignId: string;
  row: FindingRow;
  address: Address;
}) {
  const { value, error } = useWorkspaceData<{
    report: Record<string, unknown> & { writeup?: Record<string, unknown> };
  }>(`${CAMPAIGN_API}/${campaignId}/context/finding:${row.finding_id}`);
  const written = value?.report.writeup ?? {};
  const hypothesis = text(value?.report.hypothesis_id);
  return (
    <>
      {hypothesis && (
        <Part title="Hypothesis">
          <button
            type="button"
            className="camp-link"
            onClick={() =>
              address.go({ view: "hypotheses", show: "all", item: hypothesis })
            }
          >
            {hypothesis}
          </button>
        </Part>
      )}
      {["summary", "impact", "description", "remediation"].map(
        (name) =>
          text(written[name]) && (
            <Part key={name} title={capital(name)}>
              <p className="camp-text">{text(written[name])}</p>
            </Part>
          ),
      )}
      {error && !value && (
        <small>The report could not be loaded: {error}</small>
      )}
    </>
  );
}

function FindingWindow({
  campaignId,
  row,
  address,
  disclosure,
}: {
  campaignId: string;
  row: FindingRow;
  address: Address;
  disclosure?: ReturnType<typeof useDisclosure>;
}) {
  const arena = (
    <a
      className={`camp-button${row.verified ? "" : " gold"}`}
      href={`${arenaHref(row.arena_id)}?tab=findings&finding=${row.finding_id}`}
    >
      {row.verified ? "Open in its arena" : "Check in its arena"}
    </a>
  );
  const save = disclosure && (
    <button
      form={disclosure.formId}
      className={`camp-button${row.verified ? " gold" : ""}`}
      disabled={disclosure.pending}
    >
      {disclosure.pending ? "Working…" : "Save disclosure state"}
    </button>
  );
  return (
    <Window
      id="detail"
      address={address}
      title="Finding"
      count={STATE_LABEL[row.disclosure]}
      onClose={() => address.change({ item: null, big: null })}
      notice={disclosure?.notice}
      foot={
        row.verified ? (
          <>
            {save}
            {arena}
          </>
        ) : (
          <>
            {arena}
            {save}
          </>
        )
      }
    >
      <div className="camp-detail">
        <div>
          <h3>{row.title}</h3>
          <small>
            {row.finding_id}, reported by {row.by}, {day(row.reported_at)}
          </small>
        </div>
        <Facts
          facts={[
            [
              "Severity",
              `${row.severity ? capital(row.severity) : "Not rated"}, ${row.cwe || "no CWE"}`,
            ],
            ["Evidence", <Evidence row={row} />],
            [
              "Still needs",
              row.needs.length
                ? row.needs.map(need).join(", ")
                : (row.next ?? "Nothing"),
            ],
          ]}
        />
        {disclosure?.form}
        {row.elsewhere ? (
          <small>
            The report is not part of this campaign&apos;s record. Open it in
            its arena.
          </small>
        ) : (
          <FindingReport campaignId={campaignId} row={row} address={address} />
        )}
        {disclosure?.record}
        {disclosure && <small>{CAPTION}</small>}
      </div>
    </Window>
  );
}

function WithDisclosure({
  group,
  onChanged,
  ...rest
}: {
  campaignId: string;
  row: FindingRow;
  address: Address;
  group: CampaignFinding;
  onChanged: (summary: CampaignSummary) => void;
}) {
  const disclosure = useDisclosure({
    campaignId: rest.campaignId,
    finding: group,
    onChanged,
  });
  return <FindingWindow {...rest} disclosure={disclosure} />;
}

export function FindingDetail({
  group,
  onChanged,
  ...rest
}: {
  campaignId: string;
  row: FindingRow;
  address: Address;
  group?: CampaignFinding;
  onChanged: (summary: CampaignSummary) => void;
}) {
  return group ? (
    <WithDisclosure {...rest} group={group} onChanged={onChanged} />
  ) : (
    <FindingWindow {...rest} />
  );
}

export function Evidence({ row }: { row: FindingRow }) {
  return row.verdict === "refuted" ? (
    <>Refuted</>
  ) : row.verified ? (
    <span className="camp-ok">Verified</span>
  ) : (
    <span className="camp-warn">Not verified</span>
  );
}

export function DraftDetail({
  draft,
  address,
}: {
  draft: ReportDraft;
  address: Address;
}) {
  return (
    <Window
      id="detail"
      address={address}
      title="Unsent report"
      count="Not a finding yet"
      onClose={() => address.change({ item: null, big: null })}
      foot={
        <a className="camp-button gold" href={arenaHref(draft.arena_id)}>
          Open its arena
        </a>
      }
    >
      <div className="camp-detail">
        <div>
          <h3>{draft.title || "Untitled report"}</h3>
          <small>
            Kept for {draft.by} on {formatObserved(draft.saved_at)}. It is not a
            finding until the agent sends it again.
          </small>
        </div>
        {Object.entries(draft.fields)
          .filter(([name, value]) => name !== "title" && value)
          .map(([name, value]) => (
            <Part
              key={name}
              title={
                name === "cwe" ? "CWE" : capital(name.replaceAll("_", " "))
              }
            >
              <p className="camp-text">
                {typeof value === "string"
                  ? value
                  : JSON.stringify(value, null, 2)}
              </p>
            </Part>
          ))}
      </div>
    </Window>
  );
}

export const KIND: Record<KnowledgeEntry["kind"], string> = {
  fact: "Fact",
  dead_end: "Dead end",
  decision: "Decision",
  note: "Note",
};
const ENTRY_STATE: Record<KnowledgeEntry["state"], string> = {
  claim: "Unconfirmed",
  confirmed: "Confirmed",
  rejected: "Rejected",
  replaced: "Replaced",
};

/** An entry with the operator's decision on it. */
export function EntryDetail({
  campaignId,
  id,
  address,
  onDecided,
}: {
  campaignId: string;
  id: string;
  address: Address;
  onDecided: () => void;
}) {
  const base = `${CAMPAIGN_API}/${campaignId}`;
  const {
    value: entry,
    error,
    refresh,
  } = useWorkspaceData<KnowledgeEntry>(
    `${base}/context/${encodeURIComponent(id)}`,
  );
  const [form, setForm] = useState<"correct" | "reject" | null>(null);
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [note, setNote] = useState("");
  const [pending, setPending] = useState(false);
  const [message, setMessage] = useState("");

  async function run(action: () => Promise<unknown>) {
    if (pending) return;
    setPending(true);
    setMessage("");
    try {
      await action();
      onDecided();
    } catch (reason) {
      setMessage(reason instanceof Error ? reason.message : "Not saved");
    } finally {
      setPending(false);
    }
  }
  const review = (state: "confirmed" | "rejected") =>
    run(() =>
      postJson(`${base}/knowledge/${id.slice(10)}/review`, {
        state,
        ...(note.trim() ? { note: note.trim() } : {}),
      }),
    );
  // A new entry takes the place of the old one and cites the code as it is now.
  const replace = (old: KnowledgeEntry, changed?: object) =>
    run(() =>
      postJson(`${base}/knowledge`, {
        kind: old.kind,
        title: old.title,
        text: old.text,
        ...changed,
        steps: old.steps,
        hypothesis_id: old.hypothesis_id ?? null,
        cites: old.cites.map(({ source, path, start, end, symbol }) => ({
          source,
          path,
          start,
          end,
          symbol,
        })),
        replaces: old.ref,
      }),
    );
  const live = entry?.state === "claim" || entry?.state === "confirmed";
  const cancel = (
    <button type="button" className="camp-button" onClick={() => setForm(null)}>
      Cancel
    </button>
  );
  let foot: React.ReactNode = null;
  if (entry && form)
    foot = (
      <>
        <button
          form="camp-entry"
          className="camp-button gold"
          disabled={pending}
        >
          {form === "correct" ? "Save as confirmed" : "Reject"}
        </button>
        {cancel}
      </>
    );
  else if (entry && live)
    foot = (
      <>
        {(entry.stale || entry.state === "claim") && (
          <button
            type="button"
            className="camp-button gold"
            disabled={pending}
            onClick={() =>
              void (entry.stale ? replace(entry) : review("confirmed"))
            }
          >
            {entry.stale ? "Still true" : "Confirm"}
          </button>
        )}
        <button
          type="button"
          className="camp-button"
          disabled={pending}
          onClick={() => {
            setTitle(entry.title);
            setBody(entry.text);
            setForm("correct");
          }}
        >
          Correct
        </button>
        <button
          type="button"
          className="camp-button"
          disabled={pending}
          onClick={() => setForm("reject")}
        >
          Reject
        </button>
        <span className="camp-gap" />
        <small>The next one opens by itself</small>
      </>
    );
  return (
    <Window
      id="detail"
      address={address}
      title={entry ? KIND[entry.kind] : "Entry"}
      count={entry && ENTRY_STATE[entry.state]}
      onClose={() => address.change({ item: null, big: null })}
      notice={
        message && (
          <p className="camp-notice camp-bad" role="alert">
            {message}
          </p>
        )
      }
      foot={foot}
    >
      {error && !entry ? (
        <ErrorState message={error} refresh={refresh} />
      ) : !entry ? (
        <Loading />
      ) : (
        <div className="camp-detail">
          {form === "reject" && (
            <form
              id="camp-entry"
              className="camp-form"
              onSubmit={(event) => {
                event.preventDefault();
                void review("rejected");
              }}
            >
              <label>
                Why (optional). An agent that records it again is told.
                <input
                  autoFocus
                  maxLength={1000}
                  value={note}
                  onChange={(event) => setNote(event.target.value)}
                />
              </label>
            </form>
          )}
          {form === "correct" ? (
            <form
              id="camp-entry"
              className="camp-form"
              onSubmit={(event) => {
                event.preventDefault();
                void replace(entry, {
                  title: title.trim(),
                  text: body.trim(),
                });
              }}
            >
              <label>
                Title
                <input
                  required
                  maxLength={200}
                  value={title}
                  onChange={(event) => setTitle(event.target.value)}
                />
              </label>
              <label>
                Text
                <textarea
                  required
                  rows={12}
                  value={body}
                  onChange={(event) => setBody(event.target.value)}
                />
              </label>
            </form>
          ) : (
            <>
              <div>
                <h3>{entry.title}</h3>
                <small>
                  {KIND[entry.kind]} by {entry.by}, {day(entry.at)}
                  {entry.source_file && `, from ${entry.source_file}`}
                  {entry.source_heading && `, ${entry.source_heading}`}.
                  {entry.state === "claim" &&
                    " Agents already see it, marked as a claim."}
                </small>
              </div>
              <p className="camp-text">{entry.text}</p>
            </>
          )}
          <Part title={`Code it cites (${entry.cites.length})`}>
            {entry.cites.length ? (
              <ul>
                {entry.cites.map((cite, index) => (
                  <li key={index}>
                    <a
                      href={codeHref(
                        campaignId,
                        cite.source,
                        cite.path,
                        cite.start,
                      )}
                    >
                      <code>
                        {cite.path}
                        {cite.start && `:${cite.start}`}
                        {cite.end && cite.end !== cite.start && `-${cite.end}`}
                      </code>
                    </a>
                    {cite.stale && (
                      <small className="camp-warn">
                        changed since {cite.commit.slice(0, 12)}. Read it as it
                        is now, then decide.
                      </small>
                    )}
                  </li>
                ))}
              </ul>
            ) : (
              <small>None</small>
            )}
          </Part>
          {entry.hypothesis_id && (
            <Part title="Hypothesis">
              <button
                type="button"
                className="camp-link"
                onClick={() =>
                  address.go({
                    view: "hypotheses",
                    show: "all",
                    item: entry.hypothesis_id ?? null,
                  })
                }
              >
                {entry.hypothesis_id}
              </button>
            </Part>
          )}
          {entry.steps.length > 0 && (
            <Part title={`Steps it rests on (${entry.steps.length})`}>
              <Steps base={base} ids={entry.steps} />
            </Part>
          )}
        </div>
      )}
    </Window>
  );
}

function Steps({ base, ids }: { base: string; ids: number[] }) {
  const [steps, setSteps] = useState<ResearchStep[] | null>(null);
  const key = ids.join(",");
  useEffect(() => {
    const controller = new AbortController();
    Promise.all(
      ids.map((id) =>
        getJson<ResearchStep>(`${base}/context/step:${id}`, controller.signal),
      ),
    )
      .then(setSteps)
      .catch(() => undefined);
    return () => controller.abort();
  }, [base, key]);
  if (!steps) return <small>{ids.map((id) => `#${id}`).join(", ")}</small>;
  return (
    <ul className="camp-steps">
      {steps.map((step) => (
        <li key={step.id}>
          <span>
            <Step step={step} />
          </span>
          <small>
            {step.actor}, {day(step.at)}
          </small>
        </li>
      ))}
    </ul>
  );
}
