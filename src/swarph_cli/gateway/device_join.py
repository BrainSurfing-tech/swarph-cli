"""Operator-approved device join for the packaged gateway (RFC 8628 client profile)."""

import hashlib
import math
import secrets
import sqlite3
import time
from contextlib import contextmanager

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse

_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ" "23456789"
_LIFETIME = 900
_INTERVAL = 5


def _digest(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def _reply(status, retry=None, **data):
    headers = {"Cache-Control": "no-store"}
    if retry is not None:
        headers["Retry-After"] = str(max(1, math.ceil(retry)))
    return JSONResponse(data, status_code=status, headers=headers)


class NativeOnly:
    """Reject browser requests before parsing, including CORS preflights."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].rstrip("/").endswith(
            ("/join/requests", "/join/token")
        ) and "origin" in Request(scope).headers:
            return await _reply(403, error="origin_not_allowed")(scope, receive, send)
        return await self.app(scope, receive, send)


async def _body(request: Request):
    # Don't put request contents into framework validation errors.
    try:
        data = await request.json()
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _field(data, key):
    value = data.get(key)
    return value if isinstance(value, str) and value.isascii() else ""


@contextmanager
def _write(connect):
    # Take the clock reading after the write lock, even on a busy server.
    # The inner connection context commits on return and rolls back on error.
    try:
        with connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db, time.time()
    except sqlite3.Error:
        raise HTTPException(503, "join storage unavailable") from None


def _taken(db, name):
    return name == "commander" or db.execute(
        "SELECT 1 FROM claude_peers WHERE name = ?", (name,)
    ).fetchone() is not None


def close_requests(db, name, now=None):
    """End every living request for a name, approved ones too."""
    now = time.time() if now is None else now
    db.execute(
        "UPDATE device_join_requests SET state='name_unavailable', ended_at=? "
        "WHERE name=? AND ended_at IS NULL AND expires_at>?", (now, name, now)
    )


def _wait(db, source, now):
    # The minute quota counts creations, even if they have already ended.
    recent = db.execute(
        "SELECT COUNT(*), MIN(created_at) FROM device_join_requests "
        "WHERE source=? AND created_at>?", (source, now - 60)
    ).fetchone()
    live = db.execute(
        "SELECT source, expires_at FROM device_join_requests "
        "WHERE ended_at IS NULL AND expires_at>? ORDER BY expires_at", (now,)
    ).fetchall()
    local = [row["expires_at"] for row in live if row["source"] == source]
    until = now
    if recent[0] >= 10:
        until = max(until, recent[1] + 60)
    if len(live) >= 50:
        until = max(until, live[0]["expires_at"])
    if len(local) >= 5:
        until = max(until, local[0])
    return until - now


def _pending(db, data, now):
    return db.execute(
        "SELECT name, source, expires_at FROM device_join_requests "
        "WHERE user_hash=? AND state='pending' AND expires_at>?",
        (_digest(_field(data, "user_code")), now),
    ).fetchone()


def _mint(db, row, now, stamp, generation):
    name = row["name"]
    token = secrets.token_urlsafe(32)
    db.execute(
        "INSERT INTO claude_peers "
        "(name, url, capabilities, registered_at, last_seen, ratified) "
        "VALUES (?, ?, '{}', ?, ?, 0)", (name, "outbound-only://" + name, stamp, stamp)
    )
    db.execute(
        "INSERT INTO peer_tokens (peer, token_sha256, key_generation, minted_at, minted_via) "
        "VALUES (?, ?, ?, ?, 'join')", (name, _digest(token), generation, stamp)
    )
    db.execute(
        "UPDATE device_join_requests SET state='redeemed', ended_at=? WHERE device_hash=?",
        (now, row["device_hash"]),
    )
    close_requests(db, name, now)
    return _reply(200, name=name, peer_token=token, witness=row["witness"],
                  registered_unratified=True)


def install(app, *, connect, authorize, is_operator, name_re, utcnow, generations):
    def identity(request: Request):
        return authorize(request.headers.get("authorization"))

    def operator(auth=Depends(identity)):
        if not is_operator(auth):
            raise HTTPException(403, "operator required")

    @app.get("/whoami")
    def whoami(auth=Depends(identity)):
        return _reply(200, peer=auth.peer, regime=auth.kind or auth.regime,
                      key_generation=auth.key_generation, is_root=is_operator(auth))

    @app.post("/join/requests", status_code=201)
    def create(request: Request, data=Depends(_body)):
        name = _field(data, "name")
        if not name_re.fullmatch(name):
            return _reply(422, error="invalid_name")
        source = request.client.host if request.client else "unknown"
        with _write(connect) as (db, now):
            db.execute(
                "DELETE FROM device_join_requests WHERE COALESCE(ended_at, expires_at)<=?",
                (now - 86400,),
            )
            if _taken(db, name):
                return _reply(409, error="name_unavailable")
            wait = _wait(db, source, now)
            if wait:
                return _reply(429, wait, error="too_many_requests")
            while True:
                chars = "".join(secrets.choice(_ALPHABET) for _ in range(8))
                code = chars[:4] + "-" + chars[4:]
                if not db.execute(
                    "SELECT 1 FROM device_join_requests WHERE user_hash=?", (_digest(code),)
                ).fetchone():
                    break
            device = secrets.token_urlsafe(32)
            db.execute(
                "INSERT INTO device_join_requests "
                "(device_hash, user_hash, name, source, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (_digest(device), _digest(code), name, source, now, now + _LIFETIME),
            )
            return _reply(201, user_code=code, device_code=device,
                          expires_in=_LIFETIME, interval=_INTERVAL)

    @app.post("/join/requests/preview", dependencies=[Depends(operator)])
    def preview(data=Depends(_body)):
        with connect() as db:
            row = _pending(db, data, time.time())
        if row is None:
            return _reply(404, error="request_not_found")
        return _reply(200, state="pending", **dict(row))

    @app.post("/join/requests/decision", dependencies=[Depends(operator)])
    def decide(data=Depends(_body)):
        with _write(connect) as (db, now):
            row = _pending(db, data, now)
            if row is None:
                return _reply(404, error="request_not_found")
            name = row["name"]
            if _taken(db, name):
                close_requests(db, name, now)
                return _reply(409, error="name_unavailable")
            decision = data.get("decision")
            if decision == "approve":
                witness = _field(data, "witness")
                if not witness or witness == name or not db.execute(
                    "SELECT 1 FROM claude_peers WHERE name=? AND enabled=1", (witness,)
                ).fetchone():
                    return _reply(422, error="invalid_witness")
                state, end = "approved", None
            elif decision == "refuse":
                state, end, witness = "refused", now, None
            else:
                return _reply(422, error="invalid_decision")
            db.execute(
                "UPDATE device_join_requests SET state=?, ended_at=?, witness=? WHERE user_hash=?",
                (state, end, witness, _digest(data["user_code"])),
            )
            return _reply(200, state=state)

    @app.post("/join/token")
    def pickup(data=Depends(_body)):
        key = _digest(_field(data, "device_code"))
        with _write(connect) as (db, now):
            row = db.execute(
                "SELECT * FROM device_join_requests WHERE device_hash=?", (key,)
            ).fetchone()
            if row is None:
                return _reply(400, error="invalid_grant")
            state = row["state"]
            if row["ended_at"] is not None:
                errors = {"refused": "access_denied", "redeemed": "already_redeemed",
                          "name_unavailable": "name_unavailable"}
                return _reply(400, error=errors.get(state, "invalid_grant"))
            if now >= row["expires_at"]:
                return _reply(400, error="expired_token")
            if _taken(db, row["name"]):
                close_requests(db, row["name"], now)
                return _reply(400, error="name_unavailable")
            if row["next_poll"] is not None and row["next_poll"] > now:
                # RFC 8628 uses HTTP 400. The shipped client expects 429 and Retry-After.
                return _reply(429, row["next_poll"] - now, error="slow_down")
            if state == "pending":
                db.execute("UPDATE device_join_requests SET next_poll=? WHERE device_hash=?",
                           (now + _INTERVAL, key))
                return _reply(400, error="authorization_pending")
            if state != "approved":
                return _reply(400, error="invalid_grant")
            generation = generations(db, row["name"])[1]
            return _mint(db, row, now, utcnow(), generation)
