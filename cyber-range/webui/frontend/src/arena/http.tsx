// RE-11: the HTTP tool, on the frame every tool shares (RE-10).
import { useEffect, useRef, useState } from "react";
import type React from "react";
import { getJson, postJson } from "../api";
import { useBoard } from "../shared/board";
import type { ArenaData, HttpTransaction, ResearchStep } from "../types";
import { Empty, ErrorState, Loading, useWorkspaceData } from "../ui";
import { AccountList, SaveAccount, useAccounts } from "./http-accounts";
import type { Accounts } from "./http-accounts";
import { HttpComparisonWorkbench } from "./http-comparison";
import { HttpDetail } from "./http-detail";
import "./http-panes.css";
import { MapTargetNotice, useMapTarget } from "./target";
import {
  FilterRow,
  filterQuery,
  HypothesisBar,
  NO_FILTERS,
  OperationActions,
  OperationLog,
  PAGE,
  RouteList,
  useHypotheses,
} from "./tool-frame";
import type { Filters } from "./tool-frame";

type Pane = "request" | "compare" | "detail";
const PANES: { id: Pane; label: string }[] = [
  { id: "detail", label: "Detail" },
  { id: "request", label: "Send" },
  { id: "compare", label: "Compare" },
];
const METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"];
/** "" keeps whoever the original was sent as. */
const KEEP = "";
const NOBODY = "-";
/** The most requests the server puts in one HAR file. */
const HAR_LIMIT = 500;

type Draft = {
  node: string;
  method: string;
  path: string;
  params: string;
  headers: string;
  body: string;
  account: string;
  control: string;
  original: HttpTransaction | null;
};
type Sent = {
  transaction_digest: string;
  status: number;
  account: string | null;
};
const sender = (step: ResearchStep) => step.account || step.actor;

const param = (name: string) =>
  new URLSearchParams(window.location.search).get(name) || "";
function setParams(values: Record<string, string>) {
  const url = new URL(window.location.href);
  for (const [key, value] of Object.entries(values))
    if (value) url.searchParams.set(key, value);
    else url.searchParams.delete(key);
  history.replaceState(history.state, "", url);
}

