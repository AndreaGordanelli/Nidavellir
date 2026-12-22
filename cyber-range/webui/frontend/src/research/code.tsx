// RE-04: the campaign's pinned source, with the tools an agent has: search, read,
// history and compare. Every lookup is recorded and marks the map of opened files.
import { useEffect, useMemo, useState } from "react";
import type React from "react";
import { postJson } from "../api";
import { HypothesisBar } from "../arena/tool-frame";
import { navigate } from "../router";
import { useSelectedHypothesis } from "../shared/selection";
import type { CodeMap, CodeSource, HypothesisPage } from "../types";
import {
  Empty,
  ErrorState,
  Loading,
  PageHead,
  Panel,
  formatObserved,
  useWorkspaceData,
} from "../ui";
import "./source-review.css";
import "./code.css";

const API = "/api/console/research/campaigns";
const LINES = 300;

type Match = {
  path: string;
  line: number;
  text: string;
  status?: string;
  classification?: string;
};
type SearchAnswer = {
  query: string;
  matches: Match[];
  total: number;
  total_complete: boolean;
  next_offset: number | null;
  note?: string;
};
type ReadAnswer = {
  commit: string;
  pinned: boolean;
  path: string;
  kind: "file" | "directory";
  entries?: { name: string; kind: string }[];
  total?: number;
  start: number;
  end: number;
  total_lines: number;
  next_start: number | null;
  truncated: boolean;
  text: string;
};
type HistoryAnswer = {
  commits: { commit: string; author: string; at: string; subject: string }[];
  next_offset: number | null;
};
type CompareAnswer = {
  from_commit: string;
  to_commit: string;
  patch?: string;
  files?: {
    path: string;
    change: string;
    added: number | null;
    removed: number | null;
  }[];
  total?: number;
  next_offset: number | null;
};
type Place = { source: string; path: string; line: number; ref: string };

const reasonText = (reason: unknown) =>
  reason instanceof Error ? reason.message : "The lookup failed";
const short = (commit: string) => commit.slice(0, 12);

function place(): Place {
  const query = new URLSearchParams(window.location.search);
  return {
    source: query.get("source") ?? "",
    path: query.get("path") ?? "",
    line: Math.max(1, Number(query.get("line")) || 1),
    ref: query.get("ref") ?? "",
  };
}

function PinForm({
  campaignId,
  onPinned,
}: {
  campaignId: string;
  onPinned: (map: CodeMap) => void;
}) {
  const { value, error, refresh } = useWorkspaceData<{
    checkouts: { name: string; head: string | null; problem: string | null }[];
    rule_packs: Record<string, string[]>;
  }>("/api/console/research/checkouts");
  const [form, setForm] = useState({
    checkout: "",
    ref: "",
    name: "",
    pack: "",
  });
  const [message, setMessage] = useState("");
  const [pending, setPending] = useState(false);
  const usable = value?.checkouts.filter((item) => !item.problem) ?? [];
  const refused = value?.checkouts.filter((item) => item.problem) ?? [];
  const set =
    (key: keyof typeof form) =>
    (event: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) =>
      setForm({ ...form, [key]: event.target.value });
  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (pending) return;
    setPending(true);
    setMessage("");
    try {
      onPinned(
        await postJson<CodeMap>(`${API}/${campaignId}/sources`, {
          checkout: form.checkout,
          name: form.name.trim() || form.checkout,
          ref: form.ref.trim() || "HEAD",
          ...(form.pack ? { rule_pack: form.pack } : {}),
        }),
      );
    } catch (reason) {
      setMessage(reasonText(reason));
    } finally {
      setPending(false);
    }
  }
  if (error && !value) return <ErrorState message={error} refresh={refresh} />;
  if (!value) return <Loading />;
  return (
    <form className="code-pin" onSubmit={submit}>
      <label>
        Checkout
        <select required value={form.checkout} onChange={set("checkout")}>
          <option value="">Choose a checkout</option>
          {usable.map((item) => (
            <option key={item.name}>{item.name}</option>
          ))}
        </select>
      </label>
      <label>
        Commit, tag or branch
        <input
          maxLength={64}
          placeholder="HEAD"
          value={form.ref}
          onChange={set("ref")}
        />
      </label>
      <label>
        Name here
        <input
          maxLength={64}
          placeholder={form.checkout || "same as the checkout"}
          value={form.name}
          onChange={set("name")}
        />
      </label>
      <label>
        Rule pack
        <select value={form.pack} onChange={set("pack")}>
          <option value="">None</option>
          {Object.keys(value.rule_packs).map((name) => (
            <option key={name}>{name}</option>
          ))}
        </select>
      </label>
      <button
        className="button button-gold"
        disabled={pending || !form.checkout}
      >
        {pending ? "Pinning…" : "Pin source"}
      </button>
      <p>
        Agents bound to this campaign&apos;s arenas can then read it. The same
        name again moves the pin to another commit.
      </p>
      {!usable.length && (
        <p>
          No usable checkout is provisioned. Put full Git clones below{" "}
          <code>RESEARCH_SOURCES_HOST_DIR</code>.
        </p>
      )}
      {refused.map((item) => (
        <p key={item.name}>
          <code>{item.name}</code> cannot be pinned: {item.problem}.
        </p>
      ))}
      {message && (
        <p className="form-error" role="alert">
          {message}
        </p>
      )}
    </form>
  );
}

