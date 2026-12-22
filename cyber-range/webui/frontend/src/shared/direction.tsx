// RE-06: direct the agents from any page. The drawer knows the page it was opened
// from, so the operator never copies an arena, hypothesis or operation id.
import { useEffect, useRef, useState } from "react";
import type React from "react";
import { getJson, postJson } from "../api";
import { Icon } from "../shell/icons";
import type {
  CampaignListItem,
  DirectionKind,
  DirectionMessage,
  DirectionState,
  DirectionThread,
  HypothesisPage,
  ResearchStep,
} from "../types";
import { ago, type Board } from "./board";
import { selectedHypothesis } from "./selection";
import "./direction.css";

export const DIRECT_EVENT = "nv:direct";
export type DirectionRequest = {
  arena?: string;
  kind?: DirectionKind;
  hypothesis?: string | null;
  /** The agent's question to answer. */
  answer?: number;
  /** The operation the message is about: "send to agent" on a ledger row. */
  step?: ResearchStep;
};

export function openDirection(detail: DirectionRequest) {
  window.dispatchEvent(new CustomEvent(DIRECT_EVENT, { detail }));
}

const KINDS: { id: DirectionKind; label: string; hint: string }[] = [
  {
    id: "focus",
    label: "Focus",
    hint: "What to work on first. A new focus replaces the current one.",
  },
  {
    id: "constraint",
    label: "Constraint",
    hint: "Applies until you withdraw it, also to agents that join later.",
  },
  {
    id: "question",
    label: "Question",
    hint: "The agent answers here and keeps working meanwhile.",
  },
  {
    id: "stop_hypothesis",
    label: "Stop hypothesis",
    hint: "Takes effect at once: its probes are refused and it closes as inconclusive.",
  },
];
const KIND_LABEL: Record<DirectionKind, string> = {
  focus: "Focus",
  constraint: "Constraint",
  question: "Question",
  stop_hypothesis: "Stop hypothesis",
  answer: "Answer",
};
const STATES: DirectionState[] = ["sent", "delivered", "acknowledged", "done"];

type Place = { api: string; label: string; arena?: string };

function pageScope(): { arena?: string; campaign?: string } {
  const [, , area, id, sub] = window.location.pathname.split("/");
  if (area === "arena" && id) return { arena: decodeURIComponent(id) };
  if (area === "research" && id === "campaigns" && sub)
    return { campaign: sub };
  return {};
}

const arenaPlace = (id: string, name?: string): Place => ({
  api: `/api/console/arenas/${encodeURIComponent(id)}`,
  label: name || id,
  arena: id,
});
const campaignPlace = (id: string, name?: string): Place => ({
  api: `/api/console/research/campaigns/${id}`,
  label: name || "this campaign",
});

