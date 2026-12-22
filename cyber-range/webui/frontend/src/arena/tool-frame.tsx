// RE-10: the frame every arena tool shares. A log of each operation by human and
// agent, the hypothesis being worked on, and the same four actions on any row.
import { useEffect, useRef, useState } from "react";
import type React from "react";
import { postJson } from "../api";
import { ago } from "../shared/board";
import { openDirection } from "../shared/direction";
import { useSelectedHypothesis } from "../shared/selection";
import type { HypothesisPage, HypothesisView, ResearchStep } from "../types";
import { ErrorState, Loading, useWorkspaceData } from "../ui";
import "./tool-frame.css";

export const PAGE = 50;

/** The hypothesis the operator works on: shared by every tool of the campaign. */
export function useHypotheses(arenaId: string) {
  const { value, refresh } = useWorkspaceData<
    HypothesisPage & { campaign_id: string | null }
  >(`/api/console/arenas/${encodeURIComponent(arenaId)}/hypotheses`);
  // The arena's own key until its campaign is known, then the campaign's.
  const scope = value?.campaign_id || arenaId;
  const [selected, select] = useSelectedHypothesis(scope);
  return { list: value?.hypotheses ?? [], selected, select, refresh };
}
export type Hypotheses = ReturnType<typeof useHypotheses>;

const claim = (item: HypothesisView) => String(item.contract.invariant || "");

export function HypothesisBar({ hypotheses }: { hypotheses: Hypotheses }) {
  const { list, selected, select } = hypotheses;
  const item = list.find((entry) => entry.id === selected);
  const open = list.filter((entry) => entry.status === "open");
  const closed = list.filter((entry) => entry.status !== "open");
  return (
    <div className="tool-hypothesis">
      <label>
        Working on
        <select
          value={selected}
          onChange={(event) => select(event.target.value)}
        >
          <option value="">No hypothesis</option>
          {selected && !item && <option>{selected}</option>}
          {open.length > 0 && (
            <optgroup label="Open">
              {open.map((entry) => (
                <option key={entry.id}>{entry.id}</option>
              ))}
            </optgroup>
          )}
          {closed.length > 0 && (
            <optgroup label="Closed">
              {closed.map((entry) => (
                <option key={entry.id}>{entry.id}</option>
              ))}
            </optgroup>
          )}
        </select>
      </label>
      <p title={item ? claim(item) : undefined}>
        {item
          ? claim(item) || "This hypothesis states no invariant."
          : list.length
            ? "Choose a hypothesis: what you run is linked to it."
            : "No hypothesis is registered yet."}
      </p>
      {item && (
        <span>
          {item.status === "open"
            ? `${item.probes_left} of ${item.probe_budget} probes left`
            : item.outcome}
        </span>
      )}
    </div>
  );
}

export type Filters = {
  who: string;
  hypothesis: string;
  target: string;
  result: string;
  time: string;
  route: string;
};
export const NO_FILTERS: Filters = {
  who: "",
  hypothesis: "",
  target: "",
  result: "",
  time: "",
  route: "",
};

/** The filters as the ledger's query parameters. */
export function filterQuery(filters: Filters, from: number) {
  const query = new URLSearchParams();
  if (filters.who === "agent" || filters.who === "human")
    query.set("actor_kind", filters.who);
  else if (filters.who) query.set("actor", filters.who.slice(2));
  if (filters.hypothesis === "none") query.set("unlinked", "true");
  else if (filters.hypothesis)
    query.set("hypothesis_id", filters.hypothesis.slice(2));
  if (filters.target.trim()) query.set("target", filters.target.trim());
  if (filters.route) query.set("route", filters.route);
  if (filters.result === "failed") query.set("result", "failed");
  else if (filters.result) query.set("status", filters.result);
  if (filters.time)
    query.set(
      "since",
      new Date(from - Number(filters.time) * 60_000).toISOString(),
    );
  return query;
}

