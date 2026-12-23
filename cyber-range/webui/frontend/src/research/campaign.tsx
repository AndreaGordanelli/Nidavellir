// RE-07: the campaign workspace. It fits the screen: a fixed head, a fixed list of
// sections with counts, and below them the windows of the open section.
import { useEffect, useState } from "react";
import type React from "react";
import { ago, parse } from "../shared/board";
import { openDirection } from "../shared/direction";
import { navigate } from "../router";
import type {
  CampaignOverview,
  CampaignSummary,
  CodeMap,
  ResearchStep,
  Surface as SurfaceMap,
  WaitingItem,
} from "../types";
import {
  ErrorBoundary,
  ErrorState,
  Loading,
  formatObserved,
  useWorkspaceData,
} from "../ui";
import { arenaHref, plural } from "./campaign-arenas";
import { CAMPAIGN_API } from "./campaign-finding";
import {
  Arenas,
  Code,
  Findings,
  Hypotheses,
  Knowledge,
  findingRows,
} from "./campaign-sections";
import { Surface } from "./campaign-surface";
import { Step, clock, day } from "./campaign-text";
import {
  Facts,
  List,
  Pair,
  Part,
  Quiet,
  Tabs,
  Window,
  useAddress,
  type Address,
} from "./campaign-window";
import "./campaign.css";

const REFRESH = 15_000;
const HOUR = 3_600_000;
const SAME_KIND_SHOWN = 3;

/** When the previous visit ended. A visit ends after an hour without this page, so a
 *  reload does not empty "Since your last visit". Null on a first visit. */
function useLastVisit(campaignId: string) {
  const key = `nidavellir:campaign-visit:${campaignId}`;
  const [since] = useState<string | null>(() => {
    try {
      const old = JSON.parse(localStorage.getItem(key) ?? "null") as {
        since: string | null;
        seen: string;
      } | null;
      if (!old) return null;
      return Date.now() - Date.parse(old.seen) > HOUR ? old.seen : old.since;
    } catch {
      return null;
    }
  });
  useEffect(() => {
    const mark = () => {
      if (document.hidden) return;
      try {
        localStorage.setItem(
          key,
          JSON.stringify({ since, seen: new Date().toISOString() }),
        );
      } catch {
        // Private windows may refuse storage; the page then shows seven days.
      }
    };
    mark();
    const timer = window.setInterval(mark, 60_000);
    return () => window.clearInterval(timer);
  }, [key, since]);
  return since;
}

const WAITING: Record<
  WaitingItem["kind"],
  { verb: string; action: string; text: (item: WaitingItem) => string }
> = {
  question: {
    verb: "Answer",
    action: "Answer",
    text: (item) => item.text ?? "",
  },
  budget: {
    verb: "Decide",
    action: "Decide",
    text: (item) => `“${item.text}” has used all its probes and is still open`,
  },
  verify: { verb: "Verify", action: "Check", text: (item) => item.text ?? "" },
  disclose: {
    verb: "Report",
    action: "Open",
    text: (item) => `“${item.text}” is verified and its report is complete`,
  },
  draft: {
    verb: "Unsent",
    action: "Read",
    text: (item) =>
      `“${item.text || "Untitled report"}” was not accepted and never sent again`,
  },
  claims: {
    verb: "Review",
    action: "Review",
    text: ({ count }) =>
      `${plural(count, "thing")} the agents wrote down ${count === 1 ? "is" : "are"} unconfirmed`,
  },
  imported: {
    verb: "Review",
    action: "Review",
    text: ({ count }) =>
      `${plural(count, "imported note")} ${count === 1 ? "is" : "are"} unconfirmed`,
  },
  stale: {
    verb: "Recheck",
    action: "Show",
    text: ({ count }) =>
      `${plural(count, "entry", "entries")} ${count === 1 ? "cites" : "cite"} code that changed since`,
  },
  no_focus: {
    verb: "Direct",
    action: "Set a focus",
    text: () => "Agents have no focus: they choose for themselves",
  },
  no_source: {
    verb: "Code",
    action: "Pin a source",
    text: () => "No source is pinned: agents cannot read the code here",
  },
  no_arena: {
    verb: "Arena",
    action: "Launch an arena",
    text: () => "No arena is running, so nobody can test anything",
  },
};

