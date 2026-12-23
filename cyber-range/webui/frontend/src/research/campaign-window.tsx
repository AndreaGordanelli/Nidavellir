// RE-07: the windows of the campaign workspace. The page never scrolls; each window
// has at most one scrolling body, and the address says what is open.
import { useCallback, useEffect, useRef, useState } from "react";
import type React from "react";
import { navigate } from "../router";

type Changes = Record<string, string | number | null>;

/** The query string as state, so that a reload, a link and Back restore the place. */
export function useAddress() {
  const [search, setSearch] = useState(window.location.search);
  useEffect(() => {
    const sync = () => setSearch(window.location.search);
    window.addEventListener("popstate", sync);
    return () => window.removeEventListener("popstate", sync);
  }, []);
  /** Change some values; ``replace`` for what Back should not step through. */
  const change = useCallback((changes: Changes, replace = false) => {
    const url = new URL(window.location.href);
    for (const [name, value] of Object.entries(changes))
      if (value === null || value === "") url.searchParams.delete(name);
      else url.searchParams.set(name, String(value));
    navigate(url.href, { replace });
  }, []);
  /** Open a section afresh, with only these values. */
  const go = useCallback((values: Changes) => {
    const url = new URL(window.location.pathname, window.location.href);
    for (const [name, value] of Object.entries(values))
      if (value !== null) url.searchParams.set(name, String(value));
    navigate(url.href);
  }, []);
  return { search, query: new URLSearchParams(search), change, go };
}
export type Address = ReturnType<typeof useAddress>;

const ICON = {
  enlarge: "M9.5 2.5h4v4M6.5 13.5h-4v-4M13.5 2.5l-5 5M2.5 13.5l5-5",
  restore: "M13.5 6.5h-4v-4M2.5 9.5h4v4M9.5 6.5l4-4M6.5 9.5l-4 4",
  close: "M3.5 3.5l9 9M12.5 3.5l-9 9",
};

function IconButton({
  icon,
  label,
  onClick,
}: {
  icon: keyof typeof ICON;
  label: string;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      className="camp-icon"
      aria-label={label}
      title={label}
      onClick={onClick}
    >
      <svg viewBox="0 0 16 16" aria-hidden="true">
        <path d={ICON[icon]} />
      </svg>
    </button>
  );
}

export function Window({
  id,
  address,
  title,
  count,
  aside,
  bar,
  foot,
  notice,
  onClose,
  picked,
  children,
}: {
  /** Its name in the address while it is enlarged. */
  id: string;
  address: Address;
  title: string;
  count?: React.ReactNode;
  aside?: React.ReactNode;
  /** Filters: they stay while the body scrolls. */
  bar?: React.ReactNode;
  foot?: React.ReactNode;
  /** The result of the last action, beside the buttons that caused it. */
  notice?: React.ReactNode;
  onClose?: () => void;
  /** Whether this is the one shown where only one fits. */
  picked?: boolean;
  children: React.ReactNode;
}) {
  const big = address.query.get("big");
  return (
    <section
      className={`camp-w${picked ? " picked" : ""}`}
      aria-label={title}
      hidden={!!big && big !== id}
    >
      <header>
        <h2>{title}</h2>
        {count !== undefined && <small>{count}</small>}
        <span className="camp-gap" />
        {aside}
        <IconButton
          icon={big ? "restore" : "enlarge"}
          label={big ? "Put back" : "Enlarge"}
          onClick={() => address.change({ big: big ? null : id }, true)}
        />
        {onClose && <IconButton icon="close" label="Close" onClick={onClose} />}
      </header>
      {bar && <div className="camp-bar">{bar}</div>}
      <div className="camp-body">{children}</div>
      {notice}
      {foot && <div className="camp-foot">{foot}</div>}
    </section>
  );
}

/** A list and, beside it, what was chosen from it. */
export function Pair({
  address,
  list,
  detail,
}: {
  address: Address;
  list: React.ReactNode;
  detail: React.ReactNode;
}) {
  const one = !detail || address.query.has("big");
  return (
    <div className={`camp-pair${one ? " one" : ""}${detail ? " chosen" : ""}`}>
      {list}
      {detail}
    </div>
  );
}

