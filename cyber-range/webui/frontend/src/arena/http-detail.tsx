// One recorded request and its answer: readable first, raw on request.
import { useState } from "react";
import type { HttpTransaction, ResearchStep } from "../types";
import { formatObserved } from "../ui";

function formatBytes(value: number) {
  return value < 1024
    ? `${value} B`
    : value < 1024 * 1024
      ? `${(value / 1024).toFixed(1)} KB`
      : `${(value / 1024 / 1024).toFixed(1)} MB`;
}

/** JSON and form bodies laid out; anything else, and a cut preview, as it is. */
export function readable(body: string): string {
  try {
    return JSON.stringify(JSON.parse(body), null, 2);
  } catch {
    return /^[\w.[\]%+-]+=[^\s<>]*$/.test(body)
      ? [...new URLSearchParams(body)]
          .map(([key, value]) => `${key} = ${value}`)
          .join("\n")
      : body;
  }
}

function Pairs({ rows }: { rows: [string, string][] }) {
  if (!rows.length) return null;
  return (
    <dl className="http-pairs">
      {rows.map(([name, value], index) => (
        <div key={`${name}${index}`}>
          <dt>{name}</dt>
          <dd>{value}</dd>
        </div>
      ))}
    </dl>
  );
}

function Body({ text, empty }: { text?: string | null; empty: string }) {
  if (!text) return <p className="tool-empty">{empty}</p>;
  return <pre tabIndex={0}>{readable(text)}</pre>;
}

export function HttpDetail({
  arenaId,
  step,
  detail,
}: {
  arenaId: string;
  step: ResearchStep;
  detail: HttpTransaction;
}) {
  const [raw, setRaw] = useState(false);
  const { request, response } = detail;
  const query = Object.entries(request.params || {});
  return (
    <div className="http-exchange">
      <Pairs
        rows={[
          [
            "Sent by",
            `${step.actor}${step.account ? `, as ${step.account}` : ""}`,
          ],
          ["When", formatObserved(step.at)],
          [
            "Hypothesis",
            step.hypothesis_id || step.hypothesis_note || "Not linked",
          ],
          ["Target", request.node],
        ]}
      />
      <div className="http-exchange-switch">
        <button
          type="button"
          className="link-button"
          aria-pressed={raw}
          onClick={() => setRaw(!raw)}
        >
          {raw ? "Readable" : "Raw"}
        </button>
        <a
          className="link-button"
          href={`/api/arenas/${encodeURIComponent(arenaId)}/http/transactions/${encodeURIComponent(detail.digest)}`}
          target="_blank"
          rel="noreferrer"
        >
          Stored record ↗
        </a>
      </div>
      {raw ? (
        <pre tabIndex={0}>{JSON.stringify({ request, response }, null, 2)}</pre>
      ) : (
        <>
          <section aria-label="Request">
            <h3>Request</h3>
            <p className="http-line">
              <b>{request.method}</b> {request.path}
              {query.length > 0 && `?${new URLSearchParams(request.params)}`}
            </p>
            <Pairs
              rows={[
                ...Object.entries(request.headers || {}),
                ...(request.withheld_headers || []).map(
                  (name) =>
                    [name, "sent; value kept on the server"] as [
                      string,
                      string,
                    ],
                ),
              ]}
            />
            {request.body && <Body text={request.body} empty="" />}
          </section>
          <section aria-label="Response">
            <h3>Response</h3>
            <p className="http-line">
              <b>{response.status}</b> {response.reason}
              <small>
                {response.body_bytes != null &&
                  ` ${formatBytes(response.body_bytes)}`}
                {step.elapsed_ms != null && ` · ${step.elapsed_ms} ms`}
              </small>
            </p>
            <Pairs rows={Object.entries(response.headers || {})} />
            <Body text={response.body} empty="The answer has no body." />
            {(detail.preview_clipped || response.truncated) && (
              <p className="tool-empty">
                {response.truncated
                  ? "The capture stopped at its size limit; the rest was not stored."
                  : "Only the start is shown. The stored record has all of it."}
              </p>
            )}
          </section>
        </>
      )}
    </div>
  );
}
