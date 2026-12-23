// RE-07: the sections with a list on the left and what was chosen beside it.
import { useEffect, useState } from "react";
import type {
  CampaignOverview,
  CampaignSummary,
  CodeMap,
  HypothesisPage,
  HypothesisView,
  KnowledgeEntry,
} from "../types";
import { ErrorState, Loading, useWorkspaceData } from "../ui";
import { JoinArena, arenaHref, plural } from "./campaign-arenas";
import {
  DraftDetail,
  EntryDetail,
  Evidence,
  FindingDetail,
  HypothesisDetail,
  KIND,
  type FindingRow,
} from "./campaign-details";
import { AddFinding, CAMPAIGN_API, STATE_LABEL } from "./campaign-finding";
import { Step, capital, clock, day } from "./campaign-text";
import {
  Facts,
  List,
  Pages,
  Pair,
  Part,
  Quiet,
  Select,
  Tabs,
  Window,
  type Address,
  type Column,
} from "./campaign-window";

const PAGE = 25;
const START = { item: null, before: null, from: null, big: null };

const shortArea = (area: string) =>
  area === "./"
    ? area
    : `${area.split("/").filter(Boolean).slice(-2).join("/")}/`;

// --- hypotheses ----------------------------------------------------------------

const workers = (row: HypothesisView) =>
  row.workers?.map((who) => who.name).join(", ") || row.registered_by;

const HYPOTHESES: Column<HypothesisView>[] = [
  {
    head: "State",
    width: 104,
    cell: (row) => (
      <span className={row.outcome === "supported" ? "camp-bad" : ""}>
        {capital(
          row.status === "tested"
            ? (row.outcome ?? "decided")
            : (row.state ?? "open"),
        )}
      </span>
    ),
  },
  {
    head: "Last step",
    width: 300,
    wide: true,
    cell: (row) =>
      row.last_step ? <Step step={row.last_step} /> : "Not started",
  },
  {
    head: "Code read for it",
    width: 130,
    wide: true,
    cell: (row) => {
      const files = (row.files?.length ?? 0) + (row.more_files ?? 0);
      return files ? plural(files, "file") : "None";
    },
  },
  {
    head: "Probes left",
    width: 94,
    cell: (row) => `${row.probes_left} of ${row.probe_budget}`,
  },
  {
    head: "Worked on by",
    width: 124,
    cell: (row) => <small title={workers(row)}>{workers(row)}</small>,
  },
];

