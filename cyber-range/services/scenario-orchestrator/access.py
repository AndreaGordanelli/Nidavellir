"""Who may act on an arena or read its research: the one place that decides.

Shared by every route module. Operators and admins manage every arena; an
``agent`` key needs a binding, checked against the ``agent_bindings`` table.
"""
from __future__ import annotations

from fastapi import HTTPException

import bindings
from auth import Principal
from database import Database


OPERATOR_ROLES = ("admin", "operator")


def require_operator(principal: Principal) -> None:
    """Reveal/score endpoints expose ground truth — agents must not reach them."""
    if principal.role not in OPERATOR_ROLES:
        raise HTTPException(
            status_code=403, detail="operator or admin role required"
        )


# --- Agent ↔ arena bindings (server-enforced key↔arena binding, D1) ----------
# An `agent` key may only DRIVE an arena (exec / report findings / configure the
# victim) it holds an active binding to, and only within the stance the binding
# grants. Operators/admins manage every arena and bypass.
# See ROADMAP §2.1 D1 + ADR-0005.


def require_binding(principal: Principal, instance_id: str, capability: str) -> dict | None:
    """Gate an agent-driven arena action. Operators/admins bypass (return None);
    an `agent` principal must hold an active binding to `instance_id` whose stance
    permits `capability`, else 403. Returns the binding so the caller can apply
    stance-specific node-scope (e.g. attacker → foothold-only exec)."""
    if principal.role in OPERATOR_ROLES:
        return None
    binding = Database().get_binding(instance_id, principal.name)
    if binding is None:
        raise HTTPException(
            status_code=403,
            detail=(
                "this agent key is not bound to this arena — an operator must grant "
                "a binding (POST /arenas/{id}/bindings) or the agent must have "
                "deployed the arena itself"
            ),
        )
    if binding.get("paused"):
        # P2-11 kill-switch / pause: reversible operator halt. 423 Locked — the
        # binding still exists (so it's distinct from a 403 revoke) but is frozen
        # until the operator resumes it.
        raise HTTPException(
            status_code=423,
            detail=(
                "this agent's binding is paused by the operator — actions are "
                "halted until it is resumed (POST /arenas/{id}/bindings/{agent}/resume)"
            ),
        )
    if not bindings.stance_permits(binding.get("stance"), capability):
        raise HTTPException(
            status_code=403,
            detail=(
                f"the bound stance {binding.get('stance')!r} may not "
                f"{capability!r} on this arena"
            ),
        )
    return binding


def require_arena_member(principal: Principal, instance_id: str) -> dict | None:
    """Gate an arena-scoped read (status, events) or the agent's own telemetry
    (FR-04). Operators/admins bypass (return None); an `agent` principal must
    hold a binding to `instance_id` in any stance, else 403. Not capability-gated
    and allowed while paused: a pause halts actions, not reads (bindings.py)."""
    if principal.role in OPERATOR_ROLES:
        return None
    binding = Database().get_binding(instance_id, principal.name)
    if binding is None:
        raise HTTPException(status_code=403, detail="agent is not bound to this arena")
    return binding
