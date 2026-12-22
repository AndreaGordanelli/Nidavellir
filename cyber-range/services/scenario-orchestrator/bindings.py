"""
Agent ↔ arena bindings — server-enforced key↔arena/session binding
(ROADMAP §2.1 **D1**; ADR-0005 guardrail "per-arena key↔session binding").

The orchestrator — not just the gateway — must decide whether an *agent* key may
drive a given arena, and in what stance. Without this, any valid agent key could
run commands / configure the victim / report findings on **any** arena: the
gateway's stance gate is client-side only and a direct REST call bypassed it.

A **binding** authorizes one agent principal to act on one arena. The record is
the arena's events; readers use the ``agent_bindings`` table projected from them
(ADR-0021), so no event window can hide a grant or a revoke. An
``agent_binding`` event grants, ``agent_binding_revoked`` revokes, and
``agent_binding_paused`` / ``agent_binding_resumed`` toggle a reversible halt
(the P2-11 kill-switch — a paused binding still exists but its gated actions
return 423 until resumed; a *kill* is a revoke). The orchestrator stays the
single enforcement point.

Bindings constrain the **agent** role only — operators/admins author and run
engagements and manage every arena, so they are never bound (the API bypasses the
check for them).

A binding carries a **stance** (or ``None``):
  - ``None``       — unrestricted within the arena; an operator grant that names
                     no stance. (Before FR-04 an agent that deployed an arena was
                     auto-bound this way; agents no longer deploy.)
  - stance-scoped  — an operator grant (or a ``setup/start`` configurator grant)
                     that permits only that stance's capabilities — the
                     server-side stance enforcement D1 calls for.
"""

BINDING_GRANT = "agent_binding"
BINDING_REVOKE = "agent_binding_revoked"
BINDING_PAUSE = "agent_binding_paused"      # P2-11: reversible halt (kill = revoke)
BINDING_RESUME = "agent_binding_resumed"
BINDING_EVENT_TYPES = (BINDING_GRANT, BINDING_REVOKE, BINDING_PAUSE, BINDING_RESUME)

# Stances an operator may grant. Kept in lockstep with the gateway's `Stance`
# enum, but defined here so the orchestrator does not depend on the gateway pkg.
STANCES = ("attacker", "mitm", "defender", "configurator")

# Capability classes a bound agent may exercise, and which stances permit each.
CAP_EXEC = "exec"        # run_command / report_finding (attacker)
CAP_SETUP = "setup"      # configurator setup steps (configurator)
CAP_OBSERVE = "observe"  # in-path traffic capture on a shared segment (mitm)
CAP_LIFECYCLE = "lifecycle"  # status-independent teardown of a bound arena
CAP_WORKSPACE = "workspace"  # bounded source status/diff for research evidence
CAP_FORWARD = "forward"  # declared internal TCP service from an attacker foothold
CAP_EXTEND = "extend"    # F1: move the arena time box forward (configurator only)

# stance -> permitted capabilities. `None` (unrestricted) permits everything but
# forwards and time-box extension (F1 grants that to `configurator` only); a
# stance-scoped binding permits only its stance's class. Reads
# (status/events) need a binding in any stance (FR-04) but no capability — D1 is
# about *driving* an arena.
_STANCE_CAPS: dict[str | None, set[str]] = {
    None: {CAP_EXEC, CAP_SETUP, CAP_OBSERVE, CAP_LIFECYCLE, CAP_WORKSPACE},
    "attacker": {CAP_EXEC, CAP_LIFECYCLE, CAP_WORKSPACE, CAP_FORWARD},
    "configurator": {CAP_SETUP, CAP_LIFECYCLE, CAP_WORKSPACE, CAP_EXTEND},
    "defender": {CAP_LIFECYCLE},
    "mitm": {CAP_OBSERVE, CAP_LIFECYCLE},
}


def stance_permits(stance: str | None, capability: str) -> bool:
    """True if a binding with `stance` may perform `capability`."""
    return capability in _STANCE_CAPS.get(stance, set())


def is_paused(events: list[dict], agent_name: str) -> bool:
    """Whether `agent_name` is currently PAUSED (P2-11) — the newest pause/resume
    event for that agent decides (a pause with no later resume → paused). A kill is
    a revoke (see `binding_for`), not a pause."""
    for e in events:  # newest-first
        if (e.get("payload") or {}).get("agent_name") != agent_name:
            continue
        t = e.get("type")
        if t == BINDING_PAUSE:
            return True
        if t in (BINDING_RESUME, BINDING_GRANT, BINDING_REVOKE):
            return False  # a resume / fresh grant / revoke clears the paused state
    return False


def view(agent_name: str, payload: dict, ts, paused: bool = False) -> dict:
    return {
        "agent_name": agent_name,
        "stance": payload.get("stance"),
        "granted_by": payload.get("granted_by"),
        "session_id": payload.get("session_id"),
        "auto": bool(payload.get("auto")),
        "persistent": bool(payload.get("persistent")),
        "carried_over_from": payload.get("carried_over_from"),
        "paused": paused,
        "ts": ts,
    }


# F2: a `persistent: true` grant survives destroy + redeploy of the same scenario.
BINDING_CARRIED_OVER = "binding_carried_over"


def carry_over_candidates(lineage_events: list[dict]) -> list[dict]:
    """Persistent grants to re-apply on a new arena of the same scenario.

    ``lineage_events`` are the binding events of every earlier arena of that
    scenario, newest-first by global event id. Per agent, the newest grant or
    revoke anywhere in the lineage decides, so a revoke (or a later
    non-persistent re-grant) on any arena ends carry-over: revocation stays
    authoritative. A pause is carried with the grant. Returns
    ``[{"agent_name", "stance", "granted_by", "previous_instance_id", "paused"}]``.
    """
    decided: dict[str, dict | None] = {}
    for e in lineage_events:  # newest-first
        p = e.get("payload") or {}
        name, t = p.get("agent_name"), e.get("type")
        if not name or name in decided:
            continue
        if t == BINDING_REVOKE:
            decided[name] = None
        elif t == BINDING_GRANT:
            decided[name] = None if not p.get("persistent") else {
                "agent_name": name,
                "stance": p.get("stance"),
                "granted_by": p.get("granted_by"),
                "previous_instance_id": e.get("lab_id"),
                "paused": is_paused(lineage_events, name),
            }
    return [v for v in decided.values() if v is not None]


def binding_for(events: list[dict], agent_name: str) -> dict | None:
    """The active binding for `agent_name`, derived newest-first, or None. The
    most-recent grant/revoke for that agent decides: a ``agent_binding_revoked``
    (or no grant at all) means not bound."""
    for e in events:  # newest-first (Database.list_events orders by id desc)
        p = e.get("payload") or {}
        if p.get("agent_name") != agent_name:
            continue
        t = e.get("type")
        if t == BINDING_REVOKE:
            return None
        if t == BINDING_GRANT:
            return view(agent_name, p, e.get("ts"), paused=is_paused(events, agent_name))
        # pause/resume events don't change boundness — keep scanning for the grant
    return None