export function Hypotheses({
  campaignId,
  map,
  tick,
  address,
}: {
  campaignId: string;
  map: CodeMap | null;
  tick: number;
  address: Address;
}) {
  const { query, change } = address;
  const show = query.get("show") ?? "open";
  const owner = query.get("owner") ?? "";
  const area = query.get("area") ?? "";
  const before = query.get("before");
  const from = Number(query.get("from")) || 0;
  const item = query.get("item");
  const ask = new URLSearchParams({ limit: String(PAGE) });
  if (show !== "all") ask.set("status", show);
  if (owner) ask.set("owner", owner);
  if (area) {
    ask.set("source", area.split(":")[0]);
    ask.set("area", area.slice(area.indexOf(":") + 1));
  }
  if (before) ask.set("before", before);
  const { value, error, refresh } = useWorkspaceData<HypothesisPage>(
    `${CAMPAIGN_API}/${campaignId}/hypotheses?${ask}`,
  );
  useEffect(() => {
    if (tick) refresh();
  }, [tick]);
  const states = value?.states ?? { open: 0, testing: 0, decided: 0 };
  const undecided = states.open + states.testing;
  const count: Record<string, number> = {
    open: undecided,
    tested: states.decided,
    all: undecided + states.decided,
  };
  const sources = map?.sources ?? [];
  const areas = sources.flatMap((source) =>
    source.areas
      .filter((one) => one.opened && one.area !== "./")
      .map((one) => ({
        value: `${source.name}:${one.area}`,
        label:
          (sources.length > 1 ? `${source.name}: ` : "") + shortArea(one.area),
      })),
  );
  const counted = (id: string) => (value ? count[id] : undefined);
  return (
    <Pair
      address={address}
      list={
        <Window
          id="list"
          address={address}
          title="Hypotheses"
          count={value && count[show]}
          bar={
            <>
              <Tabs
                label="State"
                value={show}
                onChange={(id) => change({ ...START, show: id }, true)}
                tabs={[
                  { id: "open", label: "Undecided", count: counted("open") },
                  { id: "tested", label: "Decided", count: counted("tested") },
                  { id: "all", label: "All", count: counted("all") },
                ]}
              />
              <span className="camp-gap" />
              <Select
                label="Who"
                any="Anyone"
                value={owner}
                onChange={(id) => change({ ...START, owner: id }, true)}
                options={(value?.owners ?? (owner ? [owner] : [])).map(
                  (name) => ({ value: name, label: name }),
                )}
              />
              <Select
                label="Code area"
                any="Any code area"
                value={area}
                onChange={(id) => change({ ...START, area: id }, true)}
                options={areas}
              />
            </>
          }
          foot={
            value && (
              <Pages
                first={from + 1}
                shown={value.hypotheses.length}
                total={count[show]}
                onNewest={() => change({ before: null, from: null })}
                onOlder={
                  value.next_before
                    ? () =>
                        change({
                          before: value.next_before,
                          from: from + PAGE,
                        })
                    : null
                }
              />
            )
          }
        >
          {error && !value ? (
            <ErrorState message={error} refresh={refresh} />
          ) : !value ? (
            <Loading />
          ) : value.hypotheses.length ? (
            <List
              head="Claim"
              name={(row) => String(row.contract.invariant ?? row.id)}
              under={(row) =>
                `${row.id}, ${row.last_step ? day(row.last_step.at) : "not started"}`
              }
              columns={HYPOTHESES}
              rows={value.hypotheses}
              keyOf={(row) => row.id}
              chosen={item}
              onOpen={(id) => change({ item: id })}
            />
          ) : owner || area ? (
            <Quiet title="No hypothesis matches these filters" />
          ) : count.all ? (
            <Quiet
              title={
                show === "open" ? "All of them are decided" : "None is decided"
              }
            />
          ) : (
            <Quiet
              title="No hypotheses yet"
              detail="Agents and operators register them from an arena."
            />
          )}
        </Window>
      }
      detail={
        item && (
          <HypothesisDetail
            key={item}
            campaignId={campaignId}
            id={item}
            tick={tick}
            address={address}
          />
        )
      }
    />
  );
}

// --- findings ------------------------------------------------------------------

const FINDINGS: Column<FindingRow>[] = [
  {
    head: "Severity",
    width: 86,
    cell: (row) => (row.severity ? capital(row.severity) : "Not rated"),
  },
  { head: "Evidence", width: 106, cell: (row) => <Evidence row={row} /> },
  {
    head: "Still needs",
    width: 330,
    wide: true,
    cell: (row) =>
      row.needs.length
        ? row.needs
            .map((name) =>
              name === "Technically verified" ? "Your verification" : name,
            )
            .join(", ")
        : (row.next ?? "Nothing"),
  },
  {
    head: "Disclosure",
    width: 96,
    cell: (row) => <small>{STATE_LABEL[row.disclosure]}</small>,
  },
];
const SEVERITIES = ["critical", "high", "medium", "low", "info"];

/** Findings of the campaign's arenas, and groups an operator added from elsewhere. */
export function findingRows(
  overview: CampaignOverview,
  summary: CampaignSummary | null,
): FindingRow[] {
  const known = new Set(overview.findings.map((row) => row.finding_id));
  const added = (summary?.findings ?? []).filter(
    (group) =>
      group.members.length &&
      !group.members.some((member) => known.has(member.finding_id)),
  );
  return [
    ...overview.findings,
    ...added.map((group) => {
      const member = group.members[0];
      return {
        finding_id: member.finding_id,
        arena_id: member.arena_id,
        research_key: group.research_key,
        title: group.title || group.research_key,
        severity: null,
        cwe: group.cwe,
        by: group.added_by,
        reported_at: group.added_at,
        verdict: member.verdict.verdict,
        verified: member.verdict.verdict === "confirmed",
        disclosure: group.disclosure.state,
        needs: [],
        next: "See its own campaign or arena",
        elsewhere: true,
      };
    }),
  ];
}

