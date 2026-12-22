"""Named accounts: the credentials of a target's user, kept by the server (RE-11).

An operator saves the headers that identify a user once and then sends any request as
that user by name. The values are encrypted at rest, never returned by a route, never
put in an event, and deleted with the arena, whose target is the only one that
accepted them. Only operators send as an account: an agent could read the values back
from its own stored request.
"""
from __future__ import annotations

import json

from fastapi import HTTPException
from sqlalchemy import select

from access import OPERATOR_ROLES
from auth import Principal
from crypto import decrypt_secret, encrypt_secret
from database import Database, _stringify
from models import HttpAccount
from timeutil import db_now

NOBODY = "no account"
SAVED, DELETED = "http_account_saved", "http_account_deleted"
# Replaced when a request is sent as someone else, besides the accounts' own headers.
CREDENTIALS = frozenset({"authorization", "cookie", "proxy-authorization", "x-api-key",
                         "x-auth-token"})
MAX_ACCOUNTS = 50


def view(row: HttpAccount) -> dict:
    return {"name": row.name, "header_names": json.loads(row.header_names), "source": row.source,
            "created_by": row.created_by, "created_at": _stringify(row.created_at)}


def listed(arena_id: str) -> list[dict]:
    with Database()._session() as session:
        return [view(row) for row in session.scalars(select(HttpAccount).where(
            HttpAccount.arena_id == arena_id).order_by(HttpAccount.name))]


def from_transaction(envelope: dict) -> dict[str, str]:
    """The credentials a stored request carried, with the cookies its answer set: the
    request that logged in is the one to save an account from."""
    headers = {name: value for name, value in
               ((envelope.get("request") or {}).get("headers") or {}).items()
               if name.lower() in CREDENTIALS}
    cookies: dict[str, str] = {}
    sent = next((name for name in headers if name.lower() == "cookie"), None)
    pairs = headers.pop(sent).split(";") if sent else []
    pairs += [value.split(";", 1)[0] for value in
              (envelope.get("response") or {}).get("set_cookies") or []]
    for pair in pairs:
        name, separator, value = pair.strip().partition("=")
        if separator:
            cookies[name] = value
    if cookies:
        headers["Cookie"] = "; ".join(f"{name}={value}" for name, value in cookies.items())
    return headers


def save(arena_id: str, name: str, headers: dict[str, str], *, source: str, actor: str) -> dict:
    """Save or replace the account called ``name``."""
    db = Database()
    with db._session() as session:
        row = session.get(HttpAccount, (arena_id, name))
        if row is None:
            if len(session.scalars(select(HttpAccount.name).where(
                    HttpAccount.arena_id == arena_id)).all()) >= MAX_ACCOUNTS:
                raise HTTPException(status_code=409, detail=f"an arena keeps {MAX_ACCOUNTS} "
                                                            "accounts; delete one first")
            row = HttpAccount(arena_id=arena_id, name=name)
            session.add(row)
        row.header_names = json.dumps(sorted(headers))
        row.encrypted_headers = encrypt_secret(json.dumps(headers))
        row.source, row.created_by, row.created_at = source, actor, db_now()
        db.append_event(session, arena_id, SAVED,
                        {"name": name, "header_names": sorted(headers), "source": source},
                        actor=actor)
        session.commit()
        return view(row)


def delete(arena_id: str, name: str, actor: str) -> bool:
    db = Database()
    with db._session() as session:
        row = session.get(HttpAccount, (arena_id, name))
        if row is None:
            return False
        session.delete(row)
        db.append_event(session, arena_id, DELETED, {"name": name}, actor=actor)
        session.commit()
        return True


def apply(principal: Principal, arena_id: str, headers: dict[str, str], req, *,
          typed: dict[str, str] | None = None) -> dict[str, str]:
    """``headers`` as the account ``req`` names would send them: every credential of
    whoever sent the original is taken out first, so two identities never mix."""
    if req.account is None and not req.without_account:
        return headers
    if principal.role not in OPERATOR_ROLES:
        raise HTTPException(status_code=403, detail="only an operator sends as a saved account")
    if req.account is not None and req.without_account:
        raise HTTPException(status_code=422, detail="choose an account or none, not both")
    if getattr(req, "credential_source_digest", None):
        raise HTTPException(status_code=422, detail="choose an account or a credential source, "
                                                    "not both")
    with Database()._session() as session:
        rows = {row.name: row for row in session.scalars(select(HttpAccount).where(
            HttpAccount.arena_id == arena_id))}
        chosen = rows.get(req.account) if req.account is not None else None
        if req.account is not None and chosen is None:
            raise HTTPException(status_code=404, detail=f"no account named {req.account!r} here")
        own = json.loads(decrypt_secret(chosen.encrypted_headers)) if chosen else {}
        replaced = CREDENTIALS | {name.lower() for row in rows.values()
                                  for name in json.loads(row.header_names)}
    mixed = sorted(name for name in (headers if typed is None else typed)
                   if name.lower() in replaced)
    if mixed:
        raise HTTPException(status_code=422, detail=f"{', '.join(mixed)} would mix two "
                            "identities; remove it or send without choosing an account")
    return {**{name: value for name, value in headers.items() if name.lower() not in replaced},
            **own}