export function DirectionDrawer({
  board,
  request,
  now,
  onClose,
}: {
  board: Board | null;
  request: DirectionRequest;
  now: number;
  onClose: () => void;
}) {
  const panel = useRef<HTMLElement>(null);
  const text = useRef<HTMLTextAreaElement>(null);
  const here = pageScope();
  const named = request.arena || here.arena;
  const [campaigns, setCampaigns] = useState<CampaignListItem[]>([]);
  const [place, setPlace] = useState<Place | null>(() =>
    named
      ? arenaPlace(named)
      : here.campaign
        ? campaignPlace(here.campaign)
        : null,
  );
  const [thread, setThread] = useState<DirectionThread | null>(null);
  const [hypotheses, setHypotheses] = useState<string[]>([]);
  const [kind, setKind] = useState<DirectionKind>(request.kind || "focus");
  const [hypothesis, setHypothesis] = useState(request.hypothesis || "");
  const [agent, setAgent] = useState("");
  const [arenaOnly, setArenaOnly] = useState(false);
  const [body, setBody] = useState("");
  const [answering, setAnswering] = useState<DirectionMessage | null>(null);
  const [step, setStep] = useState(request.step);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [tick, setTick] = useState(0);

  useEffect(() => text.current?.focus(), [place]);
  useEffect(() => {
    getJson<{ campaigns: CampaignListItem[] }>(
      "/api/console/research/campaigns?limit=100",
    )
      .then((page) => setCampaigns(page.campaigns))
      .catch(() => setCampaigns([]));
  }, []);
  // The board is pushed after platform activity; the timer covers a quiet stream.
  useEffect(() => {
    const timer = window.setInterval(() => setTick((n) => n + 1), 5000);
    return () => window.clearInterval(timer);
  }, []);
  const api = place?.api;
  useEffect(() => {
    if (!api) return;
    const controller = new AbortController();
    getJson<DirectionThread>(`${api}/directions`, controller.signal)
      .then(setThread)
      .catch((reason: unknown) => {
        if (!controller.signal.aborted)
          setError(
            reason instanceof Error ? reason.message : "Messages unavailable",
          );
      });
    return () => controller.abort();
  }, [api, tick, board?.observed_at]);
  useEffect(() => {
    setThread(null);
    setHypotheses([]);
    if (!api) return;
    const controller = new AbortController();
    getJson<HypothesisPage>(`${api}/hypotheses?status=open`, controller.signal)
      .then((page) => setHypotheses(page.hypotheses.map((item) => item.id)))
      .catch(() => undefined);
    return () => controller.abort();
  }, [api]);
  // Once per opening: the thread is fetched again every few seconds.
  const toAnswer = useRef(request.answer);
  useEffect(() => {
    const asked = thread?.messages.find((item) => item.id === toAnswer.current);
    if (!asked) return;
    toAnswer.current = undefined;
    if (asked.state !== "done") setAnswering(asked);
  }, [thread]);
  const scope = thread?.campaign_id || thread?.arena_id || "";
  useEffect(() => {
    if (scope && !request.hypothesis && !request.step)
      setHypothesis(selectedHypothesis(scope));
  }, [scope, request]);

  const arenas = (board?.arenas ?? []).filter(
    (arena) => arena.state === "active" && !arena.trial,
  );
  const inArena = arenas.find((arena) => arena.id === place?.arena);
  const agents = inArena?.agents.map((item) => item.name) ?? [];
  const shownHypotheses =
    hypothesis && !hypotheses.includes(hypothesis)
      ? [hypothesis, ...hypotheses]
      : hypotheses;

  function choose(value: string) {
    const [type, id] = [value.slice(0, 1), value.slice(2)];
    setError("");
    setAnswering(null);
    setHypothesis("");
    setAgent("");
    setPlace(
      !id
        ? null
        : type === "a"
          ? arenaPlace(id, arenas.find((item) => item.id === id)?.name)
          : campaignPlace(
              id,
              campaigns.find((item) => item.campaign_id === id)?.name,
            ),
    );
  }

  async function send(event: React.FormEvent) {
    event.preventDefault();
    if (pending || !place || !body.trim()) return;
    if (kind === "stop_hypothesis" && !answering && !hypothesis) {
      setError("Choose the hypothesis to stop.");
      return;
    }
    setPending(true);
    setError("");
    try {
      await postJson(
        `${place.api}/directions`,
        answering
          ? { kind: "answer", text: body, reply_to: answering.id }
          : {
              kind,
              text: body,
              hypothesis_id: hypothesis || null,
              step_id: step?.id ?? null,
              agent: agent || null,
              this_arena_only: arenaOnly,
            },
      );
      setBody("");
      setAnswering(null);
      setStep(undefined);
      setTick((n) => n + 1);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Not sent");
    } finally {
      setPending(false);
    }
  }

  async function withdraw(message: DirectionMessage) {
    setError("");
    try {
      await postJson(`/api/console/directions/${message.id}/close`, {});
      setTick((n) => n + 1);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Not withdrawn");
    }
  }

  const selected = place
    ? place.arena
      ? `a:${place.arena}`
      : `c:${place.api.split("/").pop()}`
    : "";
  return (
    <aside
      ref={panel}
      className="shell-drawer direction"
      role="dialog"
      aria-modal="true"
      aria-labelledby="direction-title"
    >
      <div className="drawer-head">
        <div>
          <div className="label">Direction</div>
          <h2 id="direction-title">Direct the agents</h2>
        </div>
        <button
          type="button"
          className="icon-button"
          aria-label="Close"
          onClick={onClose}
        >
          <Icon name="x" />
        </button>
      </div>
      <form className="direction-form" onSubmit={(event) => void send(event)}>
        <label>
          To
          <select
            value={selected}
            onChange={(event) => choose(event.target.value)}
          >
            <option value="">Choose a campaign or an arena</option>
            {campaigns.length > 0 && (
              <optgroup label="Campaigns">
                {campaigns.map((item) => (
                  <option
                    key={item.campaign_id}
                    value={`c:${item.campaign_id}`}
                  >
                    {item.name}
                  </option>
                ))}
              </optgroup>
            )}
            <optgroup label="Active arenas">
              {place?.arena && !inArena && (
                <option value={`a:${place.arena}`}>{place.label}</option>
              )}
              {arenas.map((item) => (
                <option key={item.id} value={`a:${item.id}`}>
                  {item.name}
                </option>
              ))}
            </optgroup>
          </select>
        </label>
        {answering ? (
          <p className="direction-about">
            <span>
              Answering <b>{answering.author}</b>: {answering.text}
            </span>
            <button
              type="button"
              className="icon-button"
              aria-label="Do not answer"
              onClick={() => setAnswering(null)}
            >
              <Icon name="x" size={13} />
            </button>
          </p>
        ) : (
          <>
            <div
              className="direction-kinds"
              role="radiogroup"
              aria-label="Kind of message"
            >
              {KINDS.map((item) => (
                <label key={item.id} className={kind === item.id ? "on" : ""}>
                  <input
                    type="radio"
                    name="kind"
                    value={item.id}
                    checked={kind === item.id}
                    onChange={() => setKind(item.id)}
                  />
                  {item.label}
                </label>
              ))}
            </div>
            <p className="direction-hint">
              {KINDS.find((item) => item.id === kind)?.hint}
            </p>
            {step && (
              <p className="direction-about">
                <span>
                  About{" "}
                  <code>
                    {step.method} {step.target}
                  </code>{" "}
                  {step.status ? `→ ${step.status}` : step.result}, by{" "}
                  {step.actor}
                </span>
                <button
                  type="button"
                  className="icon-button"
                  aria-label="Do not attach this operation"
                  onClick={() => setStep(undefined)}
                >
                  <Icon name="x" size={13} />
                </button>
              </p>
            )}
            <div className="direction-row">
              <label>
                Hypothesis
                <select
                  value={hypothesis}
                  onChange={(event) => setHypothesis(event.target.value)}
                >
                  <option value="">None</option>
                  {shownHypotheses.map((id) => (
                    <option key={id}>{id}</option>
                  ))}
                </select>
              </label>
              {place?.arena && (
                <label>
                  Agent
                  <select
                    value={agent}
                    onChange={(event) => setAgent(event.target.value)}
                  >
                    <option value="">Every agent</option>
                    {agents.map((name) => (
                      <option key={name}>{name}</option>
                    ))}
                  </select>
                </label>
              )}
            </div>
            {place?.arena && thread?.campaign_id && (
              <label className="direction-only">
                <input
                  type="checkbox"
                  checked={arenaOnly}
                  onChange={(event) => setArenaOnly(event.target.checked)}
                />
                Only in this arena, not in the whole campaign
              </label>
            )}
          </>
        )}
        <label>
          Message
          <textarea
            ref={text}
            rows={3}
            maxLength={4000}
            value={body}
            onChange={(event) => setBody(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && (event.ctrlKey || event.metaKey))
                event.currentTarget.form?.requestSubmit();
            }}
          />
        </label>
        {error && (
          <p className="direction-error" role="alert">
            {error}
          </p>
        )}
        <div className="direction-send">
          <small>Arrives with the agent&apos;s next tool result.</small>
          <button
            type="submit"
            className="button button-gold"
            disabled={pending || !place || !body.trim()}
          >
            {pending ? "Sending…" : answering ? "Send answer" : "Send"}
          </button>
        </div>
      </form>
      <div className="drawer-body">
        {!place ? (
          <p className="drawer-empty">
            Choose who to direct to see the conversation.
          </p>
        ) : !thread ? (
          <p className="drawer-empty">Loading messages…</p>
        ) : thread.messages.length ? (
          <ol className="direction-thread" aria-label="Messages, newest first">
            {thread.messages.map((message) => (
              <Message
                key={message.id}
                message={message}
                now={now}
                onAnswer={() => {
                  setAnswering(message);
                  text.current?.focus();
                }}
                onWithdraw={() => void withdraw(message)}
              />
            ))}
          </ol>
        ) : (
          <p className="drawer-empty">No messages yet.</p>
        )}
      </div>
    </aside>
  );
}

