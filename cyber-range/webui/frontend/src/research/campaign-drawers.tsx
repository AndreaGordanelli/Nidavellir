// RE-07: what an operator reads and decides beside the campaign page: entries that
// nobody confirmed yet, and reports that agents kept but never sent.
import { useEffect, useId, useRef, useState } from "react";
import type React from "react";
import { getJson, postJson } from "../api";
import type { KnowledgeEntry, ReportDraft } from "../types";
import { ErrorState, Loading, formatObserved, useWorkspaceData } from "../ui";
import { arenaHref } from "./campaign-arenas";
import { CAMPAIGN_API } from "./campaign-finding";

export type ReviewView = "claims" | "imported" | "stale";

const VIEWS: Record<
  ReviewView,
  { title: string; detail: string; query: string; empty: string }
> = {
  claims: {
    title: "Unconfirmed entries",
    detail: "Written by agents. Agents already see them, marked as claims.",
    query: "state=claim&origin=agent",
    empty: "Everything the agents wrote down is reviewed.",
  },
  imported: {
    title: "Imported notes",
    detail: "Agents already see them, marked as claims.",
    query: "state=claim&origin=import",
    empty: "Every imported note is reviewed.",
  },
  stale: {
    title: "Entries to recheck",
    detail: "A file they cite changed. Read it as it is now, then decide.",
    query: "stale=true",
    empty: "No entry cites code that changed.",
  },
};
const KIND = {
  fact: "Fact",
  dead_end: "Dead end",
  decision: "Decision",
  note: "Note",
};