export function Tabs<T extends string>({
  label,
  tabs,
  value,
  onChange,
}: {
  label: string;
  tabs: { id: T; label: string; count?: number }[];
  value: T;
  onChange: (id: T) => void;
}) {
  return (
    <div className="camp-tabs" role="group" aria-label={label}>
      {tabs.map((tab) => (
        <button
          key={tab.id}
          type="button"
          aria-pressed={value === tab.id}
          onClick={() => onChange(tab.id)}
        >
          {tab.label} {tab.count}
        </button>
      ))}
    </div>
  );
}

export function Select({
  label,
  any,
  value,
  options,
  onChange,
}: {
  label: string;
  any: string;
  value: string;
  options: { value: string; label: string }[];
  onChange: (value: string) => void;
}) {
  return (
    <select
      aria-label={label}
      value={value}
      onChange={(event) => onChange(event.target.value)}
    >
      <option value="">{any}</option>
      {options.map((item) => (
        <option key={item.value} value={item.value}>
          {item.label}
        </option>
      ))}
    </select>
  );
}

export type Column<T> = {
  head: string;
  /** Pixels; the first column takes the rest. */
  width?: number;
  /** Shown only when the list has the room, such as when it is enlarged. */
  wide?: boolean;
  cell: (row: T) => React.ReactNode;
};

/** Rows of one height. The first column names the row and opens it. */
export function List<T>({
  name,
  under,
  head,
  columns,
  rows,
  keyOf,
  chosen,
  onOpen,
}: {
  name: (row: T) => string;
  under: (row: T) => React.ReactNode;
  head: string;
  columns: Column<T>[];
  rows: T[];
  keyOf: (row: T) => string;
  chosen: string | null;
  onOpen: (key: string) => void;
}) {
  const current = useRef<HTMLTableRowElement>(null);
  const known = rows.some((row) => keyOf(row) === chosen);
  useEffect(() => {
    current.current?.scrollIntoView({ block: "nearest" });
  }, [chosen, known]);
  return (
    <table className="camp-list">
      <thead>
        <tr>
          <th scope="col">{head}</th>
          {columns.map((column) => (
            <th
              key={column.head}
              scope="col"
              className={column.wide ? "wide" : ""}
              style={{ width: column.width }}
            >
              {column.head}
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {rows.map((row) => {
          const key = keyOf(row);
          const on = key === chosen;
          return (
            <tr
              key={key}
              ref={on ? current : undefined}
              className={on ? "on" : ""}
              onClick={() => onOpen(key)}
            >
              <td>
                <button
                  type="button"
                  aria-current={on || undefined}
                  title={name(row)}
                  onClick={(event) => {
                    event.stopPropagation();
                    onOpen(key);
                  }}
                >
                  {name(row)}
                </button>
                <small>{under(row)}</small>
              </td>
              {columns.map((column) => (
                <td key={column.head} className={column.wide ? "wide" : ""}>
                  {column.cell(row)}
                </td>
              ))}
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

export function Pages({
  first,
  shown,
  total,
  onNewest,
  onOlder,
}: {
  first: number;
  shown: number;
  total: number;
  onNewest: () => void;
  onOlder: (() => void) | null;
}) {
  return (
    <div className="camp-pages">
      <button
        type="button"
        className="camp-link"
        disabled={first <= 1}
        onClick={onNewest}
      >
        ← Newest
      </button>
      <span>
        {shown ? `${first} to ${first + shown - 1} of ${total}` : "None"}
      </span>
      <button
        type="button"
        className="camp-link"
        disabled={!onOlder}
        onClick={() => onOlder?.()}
      >
        Older →
      </button>
    </div>
  );
}

export function Quiet({ title, detail }: { title: string; detail?: string }) {
  return (
    <div className="camp-quiet">
      <p>{title}</p>
      {detail && <small>{detail}</small>}
    </div>
  );
}

/** One heading of a detail, with what belongs to it. */
export function Part({
  title,
  children,
}: {
  title: string;
  children: React.ReactNode;
}) {
  return (
    <section className="camp-part">
      <h4>{title}</h4>
      {children}
    </section>
  );
}

export function Facts({ facts }: { facts: [string, React.ReactNode][] }) {
  return (
    <dl className="camp-facts">
      {facts
        .filter(([, value]) => value)
        .map(([name, value]) => (
          <div key={name}>
            <dt>{name}</dt>
            <dd>{value}</dd>
          </div>
        ))}
    </dl>
  );
}
