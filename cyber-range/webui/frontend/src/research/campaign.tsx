// RE-07: one page that says where a campaign stands and what to do next.
import { useEffect, useState } from "react";
import type React from "react";
import { ago, parse } from "../shared/board";
import { openDirection } from "../shared/direction";
import { navigate } from "../router";
import type {
  CampaignOverview,
  CampaignSummary,
  CodeMap,
  HypothesisPage,
  HypothesisView,
  ResearchStep,
  WaitingItem,
} from "../types";
import {
  ErrorState,
  Loading,
  PageHead,
  formatObserved,
  useWorkspaceData,
} from "../ui";
import { JoinArena, arenaHref, plural } from "./campaign-arenas";
import { DraftDrawer, ReviewDrawer, type ReviewView } from "./campaign-drawers";
import {
  AddFinding,
  CAMPAIGN_API,
  CAPTION,
  FindingDrawer,
  STATE_LABEL,
} from "./campaign-finding";
import "./campaign.css";

const REFRESH = 15_000;
const HOUR = 3_600_000;
const SAME_KIND_SHOWN = 3;
const FINDINGS_SHOWN = 10;
const ENDED_SHOWN = 5;
const AREAS_SHOWN = 10;

const capital = (text: string) => text.charAt(0).toUpperCase() + text.slice(1);
const day = (value: string | null | undefined) => {
  const at = parse(value);
  return at
    ? new Date(at).toLocaleDateString("en-GB", {
        day: "numeric",
        month: "short",
      })
    : "";
};
const clock = (value: string) =>
  new Date(parse(value)).toLocaleTimeString("en-GB", {
    hour: "2-digit",
    minute: "2-digit",
  });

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

function Box({
  title,
  aside,
  children,
}: {
  title: string;
  aside?: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <section className="camp-box" aria-label={title}>
      <header>
        <h2>{title}</h2>
        {aside}
      </header>
      {children}
    </section>
  );
}

function Quiet({ title, detail }: { title: string; detail?: string }) {
  return (
    <div className="camp-quiet">
      <p>{title}</p>
      {detail && <small>{detail}</small>}
    </div>
  );
}

function More({
  all,
  total,
  shown,
  onToggle,
}: {
  all: boolean;
  total: number;
  shown: number;
  onToggle: () => void;
}) {
  if (total <= shown) return null;
  return (
    <p className="camp-foot">
      <button type="button" className="camp-link" onClick={onToggle}>
        {all ? `Show the first ${shown}` : `Show all ${total}`}
      </button>
    </p>
  );
}

const TOOL: Record<ResearchStep["tool"], string> = {
  http: "Request",
  code: "Read",
  exec: "Command",
  browser: "Page",
  poc: "PoC",
  file: "File",
};

function Step({ step }: { step: ResearchStep }) {
  const target = step.target ?? "";
  const searched = step.tool === "code" && step.method === "search";
  return (
    <>
      {searched ? "Searched" : TOOL[step.tool]}{" "}
      <code>
        {step.tool === "http" && `${step.method} `}
        {step.tool === "code" && !searched ? target.split("/").pop() : target}
      </code>
      {step.status ? ` ${step.status}` : ""}
    </>
  );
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
  onAct,
}: {
  items: WaitingItem[];
  onAct: (item: WaitingItem) => void;
}) {
  // Many of one kind must not push the others out of sight.
  const [whole, setWhole] = useState<string[]>([]);
  const nth = new Map<string, number>();
  const rows = items.map((item) => {
    const place = (nth.get(item.kind) ?? 0) + 1;
    nth.set(item.kind, place);
    return { item, place };
  });
  const shown = rows.filter(
    ({ item, place }) =>
      place <= SAME_KIND_SHOWN + 1 || whole.includes(item.kind),
  );
  return (
    <Box
      title="Waiting for you"
      aside={items.length > 1 && <span>Most blocking first</span>}
    >
      {items.length ? (
        <ul>
          {shown.map(({ item, place }, index) => {
            const { verb, action, text } = WAITING[item.kind];
            const more = (nth.get(item.kind) ?? 0) - SAME_KIND_SHOWN;
            if (
              place > SAME_KIND_SHOWN &&
              more > 1 &&
              !whole.includes(item.kind)
            )
              return (
                <li key={`more ${item.kind}`} className="camp-row camp-wait">
                  <b>{verb}</b>
                  <p>{more} more like these</p>
                  <button
                    type="button"
                    className="camp-button"
                    onClick={() => setWhole([...whole, item.kind])}
                  >
                    Show all
                  </button>
                </li>
              );
            return (
              <li
                key={item.ref ?? item.kind}
                className={`camp-row camp-wait${index ? "" : " first"}`}
              >
                <b>{verb}</b>
                <div>
                  <p>{text(item)}</p>
                  {item.by && (
                    <small>
                      {item.by}, {day(item.at)}
                    </small>
                  )}
                </div>
                <button
                  type="button"
                  className={`camp-button${index ? "" : " gold"}`}
                  onClick={() => onAct(item)}
                >
                  {action}
                </button>
              </li>
            );
          })}
        </ul>
      ) : (
        <Quiet title="Nothing waits for you" />
      )}
    </Box>
  );
}

