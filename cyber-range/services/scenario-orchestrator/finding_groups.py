"""A finding and its variants across arenas (NV-11), read through the ``findings`` table."""
from __future__ import annotations

import logging

from database import Database

logger = logging.getLogger("API")


def find_event(finding_id: str) -> dict | None:
    """Newest finding event with this id across all arenas (events are newest-first)."""
    events = Database().finding_events(finding_id=finding_id)
    return events[0] if events else None


_FINDING_VERDICT_KEYS = ("verdict", "reason_code", "validator_id",
                         "validator_version", "action_digest",
                         "observation_digest", "control_digest")


def target_identity(arena_id: str) -> dict:
    """Whitelisted, operator-safe target identity for one arena."""
    try:
        recipe = Database().get_lifecycle_recipe(arena_id)
    except (ValueError, RuntimeError):
        logger.warning("[%s] lifecycle recipe unreadable; identity unknown", arena_id)
        recipe = None
    if not recipe:
        return {"known": False, "scenario": None, "provider": None,
                "recipe_digest": None, "images": {}}
    images = {}
    for node in recipe.get("nodes") or []:
        source = node.get("source") or {}
        images[node.get("name")] = {
            "image": node.get("image"),
            "image_pinned": bool(node.get("image_pinned")),
            "source_repo": source.get("repo"),
            "source_ref": source.get("ref"),
        }
    return {"known": True, "scenario": recipe.get("scenario_name"),
            "provider": recipe.get("effective_provider"),
            "recipe_digest": recipe.get("recipe_digest"), "images": images}


def member_view(event: dict, identity: dict) -> dict:
    payload = event.get("payload") or {}
    verdict = payload.get("validation") or {}
    return {"finding_id": payload.get("finding_id"), "arena_id": event.get("lab_id"),
            "scenario": identity.get("scenario"), "title": payload.get("title"),
            "cwe": payload.get("cwe"), "reported_at": event.get("ts"),
            "actor": event.get("actor"), "variant_of": payload.get("variant_of"),
            "verdict": {key: verdict.get(key) for key in _FINDING_VERDICT_KEYS},
            "identity": identity}


def group_outcome(members: list[dict]) -> dict:
    counts = {"confirmed": 0, "refuted": 0, "inconclusive": 0,
              "infrastructure_failure": 0}
    validators = set()
    for member in members:
        verdict = member["verdict"]
        counts[verdict["verdict"] if verdict.get("verdict") in counts
               else "inconclusive"] += 1
        if verdict.get("verdict"):
            validators.add((verdict.get("validator_id"),
                            verdict.get("validator_version")))
    comparable = len(validators) <= 1
    digests = {member["identity"]["recipe_digest"] for member in members}
    if any(not member["identity"]["known"] for member in members):
        identity_match = "unknown"
    else:
        identity_match = "same_recipe" if len(digests) == 1 else "different_recipe"
    reference, variants = members[0], members[1:]
    reference_verdict = reference["verdict"].get("verdict")
    if len(members) < 2 or reference_verdict is None \
            or any(not member["identity"]["known"] for member in members):
        outcome = "unknown"
    elif not comparable or counts["infrastructure_failure"]:
        outcome = "inconclusive"
    elif any(m["verdict"].get("verdict") == "confirmed" for m in variants):
        outcome = "still_observed"
    elif reference_verdict == "confirmed" and any(
            m["verdict"].get("verdict") == "refuted" for m in variants):
        outcome = "disappeared_under_controls"
    else:
        outcome = "inconclusive"
    return {"outcome": outcome, "validator_comparable": comparable,
            "identity_match": identity_match, "counts": counts}


def find_group(finding_id: str, identities: dict | None = None) -> dict | None:
    """A finding and every variant linked to it, across arenas; None if unknown."""
    event = find_event(finding_id)
    if event is None:
        return None
    root = (event.get("payload") or {}).get("research_key") or finding_id
    return _group(root, Database().finding_events(research_key=root),
                  {} if identities is None else identities)


def finder():
    """``find_group`` for one request over many groups: each arena's identity is
    resolved once."""
    identities: dict[str, dict] = {}

    def find(finding_id: str) -> dict | None:
        return find_group(finding_id, identities)
    return find


def _group(root: str, events: list[dict], identities: dict[str, dict]) -> dict:
    """One group's view. ``identities`` caches the per-arena identity, which costs a
    recipe decryption, across the groups of one request."""
    members = []
    for event in events:
        arena_id = event.get("lab_id")
        if arena_id not in identities:
            identities[arena_id] = target_identity(arena_id)
        members.append(member_view(event, identities[arena_id]))
    members.sort(key=lambda member: (member["finding_id"] != root,
                                     member["reported_at"] or ""))
    return {"schema": "nidavellir/finding-group/v1", "research_key": root,
            "reference_finding_id": root, "members": members,
            "comparison": group_outcome(members)}
