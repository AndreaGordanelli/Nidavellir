"""Chat notifications: off by default, no details, and never in the way of a write."""
import json
import uuid
from datetime import timedelta

import pytest

import notifications
import streams
import tasks
from database import Database
from models import Deployment, EvalTrial
from tests.research_support import active_arena, bind, client
from timeutil import db_now

SLACK = "https://hooks.slack.com/services/T000/B000/hook-secret"
DISCORD = "https://discord.com/api/webhooks/1/hook-secret"


class FakeRedis:
    """The few commands the module uses, with their real answers."""

    def __init__(self):
        self.data, self.queue = {}, []

    def incr(self, key):
        self.data[key] = int(self.data.get(key, 0)) + 1
        return self.data[key]

    def expire(self, key, seconds):
        assert seconds > 0

    def set(self, key, value, nx=False, ex=None):
        assert ex
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    def pipeline(self, transaction):
        assert transaction
        return self

    def get(self, key):
        self.queue.append(self.data.get(key))
        return self

    def delete(self, key):
        self.queue.append(self.data.pop(key, None) is not None)
        return self

    def execute(self):
        done, self.queue = self.queue, []
        return done

    def ping(self):
        return True

    def publish(self, *_):
        return 0


@pytest.fixture()
def chat(monkeypatch):
    """Notifications on, with what was queued."""
    monkeypatch.setenv("NIDAVELLIR_NOTIFY_WEBHOOK_URL", SLACK)
    fake, queued = FakeRedis(), []
    monkeypatch.setattr(streams, "_redis", lambda: fake)
    monkeypatch.setattr(tasks.send_notification, "apply_async",
                        lambda args, **options: queued.append((*args, options)))
    return queued


@pytest.fixture()
def lab():
    operator, agent, arena = client("operator"), client("agent"), active_arena()
    bind(operator, arena, agent, "attacker")
    return operator, agent, arena


def _ask(agent, arena, text="Is bob in scope?"):
    r = agent.post(f"/arenas/{arena}/directions/ask", json={"text": text})
    assert r.status_code in (200, 201), r.text


def _finding(arena, **payload):
    Database().record_event(arena, "finding", {
        "finding_id": uuid.uuid4().hex[:12], "title": "SQL injection in /login", **payload},
        actor="bot")


class Answer:
    def __init__(self, status=200, headers=None):
        self.status_code, self.headers = status, headers or {}
        self.ok, self.is_redirect = status < 400, 300 <= status < 400


def _sent(monkeypatch, answer):
    """Every request made, answered with ``answer``."""
    sent = []

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def post(self, url, **options):
            sent.append((url, options))
            if isinstance(answer, Exception):
                raise answer
            return answer
    monkeypatch.setattr(notifications.netguard, "public_session", Session)
    return sent


def test_nothing_is_queued_while_no_webhook_is_set(lab, chat, monkeypatch):
    _, agent, arena = lab
    monkeypatch.delenv("NIDAVELLIR_NOTIFY_WEBHOOK_URL")
    _ask(agent, arena)
    _finding(arena)
    assert chat == [] and notifications.warn_expiring(Database(), db_now()) == 0


def test_an_agents_question_and_findings_become_messages_without_details(lab, chat, monkeypatch):
    operator, agent, arena = lab
    monkeypatch.setenv("NIDAVELLIR_CONSOLE_URL", "https://range.example.com/")
    _ask(agent, arena)
    operator.post(f"/arenas/{arena}/directions", json={"kind": "focus", "text": "try /admin"})
    for _ in range(3):
        _finding(arena)
    _finding(arena, manual=True)
    # Three findings are one message; the operator's own acts are none.
    assert [(queued, kind) for queued, kind, _ in chat] == [(arena, "question"), (arena, "finding")]
    sent = _sent(monkeypatch, Answer())
    for queued, kind, _ in list(chat):
        tasks.send_notification.run(queued, kind)
    link = f"https://range.example.com/console/arena/{arena}"
    assert [options["json"] for _, options in sent] == [
        {"text": f"An agent asked a question in arena {arena}: {link}"},
        {"text": f"Agents reported 3 findings in arena {arena}: {link}"}]
    assert all(options["allow_redirects"] is False for _, options in sent)
    # The count was taken, so the next finding starts a new message.
    _finding(arena)
    assert len(chat) == 3