function Waiting({
  items,
  address,
  picked,
  onAct,
  onAll,
}: {
  items: WaitingItem[];
  address: Address;
  picked: boolean;
  onAct: (item: WaitingItem) => void;
  /** True when another section lists them all; otherwise they unfold here. */
  onAll: (kind: WaitingItem["kind"]) => boolean;
}) {
  // Many of one kind must not push the others out of sight.
  const [whole, setWhole] = useState<string[]>([]);
  const kinds = [...new Set(items.map((item) => item.kind))];
  return (
    <Window
      id="waiting"
      address={address}
      title="Waiting for you"
      count={items.length}
      picked={picked}
      foot={items.length > 1 && <span>Most blocking first</span>}
    >
      {items.length ? (
        <ul>
          {kinds.map((kind) => {
            const same = items.filter((item) => item.kind === kind);
            const { verb, action, text } = WAITING[kind];
            const fold =
              same.length > SAME_KIND_SHOWN + 1 && !whole.includes(kind);
            return [
              ...(fold ? same.slice(0, SAME_KIND_SHOWN) : same).map((item) => {
                const first = item === items[0];
                return (
                  <li
                    key={`${kind} ${item.ref}`}
                    className={`camp-row camp-wait${first ? " first" : ""}`}
                  >
                    <b>{verb}</b>
                    <div>
                      <p title={text(item)}>{text(item)}</p>
                      {item.by && (
                        <small>
                          {item.by}, {day(item.at)}
                        </small>
                      )}
                    </div>
                    <button
                      type="button"
                      className={`camp-button${first ? " gold" : ""}`}
                      onClick={() => onAct(item)}
                    >
                      {action}
                    </button>
                  </li>
                );
              }),
              fold && (
                <li key={`more ${kind}`} className="camp-row camp-wait">
                  <b>{verb}</b>
                  <p>{same.length - SAME_KIND_SHOWN} more like these</p>
                  <button
                    type="button"
                    className="camp-button"
                    onClick={() => onAll(kind) || setWhole([...whole, kind])}
                  >
                    Show all
                  </button>
                </li>
              ),
            ];
          })}
        </ul>
      ) : (
        <Quiet title="Nothing waits for you" />
      )}
    </Window>
  );
}

const isActive = (step: ResearchStep | null, now: number) =>
  !!step && now - parse(step.at) < HOUR;

function Agents({
  working,
  now,
  address,
  picked,
}: {
  working: CampaignOverview["now"]["working"];
  now: number;
  address: Address;
  picked: boolean;
}) {
  const agents = working.flatMap((arena) =>
    arena.agents.map((agent) => ({ ...agent, arena })),
  );
  const active = agents.filter((agent) => isActive(agent.last_step, now));
  const one = working.length === 1 ? working[0] : null;
  return (
    <Window
      id="agents"
      address={address}
      title="Agents"
      count={agents.length ? `${active.length} of ${agents.length} active` : 0}
      picked={picked}
      aside={
        one ? (
          <small className="camp-cut">
            {one.name || one.arena_id}
            {one.expires_at && `, closes ${clock(one.expires_at)}`}
          </small>
        ) : (
          working.length > 1 && <small>{working.length} arenas</small>
        )
      }
    >
      {agents.length ? (
        <ul>
          {agents.map(({ arena, name, paused, last_step: step }) => (
            <li
              key={`${arena.arena_id} ${name}`}
              className="camp-row camp-agent"
            >
              <div>
                <p>
                  <b>{name}</b>{" "}
                  {step?.hypothesis_id
                    ? `on ${step.hypothesis_id}`
                    : "on no hypothesis"}
                  {!one && ` in ${arena.name || arena.arena_id}`}
                </p>
                <small>
                  {paused ? (
                    <span className="camp-warn">Paused by you</span>
                  ) : isActive(step, now) ? (
                    `Active ${ago(step?.at, now)}`
                  ) : (
                    <span className="camp-warn">
                      {step ? `Idle since ${day(step.at)}` : "No step yet"}
                    </span>
                  )}
                  {step && (
                    <>
                      : <Step step={step} />
                    </>
                  )}
                </small>
              </div>
              <a className="camp-button" href={arenaHref(arena.arena_id)}>
                Open
              </a>
            </li>
          ))}
        </ul>
      ) : working.length ? (
        <Quiet
          title="No agent is bound"
          detail="Open the arena and grant an agent access to it."
        />
      ) : (
        <Quiet
          title="No arena is running"
          detail="Launch one and bind an agent. What it learns stays in this campaign."
        />
      )}
    </Window>
  );
}