export function HttpWorkbench({ arena }: { arena: ArenaData }) {
  const id = encodeURIComponent(arena.id);
  const targets = arena.nodes.filter((node) => node.web_capable);
  const editable = arena.state === "active";
  const { board } = useBoard();
  const agents =
    board?.arenas
      .find((item) => item.id === arena.id)
      ?.agents.map((item) => item.name) ?? [];
  const hypotheses = useHypotheses(arena.id);
  const accounts = useAccounts(arena.id);
  const mapTarget = useMapTarget(targets.map((target) => target.name));

  const [now, setNow] = useState(() => Date.now());
  const [filters, setFiltersState] = useState<Filters>(NO_FILTERS);
  const [since, setSince] = useState(() => Date.now());
  const [byRoute, setByRoute] = useState(false);
  const [offset, setOffset] = useState(0);
  const setFilters = (next: Filters) => {
    setFiltersState(next);
    setSince(Date.now());
    setOffset(0);
  };
  const query = filterQuery(filters, since);
  const log = useWorkspaceData<{ total: number; transactions: ResearchStep[] }>(
    `/api/arenas/${id}/http/transactions?${query}&limit=${PAGE}&offset=${offset}`,
  );
  // The newest page follows the arena; older pages stay still while being read.
  const refreshLog = useRef(log.refresh);
  refreshLog.current = log.refresh;
  useEffect(() => {
    if (offset || !editable) return;
    const timer = window.setInterval(() => {
      setNow(Date.now());
      if (!document.hidden) refreshLog.current();
    }, 4000);
    return () => window.clearInterval(timer);
  }, [offset, editable]);

  const [step, setStep] = useState<ResearchStep | null>(null);
  const [detail, setDetail] = useState<HttpTransaction | null>(null);
  const [detailError, setDetailError] = useState("");
  const [comparing, setComparing] = useState<ResearchStep | null>(null);
  const [pair, setPairState] = useState({
    left: param("a"),
    right: param("b"),
  });
  const [names, setNames] = useState({ left: "", right: "" });
  const setPair = (
    next: { left: string; right: string },
    who = { left: "", right: "" },
  ) => {
    setPairState(next);
    setNames(who);
    setParams({ a: next.left, b: next.right });
  };
  const [draft, setDraft] = useState<Draft>(() => blank());
  const [notice, setNotice] = useState("");
  const [pane, setPaneState] = useState<Pane>(() => {
    const asked = param("pane");
    return PANES.some((item) => item.id === asked)
      ? (asked as Pane)
      : param("digest") || !editable || !targets.length
        ? "detail"
        : "request";
  });
  const setPane = (next: Pane) => {
    setPaneState(next);
    setParams({ pane: next });
  };

  // The control that switched panes is hidden with its pane, so focus moves along.
  const focusOn = (id: string) =>
    window.setTimeout(() => document.getElementById(id)?.focus(), 0);

  function blank(): Draft {
    return {
      node: mapTarget.accepted || targets[0]?.name || "",
      method: "GET",
      path: "/",
      params: "",
      headers: "",
      body: "",
      account: KEEP,
      control: KEEP,
      original: null,
    };
  }

  // Only the newest choice may fill the pane, however slowly an older one answers.
  const wanted = useRef(0);
  async function open(next: ResearchStep, show = true) {
    const mine = ++wanted.current;
    setStep(next);
    setDetail(null);
    setDetailError("");
    if (show) setPane("detail");
    if (!next.digest) return;
    setParams({ digest: next.digest });
    try {
      const data = await getJson<HttpTransaction>(
        `/api/console/arenas/${id}/http/transactions/${encodeURIComponent(next.digest)}/preview`,
      );
      if (mine === wanted.current) setDetail({ ...data, digest: next.digest });
    } catch (reason) {
      if (mine === wanted.current)
        setDetailError(
          reason instanceof Error ? reason.message : "Request unavailable",
        );
    }
  }
  async function openDigest(digest: string, show = true) {
    try {
      const page = await getJson<{ transactions: ResearchStep[] }>(
        `/api/arenas/${id}/http/transactions?digest=${encodeURIComponent(digest)}&limit=1`,
      );
      if (page.transactions[0]) await open(page.transactions[0], show);
      else setDetailError("This arena has no request with that digest.");
    } catch (reason) {
      setDetailError(
        reason instanceof Error ? reason.message : "Request unavailable",
      );
    }
  }
  useEffect(() => {
    let last = param("digest");
    if (last) void openDigest(last, !param("pane"));
    // Search, palette and back/forward reach this tab without remounting it.
    const onNavigate = () => {
      const asked = param("pane");
      if (PANES.some((item) => item.id === asked)) setPaneState(asked as Pane);
      const digest = param("digest");
      if (digest && digest !== last) {
        last = digest;
        void openDigest(digest, !asked);
      }
    };
    window.addEventListener("popstate", onNavigate);
    return () => window.removeEventListener("popstate", onNavigate);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id]);

  function takeOver() {
    if (!detail || !step) return;
    const { request } = detail;
    setDraft({
      node: request.node || targets[0]?.name || "",
      method: request.method || "GET",
      path: request.path || "/",
      params: new URLSearchParams(request.params || {}).toString(),
      headers: Object.entries(request.headers || {})
        .map(([key, value]) => `${key}: ${value}`)
        .join("\n"),
      body: request.body || "",
      account: KEEP,
      control: KEEP,
      original: detail,
    });
    // Continue the agent's line of work unless another one was chosen.
    if (!hypotheses.selected && step.hypothesis_id)
      hypotheses.select(step.hypothesis_id);
    setNotice("");
    setPane("request");
    focusOn("http-path");
  }
  function compare() {
    if (!step?.digest) return;
    if (!comparing) setComparing(step);
    else {
      setComparing(null);
      if (comparing.id === step.id) return;
      setPair(
        { left: comparing.digest!, right: step.digest },
        { left: sender(comparing), right: sender(step) },
      );
      setPane("compare");
      focusOn("http-tab-compare");
    }
  }
  async function sent(first: Sent, control: Sent | null) {
    setOffset(0);
    log.refresh();
    hypotheses.refresh();
    await openDigest(first.transaction_digest, !control);
    focusOn(control ? "http-tab-compare" : "http-tab-detail");
    if (control) {
      setPair(
        {
          left: first.transaction_digest,
          right: control.transaction_digest,
        },
        {
          left: first.account || "the original sender",
          right: control.account || "",
        },
      );
      setPane("compare");
    }
  }
  function changed(next: ResearchStep) {
    setStep(next);
    log.refresh();
  }

  const page = log.value;
  return (
    <div className="tool-frame">
      <HypothesisBar hypotheses={hypotheses} />
      <div className="tool-columns">
        <section className="tool-list" aria-label="HTTP requests">
          <div className="tool-list-head">
            <h2>Requests</h2>
            <div className="segmented" role="group" aria-label="Show">
              <button
                type="button"
                aria-pressed={!byRoute}
                onClick={() => setByRoute(false)}
              >
                One by one
              </button>
              <button
                type="button"
                aria-pressed={byRoute}
                onClick={() => setByRoute(true)}
              >
                By route
              </button>
            </div>
          </div>
          <FilterRow
            filters={filters}
            onChange={setFilters}
            hypotheses={hypotheses}
            agents={agents}
          />
          {!!page?.total && (
            <p className="tool-export">
              <a href={`/api/console/arenas/${id}/http/har?${query}`} download>
                Download as HAR
              </a>
              <span>
                {page.total > HAR_LIMIT
                  ? `newest ${HAR_LIMIT} matches, credentials withheld`
                  : "credentials withheld"}
              </span>
            </p>
          )}
          {byRoute ? (
            <RouteList
              path={`/api/console/arenas/${id}/http/routes?${query}`}
              now={now}
              onOpen={(route) => {
                setFilters({ ...filters, route });
                setByRoute(false);
              }}
            />
          ) : log.error && !page ? (
            <ErrorState message={log.error} refresh={log.refresh} />
          ) : !page ? (
            <Loading />
          ) : page.transactions.length ? (
            <>
              <OperationLog
                steps={page.transactions}
                selected={step?.id ?? null}
                marked={comparing?.id ?? null}
                now={now}
                onOpen={(next) => void open(next)}
              />
              <div className="http-pagination">
                <button
                  type="button"
                  disabled={offset === 0}
                  onClick={() => setOffset(Math.max(0, offset - PAGE))}
                >
                  ← Newer
                </button>
                <span>
                  {offset + 1}–{offset + page.transactions.length} of{" "}
                  {page.total.toLocaleString("en")}
                </span>
                <button
                  type="button"
                  disabled={offset + page.transactions.length >= page.total}
                  onClick={() => setOffset(offset + PAGE)}
                >
                  Older →
                </button>
              </div>
            </>
          ) : (
            <p className="tool-empty">
              {Object.values(filters).some(Boolean)
                ? "No request matches these filters."
                : "Nothing sent yet. Requests by you and by agents appear here."}
            </p>
          )}
        </section>
        <section className="tool-work" aria-label="Selected request">
          <div className="http-pane-tabs" role="tablist" aria-label="Panes">
            {PANES.map((item) => (
              <button
                key={item.id}
                type="button"
                role="tab"
                id={`http-tab-${item.id}`}
                aria-selected={pane === item.id}
                aria-controls={`http-pane-${item.id}`}
                className={pane === item.id ? "active" : ""}
                onClick={() => setPane(item.id)}
              >
                {item.label}
              </button>
            ))}
          </div>
          <div
            role="tabpanel"
            id="http-pane-detail"
            aria-labelledby="http-tab-detail"
            hidden={pane !== "detail"}
            className="tool-pane"
          >
            {detailError && (
              <p className="form-error" role="alert">
                {detailError}
              </p>
            )}
            {step ? (
              <>
                <OperationActions
                  arenaId={arena.id}
                  step={step}
                  hypotheses={hypotheses}
                  comparing={comparing}
                  onCompare={compare}
                  onChanged={changed}
                >
                  {editable && targets.length > 0 && detail && (
                    <button
                      type="button"
                      className="button button-gold"
                      onClick={takeOver}
                    >
                      Edit and send
                    </button>
                  )}
                </OperationActions>
                {detail ? (
                  <>
                    <HttpDetail
                      key={step.id}
                      arenaId={arena.id}
                      step={step}
                      detail={detail}
                    />
                    <div className="tool-foot">
                      {editable && (
                        <SaveAccount
                          key={detail.digest}
                          accounts={accounts}
                          digest={detail.digest}
                        />
                      )}
                      {detail.replay_of && (
                        <button
                          type="button"
                          className="link-button"
                          onClick={() => {
                            setPair({
                              left: detail.replay_of!,
                              right: detail.digest,
                            });
                            setPane("compare");
                          }}
                        >
                          Compare with the original
                        </button>
                      )}
                    </div>
                  </>
                ) : step.digest ? (
                  !detailError && <Loading />
                ) : (
                  <Empty
                    title={`${step.method} ${step.target}`}
                    detail="The target gave no answer, so nothing was stored. The attempt still counts as a step."
                  />
                )}
              </>
            ) : (
              !detailError && (
                <Empty
                  title="Choose a request"
                  detail="Open any request in the list to read it, repeat it with changes, link it or send it to an agent."
                />
              )
            )}
          </div>
          <div
            role="tabpanel"
            id="http-pane-request"
            aria-labelledby="http-tab-request"
            hidden={pane !== "request"}
            className="tool-pane"
          >
            {!editable ? (
              <Empty
                title="This arena is closed"
                detail="Its requests stay readable. Sending needs an active arena."
              />
            ) : !targets.length ? (
              <Empty
                title="No web target"
                detail="No node of this arena declares a web service."
              />
            ) : (
              <>
                <MapTargetNotice
                  requested={mapTarget.requested}
                  accepted={mapTarget.accepted}
                  tool="HTTP"
                />
                <SendForm
                  arenaId={id}
                  draft={draft}
                  setDraft={setDraft}
                  onReset={() => setDraft(blank())}
                  targets={targets.map((target) => target.name)}
                  accounts={accounts}
                  hypothesis={hypotheses.selected}
                  closed={
                    hypotheses.list.find(
                      (item) => item.id === hypotheses.selected,
                    )?.status === "tested"
                  }
                  notice={notice}
                  setNotice={setNotice}
                  onSent={sent}
                />
                <AccountList accounts={accounts} />
              </>
            )}
          </div>
          <div
            role="tabpanel"
            id="http-pane-compare"
            aria-labelledby="http-tab-compare"
            hidden={pane !== "compare"}
            className="tool-pane"
          >
            <HttpComparisonWorkbench
              arenaId={arena.id}
              pair={pair}
              names={names}
              onSelect={setPair}
            />
          </div>
        </section>
      </div>
    </div>
  );
}