export function Findings({
  overview,
  summary,
  address,
  onChanged,
}: {
  overview: CampaignOverview;
  summary: CampaignSummary | null;
  address: Address;
  onChanged: (next?: CampaignSummary) => void;
}) {
  const { query, change } = address;
  const { drafts } = overview;
  const id = overview.campaign.campaign_id;
  const all = findingRows(overview, summary);
  const item = query.get("item");
  const severity = query.get("severity") ?? "";
  const by: Record<string, FindingRow[]> = {
    all,
    verify: all.filter((row) => !row.verified && row.verdict !== "refuted"),
    verified: all.filter((row) => row.verified),
  };
  const show = query.get("show") ?? "all";
  const rows = (by[show] ?? all).filter(
    (row) => !severity || row.severity === severity,
  );
  // A link to a finding opens the page of the list that holds it.
  const at = rows.findIndex((row) => row.finding_id === item);
  const from = query.has("from")
    ? Number(query.get("from")) || 0
    : Math.max(0, Math.floor(at / PAGE)) * PAGE;
  const shown = rows.slice(from, from + PAGE);
  const chosen = all.find((row) => row.finding_id === item);
  const draft = drafts.find((one) => one.draft_id === item);
  const unsent = show === "unsent";
  const close = () => change({ item: null, big: null });
  return (
    <Pair
      address={address}
      list={
        <Window
          id="list"
          address={address}
          title="Findings"
          count={unsent ? drafts.length : rows.length}
          aside={
            <button
              type="button"
              className="camp-link"
              onClick={() => change({ item: "add", big: null })}
            >
              Add by id
            </button>
          }
          bar={
            <>
              <Tabs
                label="State"
                value={show}
                onChange={(next) => change({ ...START, show: next }, true)}
                tabs={[
                  { id: "all", label: "All", count: all.length },
                  {
                    id: "verify",
                    label: "To verify",
                    count: by.verify.length,
                  },
                  {
                    id: "verified",
                    label: "Verified",
                    count: by.verified.length,
                  },
                  { id: "unsent", label: "Unsent", count: drafts.length },
                ]}
              />
              <span className="camp-gap" />
              {!unsent && (
                <Select
                  label="Severity"
                  any="Any severity"
                  value={severity}
                  onChange={(next) =>
                    change({ ...START, severity: next }, true)
                  }
                  options={SEVERITIES.map((name) => ({
                    value: name,
                    label: capital(name),
                  }))}
                />
              )}
            </>
          }
          foot={
            !unsent && (
              <Pages
                first={from + 1}
                shown={shown.length}
                total={rows.length}
                onNewest={() => change({ from: 0 })}
                onOlder={
                  from + PAGE < rows.length
                    ? () => change({ from: from + PAGE })
                    : null
                }
              />
            )
          }
        >
          {unsent && drafts.length ? (
            <List
              head="Report"
              name={(one) => one.title || "Untitled report"}
              under={(one) => `${one.by}, ${day(one.saved_at)}`}
              columns={[
                {
                  head: "Still needs",
                  width: 250,
                  cell: () => "A corrected report from the agent",
                },
              ]}
              rows={drafts}
              keyOf={(one) => one.draft_id}
              chosen={item}
              onOpen={(next) => change({ item: next })}
            />
          ) : unsent ? (
            <Quiet title="No unsent reports" />
          ) : shown.length ? (
            <List
              head="Finding"
              name={(row) => row.title}
              under={(row) =>
                `${row.cwe || "no CWE"}, ${row.by}, ${day(row.reported_at)}`
              }
              columns={FINDINGS}
              rows={shown}
              keyOf={(row) => row.finding_id}
              chosen={item}
              onOpen={(next) => change({ item: next, from })}
            />
          ) : (
            <Quiet
              title={
                all.length
                  ? "No finding matches these filters"
                  : "No findings yet"
              }
            />
          )}
        </Window>
      }
      detail={
        item === "add" ? (
          <Window
            id="detail"
            address={address}
            title="Add a finding by its id"
            onClose={close}
          >
            <div className="camp-detail">
              <AddFinding campaignId={id} onChanged={onChanged} />
            </div>
          </Window>
        ) : chosen ? (
          <FindingDetail
            key={chosen.finding_id}
            campaignId={id}
            row={chosen}
            group={summary?.findings.find((group) =>
              group.members.some(
                (member) => member.finding_id === chosen.finding_id,
              ),
            )}
            address={address}
            onChanged={onChanged}
          />
        ) : draft ? (
          <DraftDetail key={draft.draft_id} draft={draft} address={address} />
        ) : null
      }
    />
  );
}