function Direction({
  items,
  address,
  picked,
}: {
  items: CampaignOverview["direction"];
  address: Address;
  picked: boolean;
}) {
  const focus = items.filter((item) => item.kind === "focus");
  const rules = items.filter((item) => item.kind === "constraint");
  const asked = items.filter((item) => item.kind === "question");
  return (
    <Window
      id="direction"
      address={address}
      title="Direction"
      picked={picked}
      foot={
        <>
          <button
            type="button"
            className="camp-button"
            onClick={() => openDirection({ kind: "focus" })}
          >
            {focus.length ? "Change focus" : "Set a focus"}
          </button>
          <button
            type="button"
            className="camp-button"
            onClick={() => openDirection({ kind: "constraint" })}
          >
            Add a constraint
          </button>
          <span className="camp-gap" />
          <button
            type="button"
            className="camp-link"
            onClick={() => openDirection({})}
          >
            All messages
          </button>
        </>
      }
    >
      <div className="camp-detail">
        {focus.length ? (
          focus.map((item) => (
            <div key={item.id}>
              <blockquote>{item.text}</blockquote>
              <small>
                Focus since {day(item.at)}
                {item.hypothesis_id && `, on ${item.hypothesis_id}`}.
                {item.state === "sent"
                  ? " No agent has received it yet."
                  : " Agents have received it."}
                {item.arena_id && " One arena only."}
              </small>
            </div>
          ))
        ) : (
          <div>
            <h3>No focus is set</h3>
            <small>Tell the agents what matters most now.</small>
          </div>
        )}
        <Part title="Standing constraints">
          {rules.length ? (
            <ul className="camp-rules">
              {rules.map((item) => (
                <li key={item.id}>
                  {item.text}
                  {item.arena_id && <small>One arena only</small>}
                </li>
              ))}
            </ul>
          ) : (
            <small>None. Agents follow the briefing of their arena.</small>
          )}
        </Part>
        {asked.length > 0 && (
          <Part title="You asked the agents">
            <ul>
              {asked.map((item) => (
                <li key={item.id}>
                  {item.text}
                  <small>{day(item.at)}, not answered yet</small>
                </li>
              ))}
            </ul>
          </Part>
        )}
      </div>
    </Window>
  );
}

const CHANGES: Record<string, [one: string, many: string]> = {
  "hypothesis supported": [
    "supported, so a likely flaw",
    "supported, so likely flaws",
  ],
  "hypothesis refuted": ["refuted", "refuted"],
  "hypothesis inconclusive": ["inconclusive", "inconclusive"],
  "hypothesis opened": ["opened, still undecided", "opened, still undecided"],
  "finding reported": ["finding reported", "findings reported"],
  "dead_end recorded": ["dead end written down", "dead ends written down"],
  "fact recorded": ["fact written down", "facts written down"],
  "decision recorded": ["decision written down", "decisions written down"],
  "note recorded": ["note written down", "notes written down"],
  "notes imported": ["import of notes", "imports of notes"],
  "source pinned": ["source pinned or moved", "sources pinned or moved"],
  "entries became stale": [
    "change to code that entries cite",
    "changes to code that entries cite",
  ],
};

