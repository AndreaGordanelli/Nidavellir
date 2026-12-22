import { useEffect, useState } from "react";
import type React from "react";
import { postJson } from "../api";
import type { HttpComparison, HttpRequestGroup } from "../types";
import { Empty, ErrorState, Loading, Panel, useWorkspaceData } from "../ui";

type Pair = { left: string; right: string };
/** Whom each side was sent as, when the tool knows it. */
export type PairNames = { left: string; right: string };

type DiffRow =
  | { kind: "hunk"; text: string }
  | {
      kind: "line";
      left: string | null;
      right: string | null;
      change: "same" | "changed" | "removed" | "added";
    };

/** A unified diff as aligned A/B rows: runs of removals and additions pair
 * up line by line; context lines appear on both sides. */
export function sideBySide(diff: string): DiffRow[] {
  const rows: DiffRow[] = [];
  let removed: string[] = [];
  let added: string[] = [];
  const flush = () => {
    for (let i = 0; i < Math.max(removed.length, added.length); i++) {
      const left = removed[i] ?? null;
      const right = added[i] ?? null;
      rows.push({
        kind: "line",
        left,
        right,
        change:
          left != null && right != null
            ? "changed"
            : left != null
              ? "removed"
              : "added",
      });
    }
    removed = [];
    added = [];
  };
  for (const line of diff.split("\n")) {
    if (line.startsWith("---") || line.startsWith("+++")) continue;
    if (line.startsWith("@@")) {
      flush();
      rows.push({ kind: "hunk", text: line });
    } else if (line.startsWith("-")) removed.push(line.slice(1));
    else if (line.startsWith("+")) added.push(line.slice(1));
    else if (line.startsWith(" ")) {
      flush();
      rows.push({
        kind: "line",
        left: line.slice(1),
        right: line.slice(1),
        change: "same",
      });
    }
  }
  flush();
  return rows;
}

function SideBySideDiff({ diff, label }: { diff: string; label: string }) {
  const rows = sideBySide(diff);
  if (!rows.length) return null;
  return (
    <div className="http-diff" role="table" aria-label={label}>
      <div className="http-diff-head" role="row">
        <span role="columnheader">A</span>
        <span role="columnheader">B</span>
      </div>
      {rows.map((row, index) =>
        row.kind === "hunk" ? (
          <div key={index} className="http-diff-hunk" role="row">
            <span role="cell">{row.text}</span>
          </div>
        ) : (
          <div
            key={index}
            className={`http-diff-row http-diff-${row.change}`}
            role="row"
          >
            <code role="cell" className="http-diff-a">
              {row.left ?? ""}
            </code>
            <code role="cell" className="http-diff-b">
              {row.right ?? ""}
            </code>
          </div>
        ),
      )}
    </div>
  );
}

