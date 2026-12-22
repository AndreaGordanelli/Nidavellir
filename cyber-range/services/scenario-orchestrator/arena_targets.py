"""Which node, address and path an arena action may touch.

The caller names a node and a relative path; only these resolvers turn them into an
address inside the arena. A caller never supplies a host.
"""
from __future__ import annotations

import json
from pathlib import PurePosixPath

from fastapi import HTTPException

import setup_phase
from database import Database

db = Database()
_WEB_PORTS = (80, 8080, 8000, 443, 8443, 3000, 5000)


def arena_record(instance_id: str) -> dict:
    """A deployment record in any state: research records outlive their arena."""
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    return record


def active_arena(instance_id: str) -> dict:
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    if record.get("status") != "active":
        raise HTTPException(
            status_code=409, detail=f"Arena is '{record.get('status')}', not active"
        )
    return record


def victim_internal_target(outputs: dict, node: str) -> tuple[str, int] | None:
    """(private_ip, container_port) for an arena node's web service, from the
    provider's flat outputs — or None if it has no reachable IP/port. Uses the
    *container* port + private IP so the probe runs over the arena network
    (the published 127.0.0.1 host port isn't reachable from the api netns)."""
    ip = outputs.get(f"node_{node}_private_ip")
    ports = outputs.get(f"node_{node}_ports") or {}
    if not ip or not ports:
        return None
    cports = []
    for raw in ports:
        try:
            cports.append(int(str(raw).split("/")[0]))
        except (ValueError, AttributeError):
            continue
    if not cports:
        return None
    for pref in _WEB_PORTS:
        if pref in cports:
            return ip, pref
    return ip, sorted(cports)[0]


def transfer_foothold(record: dict, requested: str | None) -> str:
    outputs = record.get("outputs") or {}
    if isinstance(outputs, str):
        try:
            outputs = json.loads(outputs)
        except json.JSONDecodeError:
            outputs = {}
    _, footholds = setup_phase.derive_nodes_footholds(outputs)
    if not footholds:
        raise HTTPException(status_code=422, detail="arena has no file-transfer foothold")
    if requested is None:
        if len(footholds) != 1:
            raise HTTPException(
                status_code=422,
                detail=f"arena has multiple footholds; choose one of {sorted(footholds)}",
            )
        return next(iter(footholds))
    if requested not in footholds:
        raise HTTPException(
            status_code=403,
            detail=f"file transfer is foothold-only; choose one of {sorted(footholds)}",
        )
    return requested


def transfer_path(raw: str) -> str:
    if "\x00" in raw:
        raise HTTPException(status_code=422, detail="invalid transfer path")
    path = PurePosixPath(raw)
    if (
        path.is_absolute()
        or any(part in ("", ".", "..") for part in path.parts)
        or len(path.parts) > 16
        or len(str(path).encode("utf-8")) > 512
    ):
        raise HTTPException(
            status_code=422, detail="transfer path must stay below the transfer root"
        )
    return str(path)


def browser_target(record: dict, node: str) -> tuple[str, int, str]:
    outputs = record.get("outputs") or {}
    if isinstance(outputs, str):
        try:
            outputs = json.loads(outputs)
        except json.JSONDecodeError:
            outputs = {}
    known = {
        key[len("node_"):-len("_name")]
        for key in outputs
        if key.startswith("node_") and key.endswith("_name")
    }
    if node not in known:
        raise HTTPException(status_code=404, detail=f"Unknown target node '{node}'")
    _, footholds = setup_phase.derive_nodes_footholds(outputs)
    if node in footholds:
        raise HTTPException(status_code=403, detail="headless browser targets must not be footholds")
    target = victim_internal_target(outputs, node)
    if target is None:
        raise HTTPException(status_code=422, detail="target has no browser-capable web port")
    ip, port = target
    scheme = "https" if port in (443, 8443) else "http"
    return ip, port, scheme


def http_target(record: dict, node: str) -> tuple[str, int, str]:
    """(ip, port, scheme) for an HTTP research request — same contract as
    `browser_target`: unknown node -> 404, foothold -> 403, no web port ->
    422. The caller never supplies a URL; only this resolver picks the host."""
    outputs = record.get("outputs") or {}
    if isinstance(outputs, str):
        try:
            outputs = json.loads(outputs)
        except json.JSONDecodeError:
            outputs = {}
    known = {
        key[len("node_"):-len("_name")]
        for key in outputs
        if key.startswith("node_") and key.endswith("_name")
    }
    if node not in known:
        raise HTTPException(status_code=404, detail=f"Unknown target node '{node}'")
    _, footholds = setup_phase.derive_nodes_footholds(outputs)
    if node in footholds:
        raise HTTPException(status_code=403, detail="http request targets must not be footholds")
    target = victim_internal_target(outputs, node)
    if target is None:
        raise HTTPException(status_code=422, detail="target has no reachable web port")
    ip, port = target
    scheme = "https" if port in (443, 8443) else "http"
    return ip, port, scheme