function Drawer({
  title,
  detail,
  onClose,
  children,
}: {
  title: string;
  detail: string;
  onClose: () => void;
  children: React.ReactNode;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  useEffect(() => {
    const element = dialog.current;
    if (element && !element.open) element.showModal();
    return () => {
      if (element?.open) element.close();
    };
  }, []);
  return (
    <dialog
      ref={dialog}
      className="source-review-drawer camp-drawer"
      aria-labelledby={titleId}
      onClose={onClose}
    >
      <div className="source-review-drawer-head">
        <div>
          <h2 id={titleId}>{title}</h2>
          <p>{detail}</p>
        </div>
        <button
          type="button"
          className="button button-outline"
          onClick={() => dialog.current?.close()}
        >
          Close
        </button>
      </div>
      {children}
    </dialog>
  );
}

function Entry({
  campaignId,
  entry,
  onDecided,
}: {
  campaignId: string;
  entry: KnowledgeEntry;
  onDecided: () => void;
}) {
  const base = `${CAMPAIGN_API}/${campaignId}`;
  const [full, setFull] = useState<KnowledgeEntry | null>(null);
  const [form, setForm] = useState<"correct" | "reject" | null>(null);
  const [title, setTitle] = useState(entry.title);
  const [text, setText] = useState("");
  const [note, setNote] = useState("");
  const [pending, setPending] = useState(false);
  const [message, setMessage] = useState("");
  const shown = full ?? entry;

  async function run(action: () => Promise<void>) {
    if (pending) return;
    setPending(true);
    setMessage("");
    try {
      await action();
    } catch (reason) {
      setMessage(reason instanceof Error ? reason.message : "Not saved");
    } finally {
      setPending(false);
    }
  }
  // The list shortens long entries; a correction starts from the whole text.
  async function whole() {
    if (full) return full;
    const found = await getJson<KnowledgeEntry>(
      `${base}/context/${encodeURIComponent(entry.ref)}`,
    );
    setFull(found);
    return found;
  }
  const review = (state: "confirmed" | "rejected") =>
    run(async () => {
      await postJson(`${base}/knowledge/${entry.ref.slice(10)}/review`, {
        state,
        ...(note.trim() ? { note: note.trim() } : {}),
      });
      onDecided();
    });
  // A new entry takes the place of the old one and cites the code as it is now.
  const replace = (changed?: { title: string; text: string }) =>
    run(async () => {
      const old = await whole();
      await postJson(`${base}/knowledge`, {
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
        replaces: entry.ref,
      });
      onDecided();
    });

  return (
    <li className="camp-entry">
      <small>
        {KIND[entry.kind]} by {entry.by}, {formatObserved(entry.at)}
        {entry.source_file && ` · from ${entry.source_file}`}
        {entry.source_heading && `, ${entry.source_heading}`}
      </small>
      {form !== "correct" && (
        <>
          <h3>{shown.title}</h3>
          <p>{shown.text}</p>
          {shown.shortened && (
            <button
              type="button"
              className="camp-link"
              disabled={pending}
              onClick={() => void run(async () => void (await whole()))}
            >
              Show the whole text
            </button>
          )}
        </>
      )}
      {entry.cites.map((cite, index) => (
        <span key={index} className="camp-cite">
          <a
            href={`/console/research/campaigns/${campaignId}/code?${new URLSearchParams(
              {
                source: cite.source,
                path: cite.path,
                line: String(cite.start ?? 1),
              },
            )}`}
          >
            <code>
              {cite.path}
              {cite.start && `:${cite.start}`}
              {cite.end && cite.end !== cite.start && `-${cite.end}`}
            </code>
          </a>
          {cite.stale && (
            <small className="camp-warn">
              changed since {cite.commit.slice(0, 12)}
            </small>
          )}
        </span>
      ))}
      {form === "correct" ? (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            void replace({ title: title.trim(), text: text.trim() });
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
              rows={6}
              value={text}
              onChange={(event) => setText(event.target.value)}
            />
          </label>
          <div className="camp-decide">
            <button className="camp-button gold" disabled={pending}>
              Save as confirmed
            </button>
            <button
              type="button"
              className="camp-button"
              onClick={() => setForm(null)}
            >
              Cancel
            </button>
          </div>
        </form>
      ) : form === "reject" ? (
        <form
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
          <div className="camp-decide">
            <button className="camp-button gold" disabled={pending}>
              Reject
            </button>
            <button
              type="button"
              className="camp-button"
              onClick={() => setForm(null)}
            >
              Cancel
            </button>
          </div>
        </form>
      ) : (
        <div className="camp-decide">
          <button
            type="button"
            className="camp-button gold"
            disabled={pending}
            onClick={() => void (entry.stale ? replace() : review("confirmed"))}
          >
            {entry.stale ? "Still true" : "Confirm"}
          </button>
          <button
            type="button"
            className="camp-button"
            disabled={pending}
            onClick={() =>
              void run(async () => {
                setText((await whole()).text);
                setForm("correct");
              })
            }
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
        </div>
      )}
      {message && (
        <p className="source-review-error" role="alert">
          {message}
        </p>
      )}
    </li>
  );
}

export function ReviewDrawer({
  campaignId,
  view,
  onDecided,
  onClose,
}: {
  campaignId: string;
  view: ReviewView;
  onDecided: () => void;
  onClose: () => void;
}) {
  const { title, detail, query, empty } = VIEWS[view];
  const [offset, setOffset] = useState(0);
  const { value, error, refresh } = useWorkspaceData<{
    total: number;
    results: KnowledgeEntry[];
    next_offset: number | null;
  }>(`${CAMPAIGN_API}/${campaignId}/context?${query}&offset=${offset}`);
  // Decided entries leave the list, so a later page can run empty.
  useEffect(() => {
    if (value && !value.results.length && offset) setOffset(0);
  }, [value, offset]);
  return (
    <Drawer title={title} detail={detail} onClose={onClose}>
      {error && !value ? (
        <ErrorState message={error} refresh={refresh} />
      ) : !value ? (
        <Loading />
      ) : value.results.length ? (
        <>
          <ul className="camp-entries">
            {value.results.map((entry) => (
              <Entry
                key={entry.ref}
                campaignId={campaignId}
                entry={entry}
                onDecided={() => {
                  refresh();
                  onDecided();
                }}
              />
            ))}
          </ul>
          {value.total > value.results.length && (
            <div className="http-pagination">
              <button
                type="button"
                disabled={!offset}
                onClick={() => setOffset(0)}
              >
                ← Newest
              </button>
              <span>
                {offset + 1} to {offset + value.results.length} of {value.total}
              </span>
              <button
                type="button"
                disabled={value.next_offset === null}
                onClick={() => setOffset(value.next_offset ?? 0)}
              >
                Older →
              </button>
            </div>
          )}
        </>
      ) : (
        <p role="status">{empty}</p>
      )}
    </Drawer>
  );
}

export function DraftDrawer({
  draft,
  onClose,
}: {
  draft: ReportDraft;
  onClose: () => void;
}) {
  return (
    <Drawer
      title={draft.title || "Untitled report"}
      detail={`Kept for ${draft.by} on ${formatObserved(draft.saved_at)}. It is not a finding until the agent sends it again.`}
      onClose={onClose}
    >
      <dl className="camp-draft">
        {Object.entries(draft.fields)
          .filter(([name, value]) => name !== "title" && value)
          .map(([name, value]) => (
            <div key={name}>
              <dt>{name.replaceAll("_", " ")}</dt>
              <dd>
                {typeof value === "string"
                  ? value
                  : JSON.stringify(value, null, 2)}
              </dd>
            </div>
          ))}
      </dl>
      <p>
        <a href={arenaHref(draft.arena_id)}>Open its arena</a>
      </p>
    </Drawer>
  );
}