function ComparedResponses({
  arenaId,
  pair,
  names,
}: {
  arenaId: string;
  pair: Pair;
  names: PairNames;
}) {
  const id = encodeURIComponent(arenaId);
  const { value, error, loading, refresh } = useWorkspaceData<HttpComparison>(
    `/api/console/arenas/${id}/http/comparison?${new URLSearchParams(pair)}`,
  );
  if (error && !value) return <ErrorState message={error} refresh={refresh} />;
  if (loading || !value) return <Loading />;
  return (
    <div className="http-compared-responses">
      <p>{value.interpretation}</p>
      {!!value.unresolved.length && (
        <div className="review-unresolved" role="note">
          <strong>Incomplete comparison</strong>
          <ul>
            {value.unresolved.map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
        </div>
      )}
      <div className="http-detail-columns">
        {[value.left, value.right].map((item, index) => (
          <section key={index} aria-label={`Response ${index ? "B" : "A"}`}>
            <h3>
              {index ? "B" : "A"} · {item.request.method} {item.request.path}
            </h3>
            {(index ? names.right : names.left) && (
              <p>
                Sent as <b>{index ? names.right : names.left}</b>
              </p>
            )}
            <p>
              Status {item.response.status} ·{" "}
              {item.response.body_bytes ?? "unknown"} response bytes
            </p>
            <code>
              {item.response.body_sha256 || "Original body digest unavailable"}
            </code>
            <details>
              <summary>Request</summary>
              <pre>{JSON.stringify(item.request, null, 2)}</pre>
            </details>
            <details>
              <summary>Response headers (projected)</summary>
              <pre>{JSON.stringify(item.response.headers || {}, null, 2)}</pre>
            </details>
            <pre>{item.response.body ?? "Body unavailable"}</pre>
            <a
              href={`/api/arenas/${id}/http/transactions/${encodeURIComponent(item.digest)}`}
            >
              Stored transaction {item.digest}
            </a>
          </section>
        ))}
      </div>
      <h3>Response body differences</h3>
      <p>
        {value.captured_body_equal === null
          ? "Body equality unknown"
          : value.captured_body_equal
            ? "Captured bodies match"
            : "Captured bodies differ"}
        .{" "}
        {value.complete
          ? "Complete captured body comparison."
          : "Review the capture and preview limits above."}
      </p>
      {value.body_diff ? (
        <>
          <SideBySideDiff
            diff={value.body_diff}
            label="Response body diff, side by side"
          />
          <details>
            <summary>Unified diff</summary>
            <pre aria-label="Response body diff">{value.body_diff}</pre>
          </details>
        </>
      ) : (
        <pre aria-label="Response body diff">
          No differences visible in these previews.
        </pre>
      )}
      <h3>Response header differences</h3>
      <p>
        Cookie values, redirect query values and unrecognized headers are
        withheld.
      </p>
      {value.response_headers_diff ? (
        <SideBySideDiff
          diff={value.response_headers_diff}
          label="Response header diff"
        />
      ) : (
        <pre aria-label="Response header diff">
          No differences in projected response headers.
        </pre>
      )}
      <a
        className="inline-action"
        href={`/console/arena/${id}?tab=findings&transaction=${encodeURIComponent(pair.left + "," + pair.right)}`}
      >
        Use both transactions in a finding ↗
      </a>
    </div>
  );
}

export function HttpComparisonWorkbench({
  arenaId,
  pair,
  names,
  onSelect,
}: {
  arenaId: string;
  pair: Pair;
  names: PairNames;
  onSelect: (pair: Pair) => void;
}) {
  const [name, setName] = useState("");
  const [notes, setNotes] = useState("");
  const [leftLabel, setLeftLabel] = useState("A");
  const [rightLabel, setRightLabel] = useState("B");
  useEffect(() => {
    setLeftLabel(names.left || "A");
    setRightLabel(names.right || "B");
  }, [names]);
  const [before, setBefore] = useState<number | null>(null);
  const id = encodeURIComponent(arenaId);
  const { value, error, loading, refresh } = useWorkspaceData<{
    groups: HttpRequestGroup[];
    next_before: number | null;
  }>(
    `/api/console/arenas/${id}/http/request-groups${before ? "?before=" + before : ""}`,
  );
  const [message, setMessage] = useState("");
  const [pending, setPending] = useState(false);
  const ready = Boolean(pair.left && pair.right && pair.left !== pair.right);
  async function save(event: React.FormEvent) {
    event.preventDefault();
    if (!ready || pending) return;
    setPending(true);
    setMessage("");
    try {
      await postJson(`/api/console/arenas/${id}/http/request-groups`, {
        name,
        notes,
        left: { digest: pair.left, label: leftLabel },
        right: { digest: pair.right, label: rightLabel },
      });
      setMessage(
        "Named comparison saved. Both immutable transactions remain linked.",
      );
      setBefore(null);
      refresh();
    } catch (reason) {
      setMessage(
        reason instanceof Error
          ? reason.message
          : "Comparison could not be saved",
      );
    } finally {
      setPending(false);
    }
  }
  function reopen(group: HttpRequestGroup) {
    onSelect({ left: group.left.digest, right: group.right.digest });
    setName(group.name);
    setNotes(group.notes);
    setLeftLabel(group.left.label);
    setRightLabel(group.right.label);
  }
  return (
    <Panel
      title="Compare requests"
      className="http-comparison-panel"
      eyebrow="A / B"
    >
      {!ready && (
        <p>
          Open a request and press Compare, then do the same on a second one. Or
          send a request with a control: both answers open here.
        </p>
      )}
      <details>
        <summary>Set by digest</summary>
        <div className="http-comparison-select">
          <label>
            Transaction A
            <input
              value={pair.left}
              onChange={(event) =>
                onSelect({ ...pair, left: event.target.value })
              }
              maxLength={71}
              placeholder="sha256:…"
            />
          </label>
          <label>
            Transaction B
            <input
              value={pair.right}
              onChange={(event) =>
                onSelect({ ...pair, right: event.target.value })
              }
              maxLength={71}
              placeholder="sha256:…"
            />
          </label>
        </div>
      </details>
      {ready ? (
        <ComparedResponses
          key={`${arenaId}:${pair.left}:${pair.right}`}
          arenaId={arenaId}
          pair={pair}
          names={names}
        />
      ) : (
        <Empty
          title={
            pair.left && pair.left === pair.right
              ? "Both sides are the same record"
              : "Nothing to compare yet"
          }
          detail={
            pair.left && pair.left === pair.right
              ? "The same request got the same answer twice. Choose another account or change the request."
              : "Choose two requests, for example one by the owner and one by another account."
          }
        />
      )}
      {ready && (
        <form onSubmit={save} className="http-group-form">
          <label>
            Group name
            <input
              required
              maxLength={120}
              value={name}
              onChange={(event) => setName(event.target.value)}
              placeholder="Owned versus foreign object"
            />
          </label>
          <div className="http-comparison-select">
            <label>
              A label
              <input
                required
                maxLength={80}
                value={leftLabel}
                onChange={(event) => setLeftLabel(event.target.value)}
              />
            </label>
            <label>
              B label
              <input
                required
                maxLength={80}
                value={rightLabel}
                onChange={(event) => setRightLabel(event.target.value)}
              />
            </label>
          </div>
          <label>
            Research notes
            <textarea
              aria-label="Research notes"
              maxLength={2000}
              rows={3}
              value={notes}
              onChange={(event) => setNotes(event.target.value)}
              placeholder="What changed, and which controls still need checking"
            />
          </label>
          <button className="button button-gold" disabled={pending}>
            {pending ? "Saving…" : "Save named comparison"}
          </button>
          <p>
            Saved groups keep labels, notes and evidence references. Saving
            again creates a new snapshot.
          </p>
        </form>
      )}
      {message && <p role="status">{message}</p>}
      <h3>Saved request groups</h3>
      {error && !value ? (
        <ErrorState message={error} refresh={refresh} />
      ) : loading ? (
        <Loading />
      ) : value?.groups.length ? (
        <div className="http-saved-groups">
          {value.groups.map((group) => (
            <button
              type="button"
              className="button button-outline"
              key={group.group_id}
              onClick={() => reopen(group)}
            >
              {group.name} · {group.left.label} / {group.right.label}
            </button>
          ))}
        </div>
      ) : (
        <p>No saved request groups.</p>
      )}
      <div className="http-pagination">
        {before && (
          <button type="button" onClick={() => setBefore(null)}>
            Newest groups
          </button>
        )}
        {value?.next_before && (
          <button type="button" onClick={() => setBefore(value.next_before)}>
            Older groups →
          </button>
        )}
      </div>
    </Panel>
  );
}