function SendForm({
  arenaId,
  draft,
  setDraft,
  onReset,
  targets,
  accounts,
  hypothesis,
  closed,
  notice,
  setNotice,
  onSent,
}: {
  arenaId: string;
  draft: Draft;
  setDraft: (next: Draft) => void;
  onReset: () => void;
  targets: string[];
  accounts: Accounts;
  hypothesis: string;
  closed: boolean;
  notice: string;
  setNotice: (text: string) => void;
  onSent: (first: Sent, control: Sent | null) => Promise<void>;
}) {
  const [pending, setPending] = useState(false);
  const { original } = draft;
  const carried = original?.request.withheld_headers ?? [];
  const set =
    (key: keyof Draft) =>
    (
      event: React.ChangeEvent<
        HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement
      >,
    ) =>
      setDraft({ ...draft, [key]: event.target.value });

  async function send(event: React.FormEvent) {
    event.preventDefault();
    if (pending) return;
    if (!/^\/(?!\/)[^?#]*$/.test(draft.path)) {
      setNotice(
        "Start the path with one / and put query values in their own field.",
      );
      return;
    }
    const headers: Record<string, string> = {};
    for (const line of draft.headers.split("\n")) {
      if (!line.trim()) continue;
      const at = line.indexOf(":");
      if (at < 1) {
        setNotice(`This header has no colon: ${line}`);
        return;
      }
      headers[line.slice(0, at).trim()] = line.slice(at + 1).trim();
    }
    const url = original
      ? `/api/arenas/${arenaId}/http/transactions/${encodeURIComponent(original.digest)}/replay`
      : `/api/arenas/${arenaId}/http/request`;
    const as = (account: string) =>
      account === NOBODY
        ? { without_account: true }
        : account === KEEP
          ? {}
          : { account };
    const request = {
      node: draft.node,
      method: draft.method,
      path: draft.path,
      params: Object.fromEntries(new URLSearchParams(draft.params)),
      headers,
      body: original ? draft.body : draft.body || null,
      hypothesis_id: hypothesis || null,
      ...(original ? { replace_params: true } : {}),
    };
    setPending(true);
    setNotice("");
    try {
      const first = await postJson<Sent>(url, {
        ...request,
        ...as(draft.account),
      });
      let control: Sent | null = null;
      if (draft.control !== KEEP)
        try {
          control = await postJson<Sent>(url, {
            ...request,
            ...as(draft.control),
          });
        } catch (reason) {
          setNotice(
            `The action was sent, the control was not: ${reason instanceof Error ? reason.message : "failed"}`,
          );
        }
      await onSent(first, control);
    } catch (reason) {
      setNotice(reason instanceof Error ? reason.message : "Not sent");
    } finally {
      setPending(false);
    }
  }

  const people = accounts.list.map((account) => (
    <option key={account.name}>{account.name}</option>
  ));
  return (
    <form className="http-form" onSubmit={(event) => void send(event)}>
      {original && (
        <p className="http-replay-note">
          <span>
            From{" "}
            <b>
              {original.request.method} {original.request.path}
            </b>
            . The original stays as it was.
          </span>
          <button type="button" className="link-button" onClick={onReset}>
            Start empty
          </button>
        </p>
      )}
      <div className="http-request-line">
        <label>
          Method
          <select value={draft.method} onChange={set("method")}>
            {(METHODS.includes(draft.method)
              ? METHODS
              : [draft.method, ...METHODS]
            ).map((item) => (
              <option key={item}>{item}</option>
            ))}
          </select>
        </label>
        <label>
          Path
          <input
            id="http-path"
            value={draft.path}
            onChange={set("path")}
            required
            maxLength={2048}
            spellCheck={false}
          />
        </label>
        <label>
          Target
          <select value={draft.node} onChange={set("node")}>
            {targets.map((name) => (
              <option key={name}>{name}</option>
            ))}
          </select>
        </label>
      </div>
      <label>
        Query
        <input
          value={draft.params}
          onChange={set("params")}
          spellCheck={false}
          placeholder="key=value&amp;page=2"
        />
      </label>
      <label>
        Headers
        <textarea
          value={draft.headers}
          onChange={set("headers")}
          rows={2}
          spellCheck={false}
          placeholder="Name: value, one per line"
        />
      </label>
      <label>
        Body
        <textarea
          value={draft.body}
          onChange={set("body")}
          rows={5}
          spellCheck={false}
        />
      </label>
      <div className="http-identities">
        <label>
          Send as
          <select value={draft.account} onChange={set("account")}>
            <option value={KEEP}>
              {carried.length ? "The original sender" : "As written above"}
            </option>
            <option value={NOBODY}>No account</option>
            {people}
          </select>
        </label>
        <label>
          Control: also send as
          <select value={draft.control} onChange={set("control")}>
            <option value={KEEP}>No control</option>
            <option value={NOBODY}>No account</option>
            {people}
          </select>
        </label>
      </div>
      {draft.account === KEEP && carried.length > 0 && (
        <p className="tool-empty">
          Sent again from the server, values not shown: {carried.join(", ")}.
        </p>
      )}
      {notice && (
        <p className="form-error" role="alert">
          {notice}
        </p>
      )}
      <div className="http-form-actions">
        <span>
          {closed
            ? `${hypothesis} is closed. Choose an open hypothesis or none.`
            : hypothesis
              ? `Linked to ${hypothesis}.`
              : "Not linked to a hypothesis."}
        </span>
        <button className="button button-gold" disabled={pending}>
          {pending
            ? "Sending…"
            : draft.control === KEEP
              ? "Send"
              : "Send both and compare"}
        </button>
      </div>
    </form>
  );
}