const isActive = (step: ResearchStep | null, now: number) =>
  !!step && now - parse(step.at) < HOUR;

function Agents({
  working,
  now,
}: {
  working: CampaignOverview["now"]["working"];
  now: number;
}) {
  const agents = working.flatMap((arena) =>
    arena.agents.map((agent) => ({ ...agent, arena })),
  );
  const one = working.length === 1 ? working[0] : null;
  return (
    <Box
      title="Agents"
      aside={
        one ? (
          <span>
            {one.name || one.arena_id}
            {one.expires_at && `, closes ${clock(one.expires_at)}`}
          </span>
        ) : (
          working.length > 1 && <span>{working.length} arenas</span>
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
    </Box>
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

function Since({
  overview,
  first,
}: {
  overview: CampaignOverview;
  first: boolean;
}) {
  const counts = overview.changed_counts;
  const kinds = [
    ...Object.keys(CHANGES).filter((what) => counts[what]),
    ...Object.keys(counts).filter((what) => !CHANGES[what]),
  ];
  return (
    <Box
      title={first ? "The last seven days" : "Since your last visit"}
      aside={<span>{formatObserved(overview.since)}</span>}
    >
      {kinds.length ? (
        <div className="camp-since">
          {kinds.map((what) => {
            const items = overview.changed.filter((item) => item.what === what);
            const [one, many] = CHANGES[what] ?? [
              what.replace("_", " "),
              what.replace("_", " "),
            ];
            return (
              <details key={what}>
                <summary>
                  <b className={what.endsWith("supported") ? "camp-bad" : ""}>
                    {counts[what]}
                  </b>
                  <span>{counts[what] === 1 ? one : many}</span>
                </summary>
                <ul>
                  {items.map((item, index) => (
                    <li key={index}>
                      {item.text || item.ref}
                      <small>
                        {item.ref?.startsWith("hypothesis:") &&
                          `${item.ref.slice(11)}, `}
                        {item.by && `${item.by}, `}
                        {day(item.at)}
                      </small>
                    </li>
                  ))}
                  {items.length < counts[what] && (
                    <li>
                      <small>
                        {counts[what] - items.length} older ones not listed
                      </small>
                    </li>
                  )}
                </ul>
              </details>
            );
          })}
        </div>
      ) : (
        <Quiet title="Nothing changed" />
      )}
    </Box>
  );
}

function Direction({ items }: { items: CampaignOverview["direction"] }) {
  const focus = items.filter((item) => item.kind === "focus");
  const rules = items.filter((item) => item.kind === "constraint");
  const asked = items.filter((item) => item.kind === "question");
  const where = (item: CampaignOverview["direction"][number]) =>
    item.arena_id ? " One arena only." : "";
  return (
    <div className="camp-two">
      <Box
        title="Direction"
        aside={
          <button
            type="button"
            className="camp-link"
            onClick={() => openDirection({})}
          >
            All messages
          </button>
        }
      >
        <div className="camp-focus">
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
                  {where(item)}
                </small>
              </div>
            ))
          ) : (
            <Quiet
              title="No focus is set"
              detail="Tell the agents what matters most now."
            />
          )}
          <button
            type="button"
            className="camp-button"
            onClick={() => openDirection({ kind: "focus" })}
          >
            {focus.length ? "Change focus" : "Set a focus"}
          </button>
          {asked.length > 0 && (
            <>
              <h3>You asked the agents</h3>
              <ul>
                {asked.map((item) => (
                  <li key={item.id}>
                    {item.text}
                    <small>{day(item.at)}, not answered yet</small>
                  </li>
                ))}
              </ul>
            </>
          )}
        </div>
      </Box>
      <Box
        title="Standing constraints"
        aside={
          <button
            type="button"
            className="camp-link"
            onClick={() => openDirection({ kind: "constraint" })}
          >
            Add
          </button>
        }
      >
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
          <Quiet
            title="None"
            detail="Agents follow the briefing of their arena."
          />
        )}
      </Box>
    </div>
  );
}