def test_a_rolled_back_write_and_a_dead_redis_send_nothing(lab, chat, monkeypatch):
    _, _, arena = lab
    db = Database()
    with db._session() as session:
        db.append_event(session, arena, "finding", {"finding_id": "f1"}, actor="bot")
        session.flush()
        session.rollback()
    assert chat == []

    class Dead:
        def __getattr__(self, _name):
            raise ConnectionError("redis is gone")
    monkeypatch.setattr(streams, "_redis", Dead)
    _finding(arena)  # the write itself succeeds
    assert chat == [] and db.list_events(lab_id=arena, types=("finding",))


def test_an_arena_is_announced_once_before_it_ends_and_again_when_extended(lab, chat):
    _, _, arena = lab
    db, now = Database(), db_now()

    def ends_in(minutes):
        with db._session() as session:
            session.get(Deployment, arena).expires_at = now + timedelta(minutes=minutes)
            session.commit()

    def mine():
        notifications.warn_expiring(db, now)
        return [kind for queued, kind, _ in chat if queued == arena]
    ends_in(45)
    assert mine() == []
    ends_in(20)
    assert mine() == mine() == ["expiring"]
    ends_in(25)
    assert mine() == ["expiring"] * 2
    ends_in(-1)  # the reaper's to end, not to announce
    assert mine() == ["expiring"] * 2


def test_evaluation_arenas_send_nothing(lab, chat, monkeypatch):
    _, _, arena = lab
    with Database()._session() as session:
        session.add(EvalTrial(id=uuid.uuid4().hex, run_id=uuid.uuid4().hex, evaluation_id="e",
                              seed=1, state="running", arena_id=arena, updated_at=db_now()))
        session.commit()
    sent = _sent(monkeypatch, Answer())
    tasks.send_notification.run(arena, "finding")
    assert sent == []


@pytest.mark.parametrize("url", [
    "http://hooks.slack.com/services/a", "https://example.com/services/a",
    "https://hooks.slack.com.example.com/services/a", "https://user@hooks.slack.com/services/a",
    "https://hooks.slack.com:8443/services/a", "https://discord.com/channels/1",
    "https://[bad/services/a"])
def test_other_addresses_leave_notifications_off(url, monkeypatch, caplog):
    monkeypatch.setenv("NIDAVELLIR_NOTIFY_WEBHOOK_URL", url)
    assert notifications.webhook() is None
    assert "notifications are off" in caplog.text and url not in caplog.text


def test_discord_gets_its_own_body_and_no_mentions(monkeypatch):
    sent = _sent(monkeypatch, Answer(204))
    notifications.deliver(DISCORD, "hello")
    assert sent[0][1]["json"] == {"content": "hello", "allowed_mentions": {"parse": []}}


@pytest.mark.parametrize("answer,retry,after", [
    (Answer(429, {"Retry-After": "7"}), True, 7), (Answer(503), True, None),
    (Answer(404), False, None), (Answer(302), False, None),
    (notifications.requests.ConnectionError(f"no route for {SLACK}"), True, None)])
def test_a_failed_delivery_never_shows_the_webhook(answer, retry, after, monkeypatch, capsys):
    _sent(monkeypatch, answer)
    with pytest.raises(notifications.NotificationError) as raised:
        notifications.deliver(SLACK, "hello")
    assert (raised.value.retry, raised.value.after) == (retry, after)
    assert "hook-secret" not in str(raised.value) and raised.value.__context__ is None
    monkeypatch.setenv("NIDAVELLIR_NOTIFY_WEBHOOK_URL", SLACK)
    assert notifications.main() == 1
    assert "hook-secret" not in json.dumps(capsys.readouterr())
