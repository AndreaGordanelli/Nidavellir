"""Chat messages for an operator who is not watching the console. Off by default.

Set ``NIDAVELLIR_NOTIFY_WEBHOOK_URL`` to an incoming webhook of Slack or Discord. A
message then says that an agent asked a question, that an agent reported a finding, or
that an arena is about to end. It leaves the stack, so it names the arena and nothing
that was asked or found; the text stays in the console.

The write that caused a message never waits for it or fails with it. Messages of one
kind about one arena are collected for ``GATHER_SECONDS`` and sent as one with a count.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta
from urllib.parse import quote, urlsplit

import requests
from sqlalchemy import select

import netguard
from models import BudgetAccount, BudgetGate, Deployment, EvalTrial
from states import LabStatus

logger = logging.getLogger(__name__)

# The body each service expects. No other host is accepted: the URL is where data goes.
_SLACK = ("hooks.slack.com", "hooks.slack-gov.com")
_DISCORD = ("discord.com", "discordapp.com")
GATHER_SECONDS = 15
_COUNT_KEPT_SECONDS = 3600
TIMEOUT_SECONDS = 10
_TEXT = {
    "question": ("An agent asked a question", "Agents asked {count} questions"),
    "finding": ("An agent reported a finding", "Agents reported {count} findings"),
}


class NotificationError(RuntimeError):
    """A message was not delivered. The text never contains the webhook URL."""

    def __init__(self, message: str, *, retry: bool = False, after: int | None = None):
        super().__init__(message)
        self.retry, self.after = retry, after


def webhook() -> str | None:
    """The configured URL, or None when notifications are off."""
    url = os.getenv("NIDAVELLIR_NOTIFY_WEBHOOK_URL", "").strip()
    if not url:
        return None
    problem = _problem(url)
    if problem:
        logger.warning("notifications are off: NIDAVELLIR_NOTIFY_WEBHOOK_URL %s", problem)
        return None
    return url


def _problem(url: str) -> str | None:
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return "is not a URL"
    if parts.scheme != "https" or port not in (None, 443) or parts.username is not None:
        return "must be a plain https:// URL"
    if not ((host in _SLACK and parts.path.startswith("/services/"))
            or (host in _DISCORD and parts.path.startswith("/api/webhooks/"))):
        return "is not an incoming webhook of Slack or Discord"
    return None


def expiry_minutes() -> int:
    """How long before an arena ends the operator hears about it. 0 is never."""
    try:
        return max(0, int(os.getenv("NIDAVELLIR_NOTIFY_EXPIRY_MINUTES", "30")))
    except ValueError:
        return 30


def kind_of(event_type: str, payload: str | None) -> str | None:
    """What an audit event is worth a message for, if anything. Only an agent's acts
    count: the operator knows what they did."""
    if event_type not in ("direction_sent", "finding"):
        return None
    data = json.loads(payload) if payload else {}
    if event_type == "finding":
        return None if data.get("manual") else "finding"
    return "question" if data.get("author_kind") == "agent" else None


def _redis():
    import streams  # noqa: PLC0415 - streams calls this module

    return streams._redis()


def announce(pending: list[tuple[str, str]]) -> None:
    """Queue a message per (arena, kind) after a commit. Never raises."""
    if not pending or webhook() is None:
        return
    try:
        client = _redis()
        if client is None:
            return
        for arena_id, kind in pending:
            key = f"nv:notify:{arena_id}:{kind}"
            count = client.incr(key)
            client.expire(key, _COUNT_KEPT_SECONDS)
            if count == 1:  # later ones are counted into this message
                _enqueue(arena_id, kind, countdown=GATHER_SECONDS)
    except Exception:  # noqa: BLE001 - the write has happened; only the message is lost
        logger.warning("notification not queued", exc_info=True)


def _enqueue(arena_id: str, kind: str, **options) -> None:
    from tasks import send_notification  # noqa: PLC0415

    send_notification.apply_async((arena_id, kind), retry=False, **options)


def warn_expiring(db, now: datetime) -> int:
    """Queue one message per arena that ends soon: when its lease expires or when its
    time budget does, whichever is first. An extended arena is announced again."""
    minutes = expiry_minutes()
    if not minutes or webhook() is None or (client := _redis()) is None:
        return 0
    with db._session() as session:
        rows = session.execute(
            select(Deployment.id, Deployment.expires_at, BudgetAccount.deadline)
            .outerjoin(BudgetGate, (BudgetGate.scope == Deployment.id)
                       & (BudgetGate.state == "open"))
            .outerjoin(BudgetAccount, BudgetAccount.arena_id == BudgetGate.account_scope)
            .where(Deployment.status == LabStatus.ACTIVE.value)).all()
    queued = 0
    for arena_id, expires_at, deadline in rows:
        ends_at = min((at for at in (expires_at, deadline) if at is not None), default=None)
        if ends_at is None or not now < ends_at <= now + timedelta(minutes=minutes):
            continue
        # Long enough to outlast the window, so a warning is sent once.
        if client.set(f"nv:notify:ends:{arena_id}:{ends_at.isoformat()}", 1, nx=True,
                      ex=minutes * 60 + 3600):
            _enqueue(arena_id, "expiring")
            queued += 1
    return queued


def take_count(arena_id: str, kind: str) -> int:
    client = _redis()
    if client is None:
        return 1
    key = f"nv:notify:{arena_id}:{kind}"
    count, _ = client.pipeline(transaction=True).get(key).delete(key).execute()
    return max(1, int(count or 1))


def wanted(db, arena_id: str) -> bool:
    """An evaluation runs unattended by design, and its trials would flood the channel."""
    with db._session() as session:
        return session.scalar(select(EvalTrial.id).where(
            EvalTrial.arena_id == arena_id).limit(1)) is None


def compose(arena_id: str, kind: str, count: int) -> str:
    if kind == "expiring":
        text = f"Arena {arena_id} ends in less than {expiry_minutes()} minutes"
    else:
        one, many = _TEXT[kind]
        text = (one if count == 1 else many.format(count=count)) + f" in arena {arena_id}"
    base = os.getenv("NIDAVELLIR_CONSOLE_URL", "").strip().rstrip("/")
    if base.startswith(("https://", "http://")):
        return f"{text}: {base}/console/arena/{quote(arena_id, safe='')}"
    return text + "."


def deliver(url: str, text: str) -> None:
    """Send one message, or raise ``NotificationError``."""
    body = ({"text": text} if urlsplit(url).hostname in _SLACK
            else {"content": text, "allowed_mentions": {"parse": []}})
    failure = None
    try:
        with netguard.public_session() as session:
            response = session.post(url, json=body, timeout=TIMEOUT_SECONDS,
                                    allow_redirects=False)
    except (requests.RequestException, netguard.UnsafeHostError) as exc:
        # The exception's text holds the URL, and whoever has the URL can post.
        failure = type(exc).__name__
    if failure:
        raise NotificationError(f"the chat service was not reached ({failure})", retry=True)
    if response.ok and not response.is_redirect:
        return
    after = response.headers.get("Retry-After", "")
    raise NotificationError(
        f"the chat service answered {response.status_code}",
        retry=response.status_code == 429 or response.status_code >= 500,
        after=min(int(after), 600) if after.isdigit() else None)


def main() -> int:
    """``python -m notifications`` sends a test message."""
    url = os.getenv("NIDAVELLIR_NOTIFY_WEBHOOK_URL", "").strip()
    problem = _problem(url) if url else "is not set"
    if problem:
        print(f"NIDAVELLIR_NOTIFY_WEBHOOK_URL {problem}")
        return 1
    try:
        deliver(url, "Test message from Nidavellir: notifications work.")
    except NotificationError as exc:
        print(f"Not delivered: {exc}")
        return 1
    print("Delivered.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