function folders(item: HypothesisView) {
  const names = (item.files ?? []).map(
    (file) => file.split("/").slice(-2, -1)[0] ?? file,
  );
  return [...new Set(names)].join(", ");
}

const TABS = [
  { id: "open", label: "Undecided" },
  { id: "tested", label: "Decided" },
  { id: "", label: "All" },
];

function Hypotheses({
  campaignId,
  map,
  tick,
}: {
  campaignId: string;
  map: CodeMap | null;
  tick: number;
}) {
  const [status, setStatus] = useState("open");
  const [owner, setOwner] = useState("");
  const [area, setArea] = useState("");
  const [before, setBefore] = useState<number | null>(null);
  const query = new URLSearchParams({ limit: "10" });
  if (status) query.set("status", status);
  if (owner) query.set("owner", owner);
  if (area) {
    const [source, path] = area.split("\n");
    query.set("source", source);
    query.set("area", path);
  }
  if (before) query.set("before", String(before));
  const { value, error, loading, refresh } = useWorkspaceData<HypothesisPage>(
    `${CAMPAIGN_API}/${campaignId}/hypotheses?${query}`,
  );
  useEffect(() => {
    if (tick) refresh();
  }, [tick]);
  const states = value?.states;
  const undecided = states ? states.open + states.testing : 0;
  const count: Record<string, number> = {
    open: undecided,
    tested: states?.decided ?? 0,
    "": undecided + (states?.decided ?? 0),
  };
  const sources = map?.sources ?? [];
  const areas = sources.flatMap((source) =>
    source.areas
      .filter((item) => item.opened && item.area !== "./")
      .map((item) => ({
        value: `${source.name}\n${item.area}`,
        label:
          (sources.length > 1 ? `${source.name}: ` : "") + shortArea(item.area),
      })),
  );
  const filter =
    (set: (value: string) => void) =>
    (event: React.ChangeEvent<HTMLSelectElement>) => {
      set(event.target.value);
      setBefore(null);
    };
  return (
    <Box
      title="Hypotheses"
      aside={
        <div className="camp-filters">
          <div className="camp-tabs" role="group" aria-label="State">
            {TABS.map((tab) => (
              <button
                key={tab.id}
                type="button"
                aria-pressed={status === tab.id}
                onClick={() => {
                  setStatus(tab.id);
                  setBefore(null);
                }}
              >
                {tab.label} {states && count[tab.id]}
              </button>
            ))}
          </div>
          <label>
            Who
            <select value={owner} onChange={filter(setOwner)}>
              <option value="">Anyone</option>
              {value?.owners?.map((name) => (
                <option key={name}>{name}</option>
              ))}
            </select>
          </label>
          <label>
            Code area
            <select value={area} onChange={filter(setArea)}>
              <option value="">Anywhere</option>
              {areas.map((item) => (
                <option key={item.value} value={item.value}>
                  {item.label}
                </option>
              ))}
            </select>
          </label>
        </div>
      }
    >
      {error && !value ? (
        <ErrorState message={error} refresh={refresh} />
      ) : !value ? (
        <Loading />
      ) : value.hypotheses.length ? (
        <div className="camp-scroll" aria-busy={loading}>
          <table>
            <thead>
              <tr>
                <th scope="col">Claim</th>
                <th scope="col">State</th>
                <th scope="col">Last step</th>
                <th scope="col">Code read for it</th>
                <th scope="col">Probes left</th>
                <th scope="col">Worked on by</th>
              </tr>
            </thead>
            <tbody>
              {value.hypotheses.map((item) => {
                const files =
                  (item.files?.length ?? 0) + (item.more_files ?? 0);
                return (
                  <tr key={`${item.arena_id} ${item.id}`}>
                    <td className="camp-claim">
                      <p>{String(item.contract.invariant ?? item.id)}</p>
                      <small>{item.id}</small>
                    </td>
                    <td>
                      {capital(
                        item.status === "tested"
                          ? (item.outcome ?? "decided")
                          : (item.state ?? "open"),
                      )}
                      {item.note && <small>{item.note}</small>}
                    </td>
                    <td>
                      {item.last_step ? (
                        <>
                          <Step step={item.last_step} />
                          <small>{day(item.last_step.at)}</small>
                        </>
                      ) : (
                        "Not started"
                      )}
                    </td>
                    <td>
                      {files ? plural(files, "file") : "None"}
                      {files > 0 && <small>{folders(item)}</small>}
                    </td>
                    <td className="camp-num">
                      {item.probes_left} of {item.probe_budget}
                    </td>
                    <td>
                      {item.workers?.map((who) => who.name).join(", ") ||
                        `Nobody yet; registered by ${item.registered_by}`}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      ) : owner || area ? (
        <Quiet title="No hypothesis matches these filters" />
      ) : count[""] ? (
        <Quiet
          title={
            status === "open" ? "All of them are decided" : "None is decided"
          }
        />
      ) : (
        <Quiet
          title="No hypotheses yet"
          detail="Agents and operators register them from an arena."
        />
      )}
      {(before || value?.next_before) && (
        <div className="camp-foot camp-pages">
          <button
            type="button"
            className="camp-link"
            disabled={!before}
            onClick={() => setBefore(null)}
          >
            ← Newest
          </button>
          <button
            type="button"
            className="camp-link"
            disabled={!value?.next_before}
            onClick={() => setBefore(value?.next_before ?? null)}
          >
            Older →
          </button>
        </div>
      )}
    </Box>
  );
}

const shortArea = (area: string) =>
  area.split("/").filter(Boolean).slice(-2).join("/") + "/";

function Code({
  campaignId,
  map,
  error,
  refresh,
}: {
  campaignId: string;
  map: CodeMap | null;
  error: string;
  refresh: () => void;
}) {
  const page = `/console/research/campaigns/${campaignId}/code`;
  const open = (source: string, area: string) =>
    `${page}?${new URLSearchParams({ source, path: area.replace(/^\.\//, "").replace(/\/$/, "") })}`;
  return (
    <Box
      title="Code"
      aside={
        <a href={page}>
          {map?.sources.length ? "Open the code" : "Pin a source"}
        </a>
      }
    >
      {error && !map ? (
        <ErrorState message={error} refresh={refresh} />
      ) : !map ? (
        <Loading />
      ) : map.sources.length ? (
        map.sources.map((source) => {
          const seen = source.areas
            .filter((area) => area.opened)
            .sort((a, b) => b.opened - a.opened);
          const not = source.areas.filter((area) => !area.opened);
          return (
            <div key={source.name}>
              {map.sources.length > 1 && (
                <h3 className="camp-source">
                  {source.name} at {source.requested_ref}
                </h3>
              )}
              {source.problem ? (
                <Quiet
                  title={`${source.name} cannot be read`}
                  detail={source.problem}
                />
              ) : (
                <div className="camp-code">
                  <ul aria-label="Areas read">
                    {seen.slice(0, AREAS_SHOWN).map((area) => (
                      <li
                        key={area.area + area.only_own_files}
                        className="camp-row camp-area"
                      >
                        <a
                          href={open(source.name, area.area)}
                          title={area.area}
                        >
                          <code>{shortArea(area.area)}</code>
                        </a>
                        <progress
                          max={area.files || 1}
                          value={area.opened}
                          aria-label={`${area.opened} of ${area.files} files opened`}
                        />
                        <small>
                          {area.opened} of {area.files}
                          {area.changed_since > 0 && (
                            <span className="camp-warn">
                              {" "}
                              {area.changed_since} stale
                            </span>
                          )}
                        </small>
                      </li>
                    ))}
                    {!seen.length && (
                      <li>
                        <Quiet title="Nothing was read yet" />
                      </li>
                    )}
                  </ul>
                  <ul aria-label="Untouched areas">
                    {not.slice(0, AREAS_SHOWN).map((area) => (
                      <li
                        key={area.area + area.only_own_files}
                        className="camp-row camp-area untouched"
                      >
                        <a
                          href={open(source.name, area.area)}
                          title={area.area}
                        >
                          <code>{shortArea(area.area)}</code>
                        </a>
                        <small>untouched, {plural(area.files, "file")}</small>
                      </li>
                    ))}
                    {not.length > AREAS_SHOWN && (
                      <li className="camp-row">
                        <small>
                          {not.length - AREAS_SHOWN} more untouched areas
                        </small>
                      </li>
                    )}
                  </ul>
                </div>
              )}
              <p className="camp-foot">
                {source.opened} of {source.files} files were opened through
                Nidavellir
                {source.changed_since
                  ? `, and ${source.changed_since} of them changed since`
                  : ""}
                . Agents may also read source elsewhere.
              </p>
            </div>
          );
        })
      ) : (
        <Quiet
          title="No source is pinned"
          detail="Pin a commit of a checkout: you and the agents then read the same code."
        />
      )}
    </Box>
  );
}

const need = (name: string) =>
  name === "Technically verified" ? "Your verification" : name;

function needs(finding: CampaignOverview["findings"][number]) {
  if (!finding.needs.length) return finding.next ?? "Nothing";
  const more = finding.needs.length - 3;
  return (
    finding.needs.slice(0, 3).map(need).join(", ") +
    (more > 0 ? ` and ${more} more` : "")
  );
}

function Findings({
  overview,
  onFinding,
  onDraft,
  onChanged,
}: {
  overview: CampaignOverview;
  onFinding: (finding: CampaignOverview["findings"][number]) => void;
  onDraft: (id: string) => void;
  onChanged: () => void;
}) {
  const [all, setAll] = useState(false);
  const { findings, drafts, campaign } = overview;
  const shown = all ? findings : findings.slice(0, FINDINGS_SHOWN);
  return (
    <Box
      title="Findings and disclosure"
      aside={
        <span>
          {plural(findings.length, "finding")}
          {drafts.length > 0 && `, ${plural(drafts.length, "unsent report")}`}
        </span>
      }
    >
      {findings.length + drafts.length ? (
        <div className="camp-scroll">
          <table>
            <thead>
              <tr>
                <th scope="col">Finding</th>
                <th scope="col">Severity</th>
                <th scope="col">Evidence</th>
                <th scope="col" title={CAPTION}>
                  Disclosure
                </th>
                <th scope="col">Still needs</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((finding) => (
                <tr key={finding.finding_id}>
                  <td className="camp-claim">
                    <button
                      type="button"
                      className="camp-open"
                      onClick={() => onFinding(finding)}
                    >
                      {finding.title}
                    </button>
                    <small>
                      {finding.cwe || "no CWE"}, {finding.by},{" "}
                      {day(finding.reported_at)}
                    </small>
                  </td>
                  <td>
                    {finding.severity ? capital(finding.severity) : "Not rated"}
                  </td>
                  <td>
                    {finding.verdict === "refuted" ? (
                      "Refuted"
                    ) : finding.verified ? (
                      <span className="camp-ok">Verified</span>
                    ) : (
                      <span className="camp-warn">Not verified</span>
                    )}
                  </td>
                  <td>{STATE_LABEL[finding.disclosure]}</td>
                  <td>{needs(finding)}</td>
                </tr>
              ))}
              {drafts.map((draft) => (
                <tr key={draft.draft_id}>
                  <td className="camp-claim">
                    <button
                      type="button"
                      className="camp-open"
                      onClick={() => onDraft(draft.draft_id)}
                    >
                      {draft.title || "Untitled report"}
                    </button>
                    <small>
                      Kept draft, {draft.by}, {day(draft.saved_at)}
                    </small>
                  </td>
                  <td>
                    {typeof draft.fields.severity === "string"
                      ? capital(draft.fields.severity)
                      : "Not rated"}
                  </td>
                  <td>None</td>
                  <td>Not sent</td>
                  <td>A corrected report from the agent</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <Quiet title="No findings yet" />
      )}
      <More
        all={all}
        total={findings.length}
        shown={FINDINGS_SHOWN}
        onToggle={() => setAll(!all)}
      />
      <details className="camp-foot">
        <summary>Add a finding by its id</summary>
        <AddFinding campaignId={campaign.campaign_id} onChanged={onChanged} />
      </details>
    </Box>
  );
}

function Arenas({
  overview,
  onChanged,
}: {
  overview: CampaignOverview;
  onChanged: () => void;
}) {
  const [all, setAll] = useState(false);
  const { working } = overview.now;
  const { ended, campaign } = overview;
  return (
    <Box
      title="Arenas"
      aside={
        <span>
          {working.length} running, {ended.length} ended
        </span>
      }
    >
      {working.length + ended.length ? (
        <ul>
          {working.map((arena) => (
            <li key={arena.arena_id} className="camp-row camp-arena">
              <a href={arenaHref(arena.arena_id)}>
                {arena.name || arena.arena_id}
              </a>
              <small>
                <span className="camp-ok">
                  {arena.status === "active"
                    ? "Running"
                    : capital(arena.status)}
                </span>
                {arena.expires_at &&
                  `, closes ${day(arena.expires_at)} ${clock(arena.expires_at)}`}
              </small>
            </li>
          ))}
          {(all ? ended : ended.slice(0, ENDED_SHOWN)).map((arena) => (
            <li key={arena.arena_id} className="camp-row camp-arena">
              <a href={arenaHref(arena.arena_id)}>
                {arena.name || arena.arena_id}
              </a>
              <small>
                {capital(arena.status ?? "record removed")}{" "}
                {day(arena.ended_at)}
              </small>
            </li>
          ))}
        </ul>
      ) : (
        <Quiet title="No arena yet" />
      )}
      <More
        all={all}
        total={ended.length}
        shown={ENDED_SHOWN}
        onToggle={() => setAll(!all)}
      />
      <JoinArena campaignId={campaign.campaign_id} onChanged={onChanged} />
    </Box>
  );
}

// What the page does not need every day: identity, saturation and record limits.
function About({ summary }: { summary: CampaignSummary }) {
  const { research } = summary;
  return (
    <details className="camp-box camp-about">
      <summary>About this campaign</summary>
      <dl>
        <div>
          <dt>Created</dt>
          <dd>
            {formatObserved(summary.created_at)} by {summary.actor}
          </dd>
        </div>
        <div>
          <dt>Id</dt>
          <dd>
            <code>{summary.campaign_id}</code>
          </dd>
        </div>
        {summary.note && (
          <div>
            <dt>Note</dt>
            <dd>{summary.note}</dd>
          </div>
        )}
        <div>
          <dt>Coverage</dt>
          <dd>
            {research.coverage.reviewed} of {research.coverage.planned} planned
            surfaces reviewed in {plural(research.sweep_count, "sweep")}
            {research.research_mode && ". Agents must cite a hypothesis"}
          </dd>
        </div>
        <div>
          <dt>Limits of the record</dt>
          <dd>
            <ul>
              {summary.unresolved.map((reason) => (
                <li key={reason}>{reason}</li>
              ))}
            </ul>
          </dd>
        </div>
      </dl>
    </details>
  );
}

type Open =
  { finding: string } | { draft: string } | { review: ReviewView } | null;

export function Campaign({ id }: { id: string }) {
  const valid = /^[0-9a-f]{32}$/.test(id);
  const base = `${CAMPAIGN_API}/${valid ? id : "invalid"}`;
  const since = useLastVisit(id);
  const overview = useWorkspaceData<CampaignOverview>(
    `${base}/overview${since ? `?since=${encodeURIComponent(since)}` : ""}`,
  );
  const summary = useWorkspaceData<CampaignSummary>(base);
  const map = useWorkspaceData<CodeMap>(`${base}/sources?limit=20`);
  const [now, setNow] = useState(() => Date.now());
  const [tick, setTick] = useState(0);
  const [open, setOpen] = useState<Open>(null);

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
  const changed = () => {
    reload();
    summary.refresh();
  };

  const value = overview.value;
  if (!value)
    return overview.error ? (
      <ErrorState message={overview.error} refresh={overview.refresh} />
    ) : (
      <Loading />
    );

  const { campaign, hypotheses } = value;
  const { working, waiting } = value.now;
  const page = `/console/research/campaigns/${id}`;
  const launch = `/console/research/new?campaign=${id}`;
  const agents = working.flatMap((arena) => arena.agents);
  const active = agents.filter((agent) => isActive(agent.last_step, now));
  const undecided = hypotheses.open + hypotheses.testing;
  const total = undecided + hypotheses.decided;
  const pinned = map.value?.sources ?? [];

  const inArena = (finding: { arena_id: string; finding_id: string }) =>
    `${arenaHref(finding.arena_id)}?tab=findings&finding=${finding.finding_id}`;

  function act(item: WaitingItem) {
    const key = item.ref?.slice(item.ref.indexOf(":") + 1) ?? "";
    switch (item.kind) {
      case "question":
        return openDirection({ answer: Number(key) });
      case "budget":
        return openDirection({ kind: "stop_hypothesis", hypothesis: key });
      case "verify":
        return navigate(
          inArena({ arena_id: item.arena_id ?? "", finding_id: key }),
        );
      case "disclose":
        return setOpen({ finding: key });
      case "draft":
        return setOpen({ draft: key });
      case "claims":
      case "imported":
      case "stale":
        return setOpen({ review: item.kind });
      case "no_focus":
        return openDirection({ kind: "focus" });
      case "no_source":
        return navigate(`${page}/code`);
      case "no_arena":
        return navigate(launch);
    }
  }

  const findingId = open && "finding" in open ? open.finding : null;
  const chosen = summary.value?.findings.find((group) =>
    group.members.some((member) => member.finding_id === findingId),
  );
  const draft =
    open && "draft" in open
      ? value.drafts.find((item) => item.draft_id === open.draft)
      : undefined;

  return (
    <>
      <PageHead
        overline="WORKSPACE / RESEARCH / CAMPAIGN"
        title={campaign.name}
        subtitle={[
          campaign.product,
          ...pinned.map(
            (source) => `source ${source.name} at ${source.requested_ref}`,
          ),
        ].join(" · ")}
        action={
          <span className="page-actions">
            <a className="button button-outline" href={`${page}/code`}>
              Code
            </a>
            <a className="button button-outline" href={launch}>
              Launch an arena
            </a>
            <button
              type="button"
              className="button button-gold"
              onClick={() => openDirection({})}
            >
              Direct
            </button>
          </span>
        }
      />
      <div className="camp">
        <p className="camp-lede">
          <b>
            {agents.length
              ? `${active.length} of ${plural(agents.length, "agent")}`
              : "No agent is bound"}
          </b>
          {agents.length > 0 && " active in the last hour"},{" "}
          <b>{waiting.length ? plural(waiting.length, "thing") : "nothing"}</b>{" "}
          waiting for you,{" "}
          {total
            ? `${undecided} of ${total} hypotheses undecided`
            : "no hypotheses yet"}
          .
          {summary.value?.research.status === "shelved" &&
            " The research is shelved as saturated."}
        </p>
        <div className="camp-two">
          <Waiting items={waiting} onAct={act} />
          <div className="camp">
            <Agents working={working} now={now} />
            <Since overview={value} first={!since} />
          </div>
        </div>
        <Direction items={value.direction} />
        <Hypotheses campaignId={id} map={map.value} tick={tick} />
        <Code
          campaignId={id}
          map={map.value}
          error={map.error}
          refresh={map.refresh}
        />
        <Findings
          overview={value}
          onFinding={(finding) => setOpen({ finding: finding.finding_id })}
          onDraft={(key) => setOpen({ draft: key })}
          onChanged={changed}
        />
        <Arenas overview={value} onChanged={changed} />
        {summary.value && <About summary={summary.value} />}
      </div>
      {chosen && (
        <FindingDrawer
          key={chosen.research_key}
          campaignId={id}
          finding={chosen}
          onChanged={changed}
          onClose={() => setOpen(null)}
        />
      )}
      {draft && <DraftDrawer draft={draft} onClose={() => setOpen(null)} />}
      {open && "review" in open && (
        <ReviewDrawer
          campaignId={id}
          view={open.review}
          onDecided={reload}
          onClose={() => setOpen(null)}
        />
      )}
    </>
  );
}