// --- knowledge -----------------------------------------------------------------

const ENTRIES: Record<string, { query: string; empty: string }> = {
  claims: {
    query: "state=claim&origin=agent",
    empty: "Everything the agents wrote down is reviewed",
  },
  imported: {
    query: "state=claim&origin=import",
    empty: "No imported note waits for review",
  },
  stale: { query: "stale=true", empty: "No entry cites code that changed" },
  confirmed: { query: "state=confirmed", empty: "Nothing is confirmed yet" },
  all: { query: "", empty: "Nothing is written down yet" },
};

const KNOWLEDGE: Column<KnowledgeEntry>[] = [
  { head: "Kind", width: 88, cell: (row) => KIND[row.kind] },
  {
    head: "From",
    width: 240,
    wide: true,
    cell: (row) => row.source_file ?? "Written here",
  },
  {
    head: "Written by",
    width: 124,
    cell: (row) => <small title={row.by}>{row.by}</small>,
  },
];

export function Knowledge({
  overview,
  address,
  onChanged,
}: {
  overview: CampaignOverview;
  address: Address;
  onChanged: () => void;
}) {
  const { query, change } = address;
  const id = overview.campaign.campaign_id;
  const asked = query.get("show") ?? "claims";
  const show = ENTRIES[asked] ? asked : "claims";
  const kind = query.get("kind") ?? "";
  const words = query.get("q") ?? "";
  const from = Number(query.get("from")) || 0;
  const item = query.get("item");
  const [typed, setTyped] = useState(words);
  useEffect(() => setTyped(words), [words]);
  useEffect(() => {
    if (typed.trim() === words) return;
    const timer = window.setTimeout(
      () => change({ ...START, q: typed.trim() }, true),
      350,
    );
    return () => window.clearTimeout(timer);
  }, [typed, words, change]);
  const ask = new URLSearchParams(ENTRIES[show].query);
  ask.set("kind", kind || "entry");
  if (words) ask.set("q", words);
  if (from) ask.set("offset", String(from));
  const { value, error, refresh } = useWorkspaceData<{
    total: number;
    results: KnowledgeEntry[];
    next_offset: number | null;
  }>(`${CAMPAIGN_API}/${id}/context?${ask}`);
  // "Review" from the first view starts with the first entry; and decided entries
  // leave the list, so a later page can run empty.
  useEffect(() => {
    if (!value) return;
    if (item === "first") change({ item: value.results[0]?.ref ?? null }, true);
    else if (!value.results.length && from) change({ from: null }, true);
  }, [value, item, from, change]);
  const waits = (name: string) =>
    overview.now.waiting.find((one) => one.kind === name)?.count ?? 0;
  const { claim, confirmed, stale } = overview.knowledge;
  function decided() {
    const rows = value?.results ?? [];
    const at = rows.findIndex((row) => row.ref === item);
    const next = rows[at + 1] ?? rows[at - 1];
    change({ item: next?.ref ?? null }, true);
    refresh();
    onChanged();
  }
  return (
    <Pair
      address={address}
      list={
        <Window
          id="list"
          address={address}
          title="Knowledge"
          count={value?.total}
          aside={
            <input
              type="search"
              aria-label="Search the entries"
              placeholder="Search"
              maxLength={300}
              value={typed}
              onChange={(event) => setTyped(event.target.value)}
            />
          }
          bar={
            <>
              <Tabs
                label="State"
                value={show}
                onChange={(next) => change({ ...START, show: next }, true)}
                tabs={[
                  {
                    id: "claims",
                    label: "Agents’ claims",
                    count: waits("claims"),
                  },
                  {
                    id: "imported",
                    label: "Imported",
                    count: waits("imported"),
                  },
                  { id: "stale", label: "To recheck", count: stale },
                  { id: "confirmed", label: "Confirmed", count: confirmed },
                  { id: "all", label: "All", count: claim + confirmed },
                ]}
              />
              <span className="camp-gap" />
              <Select
                label="Kind"
                any="Any kind"
                value={kind}
                onChange={(next) => change({ ...START, kind: next }, true)}
                options={Object.entries(KIND).map(([key, label]) => ({
                  value: key,
                  label,
                }))}
              />
            </>
          }
          foot={
            value && (
              <Pages
                first={from + 1}
                shown={value.results.length}
                total={value.total}
                onNewest={() => change({ from: null })}
                onOlder={
                  value.next_offset === null
                    ? null
                    : () => change({ from: value.next_offset })
                }
              />
            )
          }
        >
          {error && !value ? (
            <ErrorState message={error} refresh={refresh} />
          ) : !value ? (
            <Loading />
          ) : value.results.length ? (
            <List
              head="Entry"
              name={(row) => row.title}
              under={(row) => (
                <>
                  {row.cites[0]?.path.split("/").pop() ??
                    row.source_heading ??
                    "cites no code"}
                  {row.stale && (
                    <span className="camp-warn"> changed since</span>
                  )}
                  , {day(row.at)}
                </>
              )}
              columns={KNOWLEDGE}
              rows={value.results}
              keyOf={(row) => row.ref}
              chosen={item}
              onOpen={(next) => change({ item: next })}
            />
          ) : (
            <Quiet
              title={
                words || kind
                  ? "No entry matches these filters"
                  : ENTRIES[claim + confirmed ? show : "all"].empty
              }
            />
          )}
        </Window>
      }
      detail={
        item && item !== "first" ? (
          <EntryDetail
            key={item}
            campaignId={id}
            id={item}
            address={address}
            onDecided={decided}
          />
        ) : null
      }
    />
  );
}