type Change = CampaignOverview["changed"][number];

/** Where a change is shown in full; some, such as an import, have no single place. */
function placeOf(ref?: string): Record<string, string | null> | null {
  const [kind, key] = [ref?.split(":")[0], ref?.slice(ref.indexOf(":") + 1)];
  if (kind === "hypothesis")
    return { view: "hypotheses", show: "all", item: key ?? null };
  if (kind === "finding") return { view: "findings", item: key ?? null };
  if (kind === "knowledge")
    return { view: "knowledge", show: "all", item: ref ?? null };
  return null;
}

function Since({
  overview,
  first,
  address,
}: {
  overview: CampaignOverview;
  first: boolean;
  address: Address;
}) {
  const { query, change, go } = address;
  const counts = overview.changed_counts;
  const item = query.get("item");
  const kinds = [
    ...Object.keys(CHANGES).filter((what) => counts[what]),
    ...Object.keys(counts).filter((what) => !CHANGES[what]),
  ];
  const label = (what: string) =>
    CHANGES[what]?.[counts[what] === 1 ? 0 : 1] ?? what.replace("_", " ");
  const of = (what: string) =>
    overview.changed.filter((one) => one.what === what);
  const chosen = item && counts[item] ? of(item) : null;
  const row = (one: Change, index: number) => {
    const place = placeOf(one.ref);
    const text = one.text || one.ref || "";
    return (
      <li key={index}>
        {place ? (
          <button type="button" className="camp-link" onClick={() => go(place)}>
            {text}
          </button>
        ) : (
          text
        )}
        <small>
          {one.ref?.startsWith("hypothesis:") && `${one.ref.slice(11)}, `}
          {one.by && `${one.by}, `}
          {day(one.at)}
        </small>
      </li>
    );
  };
  return (
    <Pair
      address={address}
      list={
        <Window
          id="list"
          address={address}
          title={first ? "The last seven days" : "Since your last visit"}
          count={formatObserved(overview.since)}
        >
          {kinds.length ? (
            <List
              head="What changed"
              name={(what) => `${counts[what]} ${label(what)}`}
              under={(what) => of(what)[0]?.text ?? ""}
              columns={[
                {
                  head: "Newest",
                  width: 90,
                  cell: (what) => <small>{day(of(what)[0]?.at)}</small>,
                },
              ]}
              rows={kinds}
              keyOf={(what) => what}
              chosen={item}
              onOpen={(what) => change({ item: what })}
            />
          ) : (
            <Quiet title="Nothing changed" />
          )}
        </Window>
      }
      detail={
        item &&
        chosen && (
          <Window
            id="detail"
            address={address}
            title="Changes"
            count={`${counts[item]} ${label(item)}`}
            onClose={() => change({ item: null, big: null })}
          >
            <div className="camp-detail">
              <ul className="camp-lines">{chosen.map(row)}</ul>
              {chosen.length < counts[item] && (
                <small>
                  {counts[item] - chosen.length} older ones not listed
                </small>
              )}
            </div>
          </Window>
        )
      }
    />
  );
}

function About({
  summary,
  address,
}: {
  summary: CampaignSummary;
  address: Address;
}) {
  const { research } = summary;
  return (
    <div className="camp-pair one">
      <Window
        id="about"
        address={address}
        title="About this campaign"
        onClose={() => address.go({})}
      >
        <div className="camp-detail">
          <Facts
            facts={[
              [
                "Created",
                `${formatObserved(summary.created_at)} by ${summary.actor}`,
              ],
              ["Id", <code>{summary.campaign_id}</code>],
              ["Note", summary.note],
              [
                "Coverage",
                `${research.coverage.reviewed} of ${research.coverage.planned} planned surfaces reviewed in ${plural(research.sweep_count, "sweep")}${research.research_mode ? ". Agents must cite a hypothesis" : ""}`,
              ],
              [
                "Limits of the record",
                summary.unresolved.length > 0 && (
                  <ul>
                    {summary.unresolved.map((reason) => (
                      <li key={reason}>{reason}</li>
                    ))}
                  </ul>
                ),
              ],
            ]}
          />
        </div>
      </Window>
    </div>
  );
}

