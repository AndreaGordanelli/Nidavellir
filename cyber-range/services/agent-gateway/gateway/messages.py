"""RE-06: operator messages reach an agent with the result of its next tool call.

The agent does not poll and is not restarted: after each call that names an arena,
the gateway asks the orchestrator what waits for this agent and adds it to the
answer under ``operator_messages``. Only the orchestrator's message queue is read
here, and only operators write to it, so nothing a target returns can appear there.
"""
from __future__ import annotations

import functools
import json
import logging

logger = logging.getLogger(__name__)

KEY = "operator_messages"
# A session that begins with one of these has no memory of earlier messages, so it
# gets every one that is still open.
STARTS_SESSION = frozenset({"announce_agent", "digest", "context_resume"})


class ToolFailed(Exception):
    """A tool's own error, with the operator's messages after it."""


def _waiting(ctx_factory, arena_id: str, tool: str) -> list[dict]:
    try:
        ctx = ctx_factory()
        answer = ctx.client.deliver_messages(ctx.session.api_key, arena_id,
                                             tool in STARTS_SESSION)
        messages = answer.get("messages") if isinstance(answer, dict) else None
        return messages if isinstance(messages, list) else []
    except Exception as exc:  # noqa: BLE001 - messages must never break a tool call
        logger.warning("operator messages unavailable after %s: %s", tool, type(exc).__name__)
        return []


def delivered(fn, ctx_factory):
    """Wrap one MCP tool so its answer carries the operator's waiting messages."""
    @functools.wraps(fn)
    def inner(*args, **kwargs):
        arena_id = kwargs.get("arena_id")
        named = isinstance(arena_id, str) and arena_id
        try:
            result = fn(*args, **kwargs)
        except Exception as exc:
            messages = _waiting(ctx_factory, arena_id, fn.__name__) if named else []
            if not messages:
                raise
            raise ToolFailed(f"{exc}\n\n{KEY}: {json.dumps(messages, ensure_ascii=False)}"
                             ) from exc
        if named and isinstance(result, dict):
            messages = _waiting(ctx_factory, arena_id, fn.__name__)
            if messages:
                return {**result, KEY: messages}
        return result
    return inner