// --- code ----------------------------------------------------------------------

type AreaRow = CodeMap["sources"][number]["areas"][number] & { source: string };

export function Code({
  campaignId,
  map,
  error,
  refresh,
  address,
}: {
  campaignId: string;
  map: CodeMap | null;
  error: string;
  refresh: () => void;
  address: Address;
}) {
  const { query, change } = address;
  const page = `/console/research/campaigns/${campaignId}/code`;
  const show = query.get("show") ?? "all";
  const item = query.get("item");
  const sources = map?.sources ?? [];
  const keyOf = (row: AreaRow) => `${row.source}:${row.area}`;
  const areas: AreaRow[] = sources.flatMap((source) =>
    source.areas.map((area) => ({ ...area, source: source.name })),
  );
  const by: Record<string, AreaRow[]> = {
    all: [...areas].sort((a, b) => b.opened - a.opened),
    read: areas.filter((row) => row.opened).sort((a, b) => b.opened - a.opened),
    untouched: areas.filter((row) => !row.opened),
    stale: areas.filter((row) => row.changed_since),
  };
  const rows = by[show] ?? by.all;
  const chosen = areas.find((row) => keyOf(row) === item);
  const opened = sources.reduce((sum, source) => sum + source.opened, 0);
  const files = sources.reduce((sum, source) => sum + source.files, 0);
  return (
    <Pair
      address={address}
      list={
        <Window
          id="list"
          address={address}
          title="Code"
          count={sources
            .map((source) => `${source.name} at ${source.requested_ref}`)
            .join(", ")}
          aside={
            <a href={page}>
              {sources.length ? "Open the code" : "Pin a source"}
            </a>
          }
          bar={
            areas.length > 0 && (
              <Tabs
                label="Areas"
                value={show}
                onChange={(next) => change({ ...START, show: next }, true)}
                tabs={[
                  { id: "all", label: "All", count: areas.length },
                  { id: "read", label: "Read", count: by.read.length },
                  {
                    id: "untouched",
                    label: "Untouched",
                    count: by.untouched.length,
                  },
                  { id: "stale", label: "Stale", count: by.stale.length },
                ]}
              />
            )
          }
          foot={
            sources.length > 0 && (
              <span>
                {opened} of {files} files were opened through Nidavellir. Agents
                may also read source elsewhere.
              </span>
            )
          }
        >
          {error && !map ? (
            <ErrorState message={error} refresh={refresh} />
          ) : !map ? (
            <Loading />
          ) : !sources.length ? (
            <Quiet
              title="No source is pinned"
              detail="Pin a commit of a checkout: you and the agents then read the same code."
            />
          ) : (
            <>
              {sources
                .filter((source) => source.problem)
                .map((source) => (
                  <Quiet
                    key={source.name}
                    title={`${source.name} cannot be read`}
                    detail={source.problem ?? ""}
                  />
                ))}
              {rows.length ? (
                <List
                  head="Area"
                  name={(row) => shortArea(row.area)}
                  under={(row) =>
                    (sources.length > 1 ? `${row.source}: ` : "") + row.area
                  }
                  columns={[
                    {
                      head: "Read",
                      width: 200,
                      cell: (row) =>
                        row.opened ? (
                          <span className="camp-read">
                            <progress
                              max={row.files || 1}
                              value={row.opened}
                              aria-label={`${row.opened} of ${row.files} files opened`}
                            />
                            {row.opened} of {row.files}
                          </span>
                        ) : (
                          <small>untouched, {plural(row.files, "file")}</small>
                        ),
                    },
                    {
                      head: "Stale",
                      width: 64,
                      cell: (row) =>
                        row.changed_since ? (
                          <span className="camp-warn">{row.changed_since}</span>
                        ) : (
                          "0"
                        ),
                    },
                    {
                      head: "Last read",
                      width: 84,
                      cell: (row) => (
                        <small>{day(row.last_opened_at) || "Never"}</small>
                      ),
                    },
                  ]}
                  rows={rows}
                  keyOf={keyOf}
                  chosen={item}
                  onOpen={(next) => change({ item: next })}
                />
              ) : (
                <Quiet title="No area is like that" />
              )}
            </>
          )}
        </Window>
      }
      detail={
        chosen && (
          <AreaDetail
            key={keyOf(chosen)}
            campaignId={campaignId}
            row={chosen}
            address={address}
          />
        )
      }
    />
  );
}