function Message({
  message,
  now,
  onAnswer,
  onWithdraw,
}: {
  message: DirectionMessage;
  now: number;
  onAnswer: () => void;
  onWithdraw: () => void;
}) {
  const asks = message.author_kind === "agent";
  const open = message.state !== "done";
  return (
    <li className={`${asks ? "from-agent" : ""} ${open ? "" : "closed"}`}>
      <header>
        <b>{asks ? `${message.author} asks` : KIND_LABEL[message.kind]}</b>
        {message.hypothesis_id && <code>{message.hypothesis_id}</code>}
        <time>{ago(message.sent_at, now)}</time>
      </header>
      <p>{message.text}</p>
      {message.step && (
        <p className="direction-step">
          <code>
            {message.step.method} {message.step.target}
          </code>
        </p>
      )}
      {message.receipts
        .filter((item) => item.reply)
        .map((item) => (
          <blockquote key={item.agent}>
            <b>{item.agent}</b> {item.reply}
          </blockquote>
        ))}
      <footer>
        {asks ? (
          <span>{open ? "Waiting for you" : "Closed"}</span>
        ) : (
          <States message={message} />
        )}
        {open && asks && (
          <button type="button" className="link-button" onClick={onAnswer}>
            Answer
          </button>
        )}
        {open && (
          <button type="button" className="link-button" onClick={onWithdraw}>
            {asks ? "Close" : "Withdraw"}
          </button>
        )}
      </footer>
    </li>
  );
}

function States({ message }: { message: DirectionMessage }) {
  const reached = STATES.indexOf(message.state);
  const withdrawn =
    message.state === "done" &&
    !message.receipts.some((item) => item.state === "done");
  const who = message.receipts.map((item) => item.agent).join(", ");
  if (withdrawn)
    return (
      <span>
        {message.kind === "focus" ? "Replaced or withdrawn" : "Withdrawn"}
        {who && ` · had reached ${who}`}
      </span>
    );
  return (
    <span
      className="direction-states"
      aria-label={`State: ${message.state}`}
      title={who ? `Received by ${who}` : "No agent has made a call since"}
    >
      {STATES.map((state, index) => (
        <span
          key={state}
          className={
            index === reached ? "now" : index < reached ? "past" : "next"
          }
        >
          {state}
        </span>
      ))}
    </span>
  );
}