export function Campaign({ id }: { id: string }) {
  const valid = /^[0-9a-f]{32}$/.test(id);
  const base = `${CAMPAIGN_API}/${valid ? id : "invalid"}`;
  const since = useLastVisit(id);
  const overview = useWorkspaceData<CampaignOverview>(
    `${base}/overview${since ? `?since=${encodeURIComponent(since)}` : ""}`,
  );
  const summary = useWorkspaceData<CampaignSummary>(base);
  const map = useWorkspaceData<CodeMap>(`${base}/sources?limit=20`);
  const surface = useWorkspaceData<SurfaceMap>(`${base}/surface`);
  const [now, setNow] = useState(() => Date.now());
  const [tick, setTick] = useState(0);
  const address = useAddress();

  const reload = () => {
    overview.refresh();
    setTick((n) => n + 1);
  };
  useEffect(() => {
    const timer = window.setInterval(() => {
      if (document.hidden) return;
      setNow(Date.now());
      reload();
    }, REFRESH);
    return () => window.clearInterval(timer);
  }, []);
  // Most actions answer with the campaign as it is now.
  const changed = (next?: CampaignSummary) => {
    reload();
    if (next) summary.mutate(next);
    else summary.refresh();
  };

  const value = overview.value;
  if (!value)
    return overview.error ? (
      <ErrorState message={overview.error} refresh={overview.refresh} />
    ) : (
      <Loading />
    );

  const { campaign, hypotheses, knowledge } = value;
  const { working, waiting } = value.now;
  const page = `/console/research/campaigns/${id}`;
  const launch = `/console/research/new?campaign=${id}`;
  const pinned = map.value?.sources ?? [];
  const sum = (key: "opened" | "files") =>
    pinned.reduce((total, source) => total + source[key], 0);

  const sections: { id: string; label: string; count: React.ReactNode }[] = [
    { id: "now", label: "Now", count: waiting.length },
    {
      id: "changes",
      label: "Changes",
      count: Object.values(value.changed_counts).reduce((a, b) => a + b, 0),
    },
    {
      id: "hypotheses",
      label: "Hypotheses",
      count: hypotheses.open + hypotheses.testing + hypotheses.decided,
    },
    {
      id: "findings",
      label: "Findings",
      count: findingRows(value, summary.value).length,
    },
    {
      id: "knowledge",
      label: "Knowledge",
      count: knowledge.claim + knowledge.confirmed,
    },
    {
      id: "code",
      label: "Code",
      count: pinned.length ? `${sum("opened")} of ${sum("files")}` : 0,
    },
    {
      id: "surface",
      label: "Surface",
      count: surface.value
        ? surface.value.routes.length - surface.value.counts.untouched
        : 0,
    },
    {
      id: "arenas",
      label: "Arenas",
      count: working.length + value.ended.length,
    },
  ];
  const asked = address.query.get("view") ?? "now";
  const view =
    asked === "about" || sections.some((one) => one.id === asked)
      ? asked
      : "now";
  const pane = address.query.get("pane") ?? "waiting";

  function act(item: WaitingItem) {
    const key = item.ref?.slice(item.ref.indexOf(":") + 1) ?? "";
    switch (item.kind) {
      case "question":
        return openDirection({ answer: Number(key) });
      case "budget":
        return openDirection({ kind: "stop_hypothesis", hypothesis: key });
      case "verify":
        return address.go({ view: "findings", show: "verify", item: key });
      case "disclose":
        return address.go({ view: "findings", show: "verified", item: key });
      case "draft":
        return address.go({ view: "findings", show: "unsent", item: key });
      case "claims":
      case "imported":
      case "stale":
        return address.go({
          view: "knowledge",
          show: item.kind,
          item: "first",
        });
      case "no_focus":
        return openDirection({ kind: "focus" });
      case "no_source":
        return navigate(`${page}/code`);
      case "no_arena":
        return navigate(launch);
    }
  }
  function all(kind: WaitingItem["kind"]) {
    const show = { verify: "verify", disclose: "verified", draft: "unsent" }[
      kind as string
    ];
    if (show) address.go({ view: "findings", show });
    return !!show;
  }

  return (
    <div className="camp">
      <header className="camp-head">
        <div>
          <h1 tabIndex={-1}>{campaign.name}</h1>
          <p>
            {[
              campaign.product,
              ...pinned.map(
                (source) => `source ${source.name} at ${source.requested_ref}`,
              ),
              ...(summary.value?.research.status === "shelved"
                ? ["shelved as saturated"]
                : []),
            ].join(" · ")}
          </p>
        </div>
        <div className="camp-actions">
          <button
            type="button"
            className="camp-button"
            onClick={() => address.go({ view: "about" })}
          >
            About
          </button>
          <a className="camp-button" href={launch}>
            Launch an arena
          </a>
          <button
            type="button"
            className="camp-button gold"
            onClick={() => openDirection({})}
          >
            Direct
          </button>
        </div>
      </header>
      <nav className="camp-nav" aria-label="Campaign sections">
        {sections.map((one) => (
          <a
            key={one.id}
            href={one.id === "now" ? page : `${page}?view=${one.id}`}
            aria-current={view === one.id ? "page" : undefined}
          >
            {one.label} <b>{one.count}</b>
          </a>
        ))}
      </nav>
      <ErrorBoundary key={view} label="This section">
        {view === "now" && (
          <div className={`camp-now${address.query.has("big") ? " one" : ""}`}>
            <div className="camp-switch">
              <Tabs
                label="Window"
                value={pane}
                onChange={(next) =>
                  address.change({ pane: next, big: null }, true)
                }
                tabs={[
                  { id: "waiting", label: "Waiting", count: waiting.length },
                  { id: "agents", label: "Agents" },
                  { id: "direction", label: "Direction" },
                ]}
              />
            </div>
            <Waiting
              items={waiting}
              address={address}
              picked={pane === "waiting"}
              onAct={act}
              onAll={all}
            />
            <Agents
              working={working}
              now={now}
              address={address}
              picked={pane === "agents"}
            />
            <Direction
              items={value.direction}
              address={address}
              picked={pane === "direction"}
            />
          </div>
        )}
        {view === "changes" && (
          <Since overview={value} first={!since} address={address} />
        )}
        {view === "hypotheses" && (
          <Hypotheses
            campaignId={id}
            map={map.value}
            tick={tick}
            address={address}
          />
        )}
        {view === "findings" && (
          <Findings
            overview={value}
            summary={summary.value}
            address={address}
            onChanged={changed}
          />
        )}
        {view === "knowledge" && (
          <Knowledge overview={value} address={address} onChanged={reload} />
        )}
        {view === "code" && (
          <Code
            campaignId={id}
            map={map.value}
            error={map.error}
            refresh={map.refresh}
            address={address}
          />
        )}
        {view === "surface" && (
          <Surface
            campaignId={id}
            surface={surface.value}
            error={surface.error}
            refresh={surface.refresh}
            address={address}
          />
        )}
        {view === "arenas" && (
          <Arenas
            overview={value}
            summary={summary.value}
            address={address}
            onChanged={changed}
          />
        )}
        {view === "about" &&
          (summary.value ? (
            <About summary={summary.value} address={address} />
          ) : summary.error ? (
            <ErrorState message={summary.error} refresh={summary.refresh} />
          ) : (
            <Loading />
          ))}
      </ErrorBoundary>
    </div>
  );
}