function AreaDetail({
  campaignId,
  row,
  address,
}: {
  campaignId: string;
  row: AreaRow;
  address: Address;
}) {
  const { value } = useWorkspaceData<HypothesisPage>(
    `${CAMPAIGN_API}/${campaignId}/hypotheses?${new URLSearchParams({ source: row.source, area: row.area.replace(/^\.\//, ""), limit: "25" })}`,
  );
  const states = value?.states;
  const total = states ? states.open + states.testing + states.decided : 0;
  const path = row.area.replace(/^\.\//, "").replace(/\/$/, "");
  return (
    <Window
      id="detail"
      address={address}
      title="Area"
      count={shortArea(row.area)}
      onClose={() => address.change({ item: null, big: null })}
      foot={
        <a
          className="camp-button gold"
          href={`/console/research/campaigns/${campaignId}/code?${new URLSearchParams({ source: row.source, path })}`}
        >
          Open the code
        </a>
      }
    >
      <div className="camp-detail">
        <div>
          <h3>{shortArea(row.area)}</h3>
          <small>
            {row.source}: {row.area}
          </small>
        </div>
        <Facts
          facts={[
            ["Read", `${row.opened} of ${plural(row.files, "file")}`],
            [
              "Stale",
              row.changed_since
                ? `${plural(row.changed_since, "file")} changed since they were read`
                : "None",
            ],
            ["Last read", day(row.last_opened_at) || "Never"],
          ]}
        />
        {row.area !== "./" && (
          <Part title={`Hypotheses that read or cite it (${total})`}>
            {value?.hypotheses.length ? (
              <ul>
                {value.hypotheses.map((one) => (
                  <li key={one.id}>
                    <button
                      type="button"
                      className="camp-link"
                      onClick={() =>
                        address.go({
                          view: "hypotheses",
                          show: "all",
                          area: `${row.source}:${row.area}`,
                          item: one.id,
                        })
                      }
                    >
                      {String(one.contract.invariant ?? one.id)}
                    </button>
                    <small>
                      {one.id}, {one.outcome ?? one.state}
                    </small>
                  </li>
                ))}
              </ul>
            ) : (
              <small>{value ? "None" : "Loading…"}</small>
            )}
            {total > 25 && <small>{total - 25} older ones not listed</small>}
          </Part>
        )}
      </div>
    </Window>
  );
}

// --- arenas --------------------------------------------------------------------

type ArenaRow = {
  id: string;
  name: string;
  status: string;
  running?: CampaignOverview["now"]["working"][number];
  at: string | null;
};

export function Arenas({
  overview,
  summary,
  address,
  onChanged,
}: {
  overview: CampaignOverview;
  summary: CampaignSummary | null;
  address: Address;
  onChanged: () => void;
}) {
  const { query, change } = address;
  const item = query.get("item");
  const id = overview.campaign.campaign_id;
  const { working } = overview.now;
  const rows: ArenaRow[] = [
    ...working.map((arena) => ({
      id: arena.arena_id,
      name: arena.name || arena.arena_id,
      status: arena.status === "active" ? "Running" : capital(arena.status),
      running: arena,
      at: arena.expires_at,
    })),
    ...overview.ended.map((arena) => ({
      id: arena.arena_id,
      name: arena.name || arena.arena_id,
      status: capital(arena.status ?? "record removed"),
      at: arena.ended_at,
    })),
  ];
  const chosen = rows.find((row) => row.id === item);
  const when = (row: ArenaRow) =>
    !row.at
      ? "No date recorded"
      : row.running
        ? `Closes ${day(row.at)} ${clock(row.at)}`
        : `Ended ${day(row.at)}`;
  const joined = summary?.arenas.find((one) => one.arena_id === item);
  return (
    <Pair
      address={address}
      list={
        <Window
          id="list"
          address={address}
          title="Arenas"
          count={`${working.length} running, ${overview.ended.length} ended`}
          aside={
            <button
              type="button"
              className="camp-link"
              onClick={() => change({ item: "add", big: null })}
            >
              Add an arena
            </button>
          }
        >
          {rows.length ? (
            <List
              head="Arena"
              name={(row) => row.name}
              under={(row) => row.id}
              columns={[
                {
                  head: "State",
                  width: 110,
                  cell: (row) => (
                    <span className={row.running ? "camp-ok" : ""}>
                      {row.status}
                    </span>
                  ),
                },
                { head: "When", width: 170, cell: when },
                {
                  head: "Agents",
                  width: 76,
                  cell: (row) => row.running?.agents.length ?? "None",
                },
              ]}
              rows={rows}
              keyOf={(row) => row.id}
              chosen={item}
              onOpen={(next) => change({ item: next })}
            />
          ) : (
            <Quiet
              title="No arena yet"
              detail="Launch one in this campaign, or add an arena that already holds research."
            />
          )}
        </Window>
      }
      detail={
        item === "add" ? (
          <Window
            id="detail"
            address={address}
            title="Add an arena"
            onClose={() => change({ item: null, big: null })}
          >
            <div className="camp-detail">
              <JoinArena campaignId={id} onChanged={onChanged} />
            </div>
          </Window>
        ) : chosen ? (
          <Window
            id="detail"
            address={address}
            title="Arena"
            count={chosen.status}
            onClose={() => change({ item: null, big: null })}
            foot={
              <a className="camp-button gold" href={arenaHref(chosen.id)}>
                Open the arena
              </a>
            }
          >
            <div className="camp-detail">
              <div>
                <h3>{chosen.name}</h3>
                <small>{chosen.id}</small>
              </div>
              <Facts
                facts={[
                  ["State", chosen.status],
                  ["When", when(chosen)],
                  ["Scenario", joined?.scenario],
                  [
                    "Joined",
                    joined &&
                      `${day(joined.joined_at)}, by ${joined.joined_by}`,
                  ],
                ]}
              />
              {chosen.running && (
                <Part title={`Agents (${chosen.running.agents.length})`}>
                  {chosen.running.agents.length ? (
                    <ul className="camp-steps">
                      {chosen.running.agents.map((agent) => (
                        <li key={agent.name}>
                          <span>{agent.name}</span>
                          <small>
                            {agent.paused
                              ? "Paused by you"
                              : agent.last_step
                                ? `Last step ${day(agent.last_step.at)}`
                                : "No step yet"}
                          </small>
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <small>Open the arena and grant an agent access.</small>
                  )}
                </Part>
              )}
            </div>
          </Window>
        ) : null
      }
    />
  );
}