function Areas({
  source,
  under,
  onOpen,
}: {
  source: CodeSource;
  under: string;
  onOpen: (area: string) => void;
}) {
  return (
    <ul className="code-areas">
      {source.areas.map((area) => (
        <li key={area.area + area.only_own_files}>
          <button
            type="button"
            onClick={() => onOpen(area.area.replace(/^\.\//, ""))}
          >
            <span className="code-area-name">
              {area.area}
              {area.only_own_files && " (its own files)"}
            </span>
            <progress
              max={area.files || 1}
              value={area.opened}
              aria-label={`${area.opened} of ${area.files} files opened`}
            />
            <span>
              {area.opened} of {area.files}
              {area.changed_since > 0 && (
                <em> · {area.changed_since} changed since</em>
              )}
            </span>
          </button>
        </li>
      ))}
      {!source.areas.length && under && <li>Nothing below {under}.</li>}
    </ul>
  );
}

function Reader({
  at,
  read,
  ask,
  go,
}: {
  at: Place;
  read: ReadAnswer;
  ask: <T>(op: string, body: object) => Promise<T>;
  go: (next: Partial<Place>) => void;
}) {
  const [tab, setTab] = useState<"text" | "history" | "patch">("text");
  const [history, setHistory] = useState<HistoryAnswer | null>(null);
  const [change, setChange] = useState<CompareAnswer | null>(null);
  const [message, setMessage] = useState("");
  const parents = at.path.split("/").slice(0, -1);
  useEffect(() => {
    setTab("text");
    setHistory(null);
    setChange(null);
    setMessage("");
  }, [at.path, at.source, at.ref]);
  useEffect(() => {
    // The list scrolls, not the page.
    const line = document.getElementById(`L${at.line}`);
    const list = line?.parentElement;
    if (line && list)
      list.scrollTop =
        at.line > 1
          ? line.offsetTop - list.offsetTop - list.clientHeight / 3
          : 0;
  }, [read, at.line]);
  async function showHistory(offset = 0) {
    setTab("history");
    setMessage("");
    if (history && !offset) return;
    try {
      const page = await ask<HistoryAnswer>("history", {
        path: at.path,
        offset,
      });
      setHistory(
        offset && history
          ? { ...page, commits: [...history.commits, ...page.commits] }
          : page,
      );
    } catch (reason) {
      setMessage(reasonText(reason));
    }
  }
  async function showChange(commit: string) {
    setTab("patch");
    setChange(null);
    setMessage("");
    try {
      setChange(
        await ask<CompareAnswer>("compare", {
          path: at.path,
          from_ref: `${commit}~1`,
          to_ref: commit,
        }),
      );
    } catch (reason) {
      setMessage(reasonText(reason));
    }
  }
  return (
    <section className="tool-work code-reader" aria-label="File">
      <div className="code-path">
        <nav aria-label="Path">
          <button type="button" onClick={() => go({ path: "", line: 1 })}>
            {at.source}
          </button>
          {parents.map((part, index) => (
            <button
              type="button"
              key={index}
              onClick={() =>
                go({ path: parents.slice(0, index + 1).join("/"), line: 1 })
              }
            >
              / {part}
            </button>
          ))}
          {at.path && <strong>/ {at.path.split("/").pop()}</strong>}
        </nav>
        <code title={read.commit}>
          {short(read.commit)}
          {!read.pinned && " (not the pinned commit)"}
        </code>
        {!read.pinned && (
          <button
            type="button"
            className="link-button"
            onClick={() => go({ ref: "" })}
          >
            Back to the pin
          </button>
        )}
      </div>
      {at.path && (
        <div className="segmented code-tabs">
          <button
            type="button"
            aria-pressed={tab === "text"}
            onClick={() => setTab("text")}
          >
            {read.kind === "file" ? "File" : "Entries"}
          </button>
          <button
            type="button"
            aria-pressed={tab === "history"}
            onClick={() => showHistory()}
          >
            History
          </button>
          {(change || tab === "patch") && (
            <button
              type="button"
              aria-pressed={tab === "patch"}
              onClick={() => setTab("patch")}
            >
              Change
            </button>
          )}
        </div>
      )}
      {message && (
        <p className="form-error" role="alert">
          {message}
        </p>
      )}
      {tab === "history" ? (
        <ul className="code-history">
          {history?.commits.map((item) => (
            <li key={item.commit}>
              <span>{item.subject}</span>
              <small>
                {formatObserved(item.at)} · {item.author}
              </small>
              <span className="code-history-act">
                <button
                  type="button"
                  className="link-button"
                  onClick={() => showChange(item.commit)}
                >
                  What changed
                </button>
                <button
                  type="button"
                  className="link-button"
                  onClick={() => go({ ref: item.commit, line: 1 })}
                >
                  Read at {short(item.commit)}
                </button>
              </span>
            </li>
          ))}
          {history?.next_offset && (
            <li>
              <button
                type="button"
                className="link-button"
                onClick={() => showHistory(history.next_offset ?? 0)}
              >
                Older commits
              </button>
            </li>
          )}
        </ul>
      ) : tab === "patch" ? (
        change &&
        (change.patch !== undefined ? (
          <pre className="code-patch">
            {change.patch.split("\n").map((line, index) => (
              <span
                key={index}
                className={
                  line.startsWith("+")
                    ? "added"
                    : line.startsWith("-")
                      ? "removed"
                      : undefined
                }
              >
                {line + "\n"}
              </span>
            ))}
          </pre>
        ) : (
          <ul className="code-entries">
            {change.files?.map((file) => (
              <li key={file.path}>
                <button
                  type="button"
                  onClick={() => go({ path: file.path, line: 1 })}
                >
                  {file.path}{" "}
                  <small>
                    {file.change} · +{file.added ?? "?"} −{file.removed ?? "?"}
                  </small>
                </button>
              </li>
            ))}
          </ul>
        ))
      ) : read.kind === "directory" ? (
        <ul className="code-entries">
          {read.entries?.map((entry) => (
            <li key={entry.name}>
              {entry.kind === "directory" || entry.kind === "file" ? (
                <button
                  type="button"
                  onClick={() =>
                    go({
                      path: [at.path, entry.name].filter(Boolean).join("/"),
                      line: 1,
                    })
                  }
                >
                  {entry.name}
                  {entry.kind === "directory" && "/"}
                </button>
              ) : (
                <span>
                  {entry.name} <small>{entry.kind}, not followed</small>
                </span>
              )}
            </li>
          ))}
        </ul>
      ) : (
        <>
          <div className="code-pages">
            <span>
              Lines {read.start}–{read.end} of {read.total_lines}
              {read.truncated && "+ (too large to read whole)"}
            </span>
            <button
              type="button"
              className="link-button"
              disabled={read.start <= 1}
              onClick={() => go({ line: Math.max(1, read.start - LINES) })}
            >
              Earlier
            </button>
            <button
              type="button"
              className="link-button"
              disabled={!read.next_start}
              onClick={() => go({ line: read.next_start ?? 1 })}
            >
              Later
            </button>
          </div>
          <ol className="code-text" start={read.start} tabIndex={0}>
            {(read.end >= read.start ? read.text.split("\n") : []).map(
              (line, index) => (
                <li
                  key={index}
                  id={`L${read.start + index}`}
                  value={read.start + index}
                  aria-current={
                    at.line > 1 && read.start + index === at.line
                      ? "true"
                      : undefined
                  }
                >
                  <code>{line || " "}</code>
                </li>
              ),
            )}
          </ol>
        </>
      )}
    </section>
  );
}

export function CampaignCode({ campaignId }: { campaignId: string }) {
  const [at, setAt] = useState<Place>(place);
  const [under, setUnder] = useState("");
  const [pinning, setPinning] = useState(false);
  const [query, setQuery] = useState("");
  const [rule, setRule] = useState("");
  const [paths, setPaths] = useState("");
  const [regex, setRegex] = useState(false);
  const [ignoreCase, setIgnoreCase] = useState(false);
  const [found, setFound] = useState<SearchAnswer | null>(null);
  const [searching, setSearching] = useState(false);
  const [message, setMessage] = useState("");
  const [read, setRead] = useState<ReadAnswer | null>(null);
  const [readError, setReadError] = useState("");
  const {
    value: map,
    error,
    refresh,
    mutate,
  } = useWorkspaceData<CodeMap>(
    `${API}/${campaignId}/sources${under ? `?under=${encodeURIComponent(under)}` : ""}`,
  );
  const { value: page, refresh: refreshHypotheses } =
    useWorkspaceData<HypothesisPage>(
      `${API}/${campaignId}/hypotheses?limit=200`,
    );
  const [selected, select] = useSelectedHypothesis(campaignId);
  const source =
    map?.sources.find((item) => item.name === at.source) ?? map?.sources[0];
  const known = page?.hypotheses.some((item) => item.id === selected);
  const where = useMemo(
    () => ({ ...at, source: source?.name ?? "" }),
    [at, source?.name],
  );
  useEffect(() => {
    const onPop = () => setAt(place());
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);
  function go(next: Partial<Place>) {
    const to = { ...where, ...next };
    const params = new URLSearchParams();
    if (to.source) params.set("source", to.source);
    if (to.path) params.set("path", to.path);
    if (to.line > 1) params.set("line", String(to.line));
    if (to.ref) params.set("ref", to.ref);
    navigate(`/console/research/campaigns/${campaignId}/code?${params}`);
  }
  function ask<T>(op: string, body: object): Promise<T> {
    return postJson<T>(`${API}/${campaignId}/code/${op}`, {
      source: where.source,
      ...(known ? { hypothesis_id: selected } : {}),
      ...body,
    });
  }
  // Some lines before the one asked for, so that it can be understood.
  const start = Math.max(1, where.line - 20);
  useEffect(() => {
    if (!where.source) return;
    let stale = false;
    setReadError("");
    ask<ReadAnswer>("read", {
      path: where.path,
      start,
      lines: LINES,
      ...(where.ref ? { ref: where.ref } : {}),
    })
      .then((answer) => {
        if (stale) return;
        setRead(answer);
        if (answer.kind === "file") refresh();
      })
      .catch((reason) => {
        if (stale) return;
        setRead(null);
        setReadError(reasonText(reason));
      });
    return () => {
      stale = true;
    };
    // Not on `selected`: choosing another hypothesis must not read the file again.
  }, [where, start]);
  async function search(offset = 0) {
    setSearching(true);
    setMessage("");
    try {
      const scope = paths.split(/[\s,]+/).filter(Boolean);
      const answer = await ask<SearchAnswer>("search", {
        ...(rule ? { rule } : { query, regex, ignore_case: ignoreCase }),
        ...(scope.length ? { paths: scope } : {}),
        offset,
      });
      setFound(
        offset && found
          ? { ...answer, matches: [...found.matches, ...answer.matches] }
          : answer,
      );
    } catch (reason) {
      setMessage(reasonText(reason));
    } finally {
      setSearching(false);
    }
  }
  return (
    <>
      <PageHead
        overline="WORKSPACE / RESEARCH / CAMPAIGN"
        title="Code"
        subtitle={
          source
            ? `${source.name} at ${short(source.commit)}: ${source.opened} of ${source.files} files opened`
            : "The target's source, pinned for you and your agents."
        }
        action={
          <span className="page-actions">
            {!!map?.sources.length && (
              <button
                type="button"
                className="button button-outline"
                aria-expanded={pinning}
                onClick={() => setPinning(!pinning)}
              >
                {pinning ? "Close" : "Pin a source"}
              </button>
            )}
            <a
              className="button button-outline"
              href={`/console/research/campaigns/${campaignId}`}
            >
              Campaign
            </a>
          </span>
        }
      />
      {error && !map ? (
        <ErrorState message={error} refresh={refresh} />
      ) : !map ? (
        <Loading />
      ) : (
        <>
          {(pinning || !map.sources.length) && (
            <Panel eyebrow="SOURCE" title="Pin a source">
              <PinForm
                campaignId={campaignId}
                onPinned={(next) => {
                  mutate(next);
                  setPinning(false);
                }}
              />
            </Panel>
          )}
          {source && (
            <div className="tool-frame code-page">
              <HypothesisBar
                hypotheses={{
                  list: page?.hypotheses ?? [],
                  selected,
                  select,
                  refresh: refreshHypotheses,
                }}
              />
              <div className="tool-columns">
                <section className="tool-list" aria-label="Find">
                  <form
                    className="code-search"
                    role="search"
                    onSubmit={(event) => {
                      event.preventDefault();
                      void search();
                    }}
                  >
                    {map.sources.length > 1 && (
                      <label>
                        Source
                        <select
                          value={source.name}
                          onChange={(event) => {
                            setFound(null);
                            setUnder("");
                            go({
                              source: event.target.value,
                              path: "",
                              line: 1,
                              ref: "",
                            });
                          }}
                        >
                          {map.sources.map((item) => (
                            <option key={item.name} value={item.name}>
                              {item.name} · {short(item.commit)}
                            </option>
                          ))}
                        </select>
                      </label>
                    )}
                    {source.rules.length > 0 && (
                      <label>
                        Rule
                        <select
                          value={rule}
                          onChange={(event) => setRule(event.target.value)}
                        >
                          <option value="">Search text instead</option>
                          {source.rules.map((name) => (
                            <option key={name}>{name}</option>
                          ))}
                        </select>
                      </label>
                    )}
                    {!rule && (
                      <input
                        type="search"
                        aria-label="Search the source"
                        placeholder="Search the source…"
                        maxLength={300}
                        value={query}
                        onChange={(event) => setQuery(event.target.value)}
                      />
                    )}
                    <input
                      aria-label="Only in these paths"
                      placeholder="Only in: src/main, *.java"
                      value={paths}
                      onChange={(event) => setPaths(event.target.value)}
                    />
                    <div className="code-search-options">
                      {!rule && (
                        <>
                          <label>
                            <input
                              type="checkbox"
                              checked={regex}
                              onChange={(event) =>
                                setRegex(event.target.checked)
                              }
                            />
                            Expression
                          </label>
                          <label>
                            <input
                              type="checkbox"
                              checked={ignoreCase}
                              onChange={(event) =>
                                setIgnoreCase(event.target.checked)
                              }
                            />
                            Any case
                          </label>
                        </>
                      )}
                      <button
                        className="button button-gold"
                        disabled={searching || (!rule && !query.trim())}
                      >
                        {searching ? "Searching…" : "Search"}
                      </button>
                    </div>
                  </form>
                  {message && (
                    <p className="form-error" role="alert">
                      {message}
                    </p>
                  )}
                  {found ? (
                    <>
                      <div className="code-found" role="status">
                        <span>
                          {found.total_complete ? "" : "More than "}
                          {found.total} {found.total === 1 ? "line" : "lines"}
                          {" for "}
                          <code>{found.query}</code>
                        </span>
                        <button
                          type="button"
                          className="link-button"
                          onClick={() => setFound(null)}
                        >
                          Show areas
                        </button>
                      </div>
                      {found.note && (
                        <p className="tool-empty">{found.note}.</p>
                      )}
                      <ul className="tool-log code-matches">
                        {found.matches.map((match) => (
                          <li key={`${match.path}:${match.line}`}>
                            <button
                              type="button"
                              aria-current={
                                match.path === at.path && match.line === at.line
                                  ? "true"
                                  : undefined
                              }
                              onClick={() =>
                                go({
                                  path: match.path,
                                  line: match.line,
                                  ref: "",
                                })
                              }
                            >
                              <small>
                                {match.path}:{match.line}
                                {match.status && ` · ${match.status}`}
                              </small>
                              <code>{match.text}</code>
                            </button>
                          </li>
                        ))}
                      </ul>
                      {found.next_offset && (
                        <div className="http-pagination">
                          <button
                            type="button"
                            disabled={searching}
                            onClick={() => search(found.next_offset ?? 0)}
                          >
                            More lines
                          </button>
                        </div>
                      )}
                    </>
                  ) : (
                    <>
                      <div className="code-found">
                        <span>
                          {under ? <code>{under}</code> : "Areas"} · files
                          opened
                        </span>
                        {under && (
                          <button
                            type="button"
                            className="link-button"
                            onClick={() => setUnder("")}
                          >
                            Whole source
                          </button>
                        )}
                      </div>
                      {source.problem ? (
                        <p className="form-error">{source.problem}</p>
                      ) : (
                        <Areas
                          source={source}
                          under={under}
                          onOpen={(area) => {
                            const path = area.replace(/\/$/, "");
                            setUnder(path);
                            go({ path, line: 1, ref: "" });
                          }}
                        />
                      )}
                      <p className="tool-empty code-note">{map.note}</p>
                    </>
                  )}
                </section>
                {readError ? (
                  <section className="tool-work tool-pane">
                    <p className="form-error" role="alert">
                      {readError}
                    </p>
                    <button
                      type="button"
                      className="link-button"
                      onClick={() => go({ path: "", line: 1, ref: "" })}
                    >
                      Go to the top directory
                    </button>
                  </section>
                ) : read ? (
                  <Reader at={where} read={read} ask={ask} go={go} />
                ) : (
                  <Loading />
                )}
              </div>
            </div>
          )}
          {!source && !pinning && !map.sources.length && (
            <Empty
              title="No source is pinned"
              detail="Pin a commit of a checkout to search and read it here, and to let agents do the same."
            />
          )}
        </>
      )}
    </>
  );
}