export function FilterRow({
  filters,
  onChange,
  hypotheses,
  agents,
}: {
  filters: Filters;
  onChange: (next: Filters) => void;
  hypotheses: Hypotheses;
  agents: string[];
}) {
  const [target, setTarget] = useState(filters.target);
  useEffect(() => setTarget(filters.target), [filters.target]);
  const latest = useRef({ filters, onChange });
  latest.current = { filters, onChange };
  useEffect(() => {
    const timer = window.setTimeout(() => {
      const { filters: now, onChange: change } = latest.current;
      if (target !== now.target) change({ ...now, target });
    }, 250);
    return () => window.clearTimeout(timer);
  }, [target]);
  const set =
    (key: keyof Filters) => (event: React.ChangeEvent<HTMLSelectElement>) =>
      onChange({ ...filters, [key]: event.target.value });
  const active = Object.values(filters).some(Boolean);
  return (
    <div className="tool-filters" role="search" aria-label="Filter operations">
      <input
        type="search"
        aria-label="Target contains"
        placeholder="Path contains…"
        value={target}
        onChange={(event) => setTarget(event.target.value)}
      />
      <select aria-label="Actor" value={filters.who} onChange={set("who")}>
        <option value="">Everyone</option>
        <option value="agent">Agents</option>
        <option value="human">Humans</option>
        {agents.map((name) => (
          <option key={name} value={`n:${name}`}>
            {name}
          </option>
        ))}
      </select>
      <select
        aria-label="Hypothesis"
        value={filters.hypothesis}
        onChange={set("hypothesis")}
      >
        <option value="">Any hypothesis</option>
        <option value="none">Not linked</option>
        {hypotheses.list.map((item) => (
          <option key={item.id} value={`h:${item.id}`}>
            {item.id}
          </option>
        ))}
      </select>
      <select
        aria-label="Result"
        value={filters.result}
        onChange={set("result")}
      >
        <option value="">Any result</option>
        <option value="2xx">2xx</option>
        <option value="3xx">3xx</option>
        <option value="4xx">4xx</option>
        <option value="5xx">5xx</option>
        <option value="failed">No answer</option>
      </select>
      <select aria-label="Time" value={filters.time} onChange={set("time")}>
        <option value="">Any time</option>
        <option value="15">Last 15 min</option>
        <option value="60">Last hour</option>
        <option value="1440">Last day</option>
      </select>
      {filters.route && (
        <button
          type="button"
          className="tool-chip"
          onClick={() => onChange({ ...filters, route: "" })}
          aria-label={`Remove route filter ${filters.route}`}
        >
          {filters.route} ×
        </button>
      )}
      {active && (
        <button
          type="button"
          className="link-button"
          onClick={() => onChange(NO_FILTERS)}
        >
          Clear
        </button>
      )}
    </div>
  );
}

export function StatusChip({ step }: { step: ResearchStep }) {
  const text = step.status ?? (step.result === "failed" ? "none" : "…");
  const tone =
    step.status == null
      ? "bad"
      : step.status < 300
        ? "ok"
        : step.status < 400
          ? "info"
          : step.status < 500
            ? "warn"
            : "bad";
  return <span className={`tool-status ${tone}`}>{text}</span>;
}

/** The log. Up and Down move, Enter opens, so it works without a mouse. */
export function OperationLog({
  steps,
  selected,
  marked,
  onOpen,
  now,
}: {
  steps: ResearchStep[];
  selected: number | null;
  /** The first half of a comparison, waiting for the second. */
  marked: number | null;
  onOpen: (step: ResearchStep) => void;
  now: number;
}) {
  const list = useRef<HTMLUListElement>(null);
  function move(event: React.KeyboardEvent) {
    const rows = [...(list.current?.querySelectorAll("button") ?? [])];
    const at = rows.indexOf(document.activeElement as HTMLButtonElement);
    const to = {
      ArrowDown: at + 1,
      ArrowUp: at - 1,
      Home: 0,
      End: rows.length - 1,
    }[event.key];
    if (to === undefined || !rows[to]) return;
    event.preventDefault();
    rows[to].focus();
  }
  const focusable = steps.some((step) => step.id === selected)
    ? selected
    : steps[0]?.id;
  return (
    <ul className="tool-log" ref={list} onKeyDown={move}>
      {steps.map((step) => (
        <li key={step.id}>
          <button
            type="button"
            aria-current={step.id === selected || undefined}
            tabIndex={step.id === focusable ? 0 : -1}
            onClick={() => onOpen(step)}
          >
            <StatusChip step={step} />
            <span className="tool-log-what">
              <b>{step.method}</b> {step.target}
              {step.id === marked && <em> A</em>}
            </span>
            <time>{ago(step.at, now)}</time>
            <span className="tool-log-who">
              <span className={step.actor_kind}>{step.actor}</span>
              {step.account && <span>as {step.account}</span>}
              {step.replay_of && <span>repeat</span>}
              <span className={step.hypothesis_id ? "linked" : "unlinked"}>
                {step.hypothesis_id || "not linked"}
              </span>
            </span>
          </button>
        </li>
      ))}
    </ul>
  );
}

