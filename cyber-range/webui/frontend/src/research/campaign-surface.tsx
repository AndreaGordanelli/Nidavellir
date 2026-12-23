// What was tested of the target and what nobody has touched: the routes its source
// declares beside those that were requested. Files are in the Code section.
import type {
  Surface as SurfaceMap,
  SurfaceRoute,
  SurfaceState,
} from "../types";
import { ErrorState, Loading } from "../ui";
import { arenaHref, plural } from "./campaign-arenas";
import { day } from "./campaign-text";
import {
  Facts,
  List,
  Pair,
  Part,
  Quiet,
  Tabs,
  Window,
  type Address,
} from "./campaign-window";

const SHOWN = 300;
const START = { item: null, big: null };
const STATE: Record<SurfaceState, { label: string; means: string }> = {
  untouched: { label: "Untouched", means: "No request reached it." },
  requested: {
    label: "Requested only",
    means: "It was requested, but no request of it was linked to a hypothesis.",
  },
  tested: {
    label: "Tested",
    means: "At least one request of it was linked to a hypothesis.",
  },
  unclear: {
    label: "Unclear",
    means:
      "A request fits this route and another one equally well, so it is not known which it reached.",
  },
  undeclared: {
    label: "Not in the source",
    means: "It was requested, but the pinned source does not show it.",
  },
};
const verb = (row: SurfaceRoute) => row.methods.join(", ") || "Any method";
const keyOf = (row: SurfaceRoute) =>
  [row.source, row.path, row.line, verb(row), row.route].join(":");

export function Surface({
  campaignId,
  surface,
  error,
  refresh,
  address,
}: {
  campaignId: string;
  surface: SurfaceMap | null;
  error: string;
  refresh: () => void;
  address: Address;
}) {
  const { query, change, go } = address;
  if (!surface)
    return error ? (
      <ErrorState message={error} refresh={refresh} />
    ) : (
      <Loading />
    );
  const { counts, routes, sources } = surface;
  const asked = query.get("show") as SurfaceState | null;
  const show = asked && asked in STATE ? asked : "all";
  const item = query.get("item");
  const rows = show === "all" ? routes : routes.filter((r) => r.state === show);
  const chosen = routes.find((row) => keyOf(row) === item);
  const sum = (key: "files" | "opened") =>
    sources.reduce((total, source) => total + source[key], 0);
  const partial =
    !surface.requested_complete ||
    sources.some((source) => !source.complete && !source.problem);
  return (
    <Pair
      address={address}
      list={
        <Window
          id="list"
          address={address}
          title="Attack surface"
          count={plural(routes.length, "route")}
          aside={
            sources.length > 0 && (
              <button
                type="button"
                className="camp-link"
                onClick={() => go({ view: "code", show: "untouched" })}
              >
                {sum("opened")} of {plural(sum("files"), "file")} opened
              </button>
            )
          }
          bar={
            routes.length > 0 && (
              <Tabs
                label="Routes"
                value={show}
                onChange={(next) => change({ ...START, show: next }, true)}
                tabs={[
                  { id: "all" as const, label: "All", count: routes.length },
                  ...(Object.keys(STATE) as SurfaceState[])
                    .filter((id) => counts[id] || id === show)
                    .map((id) => ({
                      id,
                      label: STATE[id].label,
                      count: counts[id],
                    })),
                ]}
              />
            )
          }
          foot={
            <span>
              {partial && "The list is incomplete: there is too much to read. "}
              {rows.length > SHOWN && `The first ${SHOWN} are shown. `}
              {surface.note}
            </span>
          }
        >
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
              head="Route"
              name={(row) => row.route}
              under={(row) =>
                row.path
                  ? `${verb(row)}, ${row.path}:${row.line}`
                  : `${verb(row)}, not in the source`
              }
              columns={[
                {
                  head: "State",
                  width: 120,
                  cell: (row) => (
                    <span
                      className={
                        row.state === "tested"
                          ? "camp-ok"
                          : row.state === "untouched"
                            ? "camp-warn"
                            : undefined
                      }
                    >
                      {STATE[row.state].label}
                    </span>
                  ),
                },
                {
                  head: "Requests",
                  width: 76,
                  cell: (row) => row.requests,
                },
                {
                  head: "Last",
                  width: 84,
                  cell: (row) => <small>{day(row.last_at) || "Never"}</small>,
                },
              ]}
              rows={rows.slice(0, SHOWN)}
              keyOf={keyOf}
              chosen={item}
              onOpen={(next) => change({ item: next })}
            />
          ) : routes.length ? (
            <Quiet title="No route is like that" />
          ) : sources.length ? (
            <Quiet
              title="No route was found"
              detail="The source declares none that can be read, and none was requested."
            />
          ) : (
            <Quiet
              title="Nothing was requested yet"
              detail="Pin a source as well, to see the routes that nobody has touched."
            />
          )}
        </Window>
      }
      detail={
        chosen && (
          <RouteDetail campaignId={campaignId} row={chosen} address={address} />
        )
      }
    />
  );
}

function RouteDetail({
  campaignId,
  row,
  address,
}: {
  campaignId: string;
  row: SurfaceRoute;
  address: Address;
}) {
  const answers = Object.entries(row.answers).filter(([, count]) => count);
  return (
    <Window
      id="detail"
      address={address}
      title="Route"
      count={STATE[row.state].label}
      onClose={() => address.change({ item: null, big: null })}
      foot={
        row.source &&
        row.path && (
          <a
            className="camp-button gold"
            href={`/console/research/campaigns/${campaignId}/code?${new URLSearchParams({ source: row.source, path: row.path, line: String(row.line ?? 1) })}`}
          >
            Open the code
          </a>
        )
      }
    >
      <div className="camp-detail">
        <div>
          <h3>{row.route}</h3>
          <small>{STATE[row.state].means}</small>
        </div>
        <Facts
          facts={[
            ["Method", verb(row)],
            ["Declared at", row.path && `${row.path}:${row.line}`],
            [
              "File",
              row.path && (row.file_opened ? "Opened" : "Nobody opened it"),
            ],
            ["Requests", String(row.requests)],
            [
              "Answers",
              answers
                .map(
                  ([name, count]) =>
                    `${count} × ${name === "failed" ? "no answer" : name}`,
                )
                .join(", "),
            ],
            ["Last request", day(row.last_at)],
            [
              "Latest arena",
              row.arena_id && (
                <a href={arenaHref(row.arena_id)}>{row.arena_id}</a>
              ),
            ],
          ]}
        />
        {row.requested_as.length > 0 && row.path && (
          <Part title="Requested as">
            <ul>
              {row.requested_as.map((one) => (
                <li key={one}>
                  <code>{one}</code>
                </li>
              ))}
            </ul>
          </Part>
        )}
      </div>
    </Window>
  );
}