/** The four actions, the same in every tool. */
export function OperationActions({
  arenaId,
  step,
  hypotheses,
  comparing,
  onCompare,
  onChanged,
  children,
}: {
  arenaId: string;
  step: ResearchStep;
  hypotheses: Hypotheses;
  comparing: ResearchStep | null;
  onCompare: () => void;
  onChanged: (step: ResearchStep) => void;
  children?: React.ReactNode;
}) {
  const [error, setError] = useState("");
  const [pending, setPending] = useState(false);
  const { selected } = hypotheses;
  const linked = selected !== "" && step.hypothesis_id === selected;
  useEffect(() => setError(""), [step.id]);
  async function link() {
    setPending(true);
    setError("");
    try {
      onChanged(
        await postJson<ResearchStep>(
          `/api/console/arenas/${encodeURIComponent(arenaId)}/steps/${step.id}/link`,
          { hypothesis_id: selected },
        ),
      );
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Not linked");
    } finally {
      setPending(false);
    }
  }
  return (
    <div className="tool-actions">
      {children}
      <button
        type="button"
        className="button button-outline"
        disabled={!selected || linked || pending}
        title={selected ? undefined : "Choose a hypothesis above first"}
        onClick={() => void link()}
      >
        {linked
          ? `Linked to ${selected}`
          : selected
            ? `Link to ${selected}`
            : "Link to hypothesis"}
      </button>
      {step.digest && (
        <a
          className="button button-outline"
          href={`/console/arena/${encodeURIComponent(arenaId)}?tab=findings&transaction=${encodeURIComponent(step.digest)}`}
        >
          Use as evidence
        </a>
      )}
      {step.digest && (
        <button
          type="button"
          className="button button-outline"
          onClick={onCompare}
        >
          {comparing === null
            ? "Compare"
            : comparing.id === step.id
              ? "Cancel comparing"
              : `Compare with ${comparing.method} ${comparing.target}`}
        </button>
      )}
      <button
        type="button"
        className="button button-outline"
        onClick={() =>
          openDirection({
            arena: arenaId,
            step,
            hypothesis: step.hypothesis_id,
          })
        }
      >
        Send to agent
      </button>
      {error && (
        <p className="form-error" role="alert">
          {error}
        </p>
      )}
    </div>
  );
}

type RouteRow = {
  method: string | null;
  route: string | null;
  requests: number;
  last_at: string;
  hypotheses: number;
  answers: Record<"2xx" | "3xx" | "4xx" | "5xx" | "failed", number>;
};

export function RouteList({
  path,
  now,
  onOpen,
}: {
  path: string;
  now: number;
  onOpen: (route: string) => void;
}) {
  const { value, error, refresh } = useWorkspaceData<{
    total: number;
    routes: RouteRow[];
  }>(path);
  if (error && !value) return <ErrorState message={error} refresh={refresh} />;
  if (!value) return <Loading />;
  if (!value.routes.length)
    return <p className="tool-empty">No request matches these filters.</p>;
  return (
    <>
      <ul className="tool-log">
        {value.routes.map((row) => (
          <li key={`${row.method} ${row.route}`}>
            <button type="button" onClick={() => onOpen(row.route || "")}>
              <span className="tool-status">{row.requests}</span>
              <span className="tool-log-what">
                <b>{row.method}</b> {row.route}
              </span>
              <time>{ago(row.last_at, now)}</time>
              <span className="tool-log-who">
                {Object.entries(row.answers)
                  .filter(([, count]) => count)
                  .map(([name, count]) => (
                    <span key={name}>
                      {count} × {name === "failed" ? "no answer" : name}
                    </span>
                  ))}
                <span className={row.hypotheses ? "linked" : "unlinked"}>
                  {row.hypotheses
                    ? `${row.hypotheses} ${row.hypotheses === 1 ? "hypothesis" : "hypotheses"}`
                    : "not linked"}
                </span>
              </span>
            </button>
          </li>
        ))}
      </ul>
      {value.total > value.routes.length && (
        <p className="tool-empty">
          {value.routes.length} most recent of {value.total} routes. Filter to
          see others.
        </p>
      )}
    </>
  );
}
