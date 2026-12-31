"""Packaged gateway defaults. Temporary databases and in-process requests only."""

import asyncio
import importlib
import json
import logging
import os
import secrets
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import asynccontextmanager, closing, contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
pytest.importorskip("jwt")
pytest.importorskip("rfc8785")
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient

from swarph_cli import gateway
from test_meta_edge_identity import _base_claims, rsa_keys, sign  # noqa: F401


def bearer(raw):
    return {"Authorization": "Bearer " + raw}


@pytest.fixture
def start(tmp_path, monkeypatch, rsa_keys):
    for key in list(os.environ):
        if key.startswith(("MESH_", "SWARPH_", "LANE", "META_EDGE_", "PUBLIC_CHAT_")):
            monkeypatch.delenv(key)
    root = secrets.token_urlsafe(24)
    for name, value in {
        "HOME": tmp_path, "USERPROFILE": tmp_path, "MESH_GATEWAY_TOKEN": root,
        "MESH_GATEWAY_COMMANDER_TOKEN": secrets.token_urlsafe(24),
        "META_EDGE_PUBLIC_KEY": rsa_keys[1],
    }.items():
        monkeypatch.setenv(name, str(value))

    def load(**settings):
        for key, value in settings.items():
            monkeypatch.setenv(key, str(value))
        for attr in ("lanes_control", "server"):
            key = gateway.__name__ + "." + attr
            monkeypatch.setitem(sys.modules, key, None)
            del sys.modules[key]
            monkeypatch.setattr(gateway, attr, None, raising=False)
            delattr(gateway, attr)
        return importlib.import_module("swarph_cli.gateway.server")

    return load


@pytest.fixture
def env(start, sign):
    s = start()
    with closing(TestClient(s.app)) as http:
        yield SimpleNamespace(
            s=s, http=http, root=bearer(s.AUTH_TOKEN), admin=bearer(s.COMMANDER_TOKEN),
            login=bearer(sign(_base_claims(sub="one"))),
            other=bearer(sign(_base_claims(sub="two"))),
            join=bearer(sign(_base_claims(sub="key", owner="one", purpose="cell-join"))),
        )


def register(env, name, headers, url="outbound-only://test"):
    return env.http.post("/peers/register", headers=headers, json={"name": name, "url": url})


def send(env, sender, target, headers):
    return env.http.post("/messages", headers=headers, json={
        "from_node": sender, "to_node": target, "kind": "answer", "content": "hello",
    })


def test_route_policy(env, monkeypatch):
    s = env.s
    join = {"GET /whoami", "POST /peers/register"}
    login = join | {
        "GET /features", "GET /peers", "GET /peers/{name}", "DELETE /peers/{name}",
        "GET /messages", "POST /messages", "POST /messages/{msg_id}/read",
    }
    commander = login | {
        "POST /commander/cockpit-credential", "POST /commander/cockpit-credential/revoke",
        "GET /commander/requests", "GET /commander/requests/{request_id}",
        "POST /commander/requests/{request_id}/decide", "POST /commander/requests/{request_id}/result",
    }

    async def admitted(headers):
        result = set()
        for route in s.app.routes:
            for method in route.methods:
                request = Request({"type": "http", "method": method, "route": route})
                scope = nullcontext()
                if hasattr(s, "_route_scope"):
                    assert any(dep.call is s._route_scope for dep in route.dependant.dependencies)
                    scope = asynccontextmanager(s._route_scope)(request)
                async with scope:
                    try:
                        s._authorize(headers["Authorization"])
                    except HTTPException as error:
                        assert error.status_code == 403
                    else:
                        result.add(method + " " + route.path)
        return result

    monkeypatch.setenv("META_EDGE_COMMANDER_SUB", "two")
    for headers, expected in ((env.join, join), (env.login, login), (env.other, commander)):
        assert asyncio.run(admitted(headers)) == expected


def test_regimes(env):
    s = env.s
    assert s.AuthContext().regime == "unknown"
    assert not s._is_operator(s.AuthContext())
    for headers, kind in ((env.login, "user_identity"), (env.join, "cell_join")):
        auth = s._resolve_bearer(headers["Authorization"])
        assert auth.kind == auth.regime == kind
        assert not s._is_operator(auth)
        assert env.http.get("/whoami", headers=headers).json()["regime"] == kind


@pytest.mark.parametrize("kind", ["login", "join"])
def test_name_ownership(env, kind, monkeypatch):
    headers = getattr(env, kind)
    monkeypatch.setattr(env.s, "MESH_CALLER_BINDING_ENFORCE", False)
    first = register(env, "alpha", headers)
    assert first.status_code == 200 and first.json()["peer_token"]
    assert register(env, "alpha", headers).json()["token_status"] == "existing"
    assert register(env, "other", env.other).status_code == 200
    assert register(env, "legacy", env.root).status_code == 200
    for name in ("other", "legacy"):
        assert register(env, name, headers, "outbound-only://changed").status_code == 403
    with env.s._conn() as db:
        assert [tuple(r) for r in db.execute("SELECT name,owner FROM claude_peers ORDER BY name")] == [
            ("alpha", "one"), ("legacy", None), ("other", "two")]
        assert not db.execute("SELECT 1 FROM claude_peers WHERE url LIKE '%changed'").fetchone()
        rows = db.execute("SELECT peer,metadata FROM peer_health_events "
                          "WHERE event_type='caller_binding_mismatch'").fetchall()
        assert len(rows) == 2
        for row in rows:
            assert row["peer"] == "one"
            meta = json.loads(row["metadata"])
            assert meta["regime"] == ("cell_join" if kind == "join" else "user_identity")
            assert meta["enforce"] is True


def test_owned_reads_and_removal(env):
    for name, headers in (("alpha", env.join), ("beta", env.other), ("legacy", env.admin)):
        assert register(env, name, headers).status_code == 200
    assert env.http.get("/peers", headers=env.join).status_code == 403
    assert env.http.get("/features", headers=env.login).status_code == 200
    assert [r["name"] for r in env.http.get("/peers", headers=env.login).json()["peers"]] == ["alpha"]
    for name in ("beta", "legacy"):
        path = "/peers/" + name
        assert env.http.get(path, headers=env.login).status_code == 403
        assert env.http.delete(path, headers=env.login).status_code == 403
        assert env.http.get(path, headers=env.root).status_code == 200
    assert env.http.get("/peers/alpha", headers=env.login).status_code == 200
    assert env.http.delete("/peers/alpha", headers=env.join).status_code == 403
    assert env.http.delete("/peers/alpha", headers=env.login).status_code == 200
    assert env.http.get("/peers/alpha", headers=env.root).status_code == 404


def test_removal_policy(env):
    assert register(env, "alpha", env.login).status_code == 200
    assert register(env, "legacy", env.root).status_code == 200
    for headers, name in ((env.join, "alpha"), (env.other, "alpha"), (env.login, "legacy")):
        assert env.http.delete("/peers/" + name, headers=headers).status_code == 403
    assert env.http.delete("/peers/alpha", headers=env.login).status_code == 200


def test_owner_check_and_write_share_transaction(env, monkeypatch):
    s = env.s
    connect = s._conn
    traces = []

    @contextmanager
    def traced():
        statements = []
        traces.append(statements)
        with connect() as db:
            db.set_trace_callback(lambda q: statements.append(" ".join(q.upper().split())))
            yield db

    monkeypatch.setattr(s, "_conn", traced)
    assert register(env, "alpha", env.join).status_code == 200
    sent = send(env, "alpha", "alpha", env.login)
    assert sent.status_code == 200
    assert env.http.post("/messages/{}/read".format(sent.json()["id"]), headers=env.login).status_code == 200
    assert env.http.delete("/peers/alpha", headers=env.login).status_code == 200
    for write in ("INSERT INTO CLAUDE_PEERS", "INSERT INTO CLAUDE_MESSAGES",
                  "UPDATE CLAUDE_MESSAGES SET READ_AT", "DELETE FROM CLAUDE_PEERS"):
        sql, = [tx for tx in traces if any(q.startswith(write) for q in tx)]
        before = sql[:next(i for i, q in enumerate(sql) if q.startswith(write))]
        assert "BEGIN IMMEDIATE" in before
        locked = before[before.index("BEGIN IMMEDIATE") + 1:]
        assert any(q.startswith("SELECT OWNER FROM CLAUDE_PEERS") for q in locked)
        assert not any(q.startswith(("COMMIT", "ROLLBACK", "END")) for q in locked)


def test_mail_scope(env):
    register(env, "alpha", env.login)
    register(env, "beta", env.other)
    sent = send(env, "alpha", "beta", env.login).json()["id"]
    received = send(env, "beta", "alpha", env.other).json()["id"]
    hidden = send(env, "beta", "gamma", env.other).json()["id"]
    with env.s._conn() as db:
        db.execute("UPDATE claude_peers SET last_seen='quiet' WHERE name='beta'")
    for filters, expected in (({}, {sent, received}), ({"from_node": "beta"}, {received}),
                              ({"to": "beta"}, {sent}), ({"to_node": "gamma"}, set())):
        r = env.http.get("/messages", headers=env.login, params=filters)
        assert r.status_code == 200
        assert {m["id"] for m in r.json()["messages"]} == expected
    for key in (sent, hidden):
        assert env.http.post(f"/messages/{key}/read", headers=env.login).status_code == 403
    assert env.http.post(f"/messages/{received}/read", headers=env.login).status_code == 200
    with env.s._conn() as db:
        assert db.execute("SELECT last_seen FROM claude_peers WHERE name='beta'").fetchone()[0] == "quiet"
        assert db.execute("SELECT id FROM claude_messages WHERE read_at IS NOT NULL").fetchone()[0] == received


def test_no_peer_authority(env):
    register(env, "alpha", env.login)
    register(env, "beta", env.login)
    with env.s._conn() as db:
        db.execute("UPDATE claude_peers SET ratified=1 WHERE name='alpha'")
    assert env.http.get("/messages", headers=env.join).status_code == 403
    assert send(env, "alpha", "beta", env.join).status_code == 403
    assert send(env, "alpha", "beta", env.other).status_code == 403
    for headers in (env.login, env.join):
        assert env.http.patch("/peers/beta", headers=headers, json={
            "ratified": True, "ratified_by": "alpha"}).status_code == 403
        assert env.http.get("/tasks", headers=headers).status_code == 403
        assert env.http.post("/messages", headers=headers, json={
            "from_node": "alpha", "channel": "topic", "kind": "answer", "content": "x",
        }).status_code == 403
        assert env.http.get("/messages?channel=topic", headers=headers).status_code == 403


def test_group_admin(env, monkeypatch):
    body = {"name": "readers", "actor": "alpha"}
    peer = bearer(register(env, "alpha", env.login).json()["peer_token"])
    # The operator designates an existing peer. Retain the A1 actor checks.
    monkeypatch.setattr(env.s, "MESH_GROUP_ADMINS", {"alpha"})
    for headers in (env.login, env.join):
        assert env.http.post("/groups", headers=headers, json=body).status_code == 403
        with pytest.raises(HTTPException) as exc:
            env.s._group_actor(env.s._resolve_bearer(headers["Authorization"]), "alpha")
        assert exc.value.status_code == 403
    assert env.http.post("/groups", headers=peer, json=body).status_code == 200
    assert env.http.delete("/groups/readers?actor=alpha", headers=env.root).status_code == 200


def test_legacy_callers(env):
    peer = bearer(register(env, "alpha", env.root).json()["peer_token"])
    register(env, "beta", env.admin)
    for headers in (env.root, env.admin, peer):
        assert send(env, "alpha", "beta", headers).status_code == 200
        assert env.http.get("/whoami", headers=headers).json()["is_root"] == (headers != peer)
    assert send(env, "beta", "alpha", peer).status_code == 403
    assert send(env, "beta", "gamma", env.admin).status_code == 200
    assert env.http.get("/messages", headers=peer).json()["n"] == 4
    assert env.http.delete("/peers/beta", headers=peer).status_code == 403
    assert env.http.delete("/peers/alpha", headers=peer).status_code == 200


def modes(path):
    return [stat.S_IMODE(Path(str(path) + suffix).stat().st_mode) for suffix in ("", "-wal", "-shm")]


@pytest.mark.skipif(os.name != "posix", reason="Unix file modes")
def test_private_creation(start, tmp_path, monkeypatch):
    path = tmp_path / ".swarph" / "mesh.db"
    connect = sqlite3.connect
    before_open = []

    def observe(target, *args, **kwargs):
        if "mesh.db" in str(target):
            before_open.append(stat.S_IMODE(path.stat().st_mode) if path.exists() else None)
        return connect(target, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", observe)
    old = os.umask(0o022)
    try:
        s = start()
        assert before_open and before_open[0] == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        with s._conn() as db:
            db.execute("SELECT * FROM schema_version").fetchall()
            assert modes(path) == [0o600] * 3
    finally:
        os.umask(old)


@pytest.mark.skipif(os.name != "posix", reason="Unix file modes")
def test_private_restart(start, tmp_path):
    parent = tmp_path / "existing"
    parent.mkdir()
    parent.chmod(0o750)
    path = parent / "state.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE old_data(value)")
        for suffix in ("", "-wal", "-shm"):
            Path(str(path) + suffix).chmod(0o644)
        start(MESH_DB_PATH=path)
        assert modes(path) == [0o600] * 3
        assert stat.S_IMODE(parent.stat().st_mode) == 0o750
        assert db.execute("SELECT COUNT(*) FROM old_data").fetchone()[0] == 0


def rights(folder):
    return {str(p.relative_to(folder)): oct(stat.S_IMODE(p.stat().st_mode))
            for p in [folder, *sorted(folder.rglob("*"))]}


@pytest.mark.skipif(os.name != "posix", reason="Unix file modes")
@pytest.mark.parametrize("old", [False, True])
def test_the_real_program_leaves_nothing_open(tmp_path, old):
    """`swarph gateway serve`: its imports make ~/.swarph before the server looks."""
    home = tmp_path / "home"
    own = home / ".swarph"
    if old:  # as 0.89.26 left it
        (own / "gateway").mkdir(parents=True)
        for name in ("mesh.db", "gateway/lanes.db"):
            sqlite3.connect(own / name).close()
            (own / name).touch()
            (own / name).chmod(0o644)
        own.chmod(0o755)
    home.mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MESH_", "SWARPH_", "LANE", "META_EDGE_"))}
    env.update(HOME=str(home), MESH_GATEWAY_TOKEN=secrets.token_urlsafe(24))
    log = tmp_path / "log"
    with log.open("wb") as out:
        server = subprocess.Popen(
            [sys.executable, "-c", "import os,sys; os.umask(0o002); from swarph_cli.main import main; "
             "sys.exit(main(['gateway', 'serve', '--port', '0']))"],
            env=env, cwd=tmp_path, stdout=out, stderr=subprocess.STDOUT)
    try:
        end = time.monotonic() + 40
        while b"Uvicorn running" not in log.read_bytes() and server.poll() is None and time.monotonic() < end:
            time.sleep(.05)
        assert b"Uvicorn running" in log.read_bytes(), log.read_bytes()[-600:]
        found = rights(own)
    finally:
        server.terminate()
        server.wait(20)
    assert {"mesh.db", "gateway/lanes.db"} <= set(found)
    if old:  # folders that were there keep their rights, the files do not
        assert found["."] == "0o755"
        found = {name: mode for name, mode in found.items() if name not in (".", "gateway")}
    assert all(mode in ("0o600", "0o700") for mode in found.values()), found


@pytest.mark.skipif(os.name != "posix", reason="Unix file modes")
@pytest.mark.parametrize("kind", ["fresh", "used", "link"])
def test_only_a_fresh_own_folder_is_tightened(tmp_path, monkeypatch, kind):
    from swarph_cli.gateway import private_files

    monkeypatch.setenv("HOME", str(tmp_path))
    own, target = tmp_path / ".swarph", tmp_path / "elsewhere"
    if kind == "link":
        target.mkdir()
        own.symlink_to(target)
    else:
        own.mkdir()
    if kind == "used":
        (own / "cells.json").touch()
    own.chmod(0o755)
    private_files.prepare_database(own / "mesh.db")
    assert stat.S_IMODE(own.stat().st_mode) == (0o700 if kind == "fresh" else 0o755)
    assert stat.S_IMODE((own / "mesh.db").stat().st_mode) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="Unix file modes")
def test_folders_of_the_lanes_are_private(env, tmp_path, monkeypatch):
    lanes = env.s._lc
    mask = os.umask(0o002)
    try:
        monkeypatch.setattr(lanes, "LANE_CONTEXT_ROOT", str(tmp_path / "ctx" / "root"))
        monkeypatch.setattr(lanes, "AUDIT_PATH", str(tmp_path / "logs" / "lane.jsonl"))
        lanes.create_lane("one", sorted(lanes.PROVIDERS)[0], "m", 1)
        lanes._audit("me", "one", "scale", "u", "ok")
        (tmp_path / "logs" / "fleet.jsonl").touch(0o644)  # as an older program left it
        monkeypatch.setattr(lanes._svc, "AUDIT_PATH", str(tmp_path / "logs" / "fleet.jsonl"))
        lanes._svc._audit("me", "one", "start", "m", "ok")
    finally:
        os.umask(mask)
    for name in ("lane.jsonl", "fleet.jsonl"):
        log = tmp_path / "logs" / name
        assert stat.S_IMODE(log.stat().st_mode) == 0o600 and json.loads(log.read_text())["actor"] == "me"
    for folder in ("ctx", "ctx/root", "ctx/root/one", "logs"):
        assert stat.S_IMODE((tmp_path / folder).stat().st_mode) == 0o700, folder


@pytest.mark.skipif(os.name != "posix", reason="links and owners")
@pytest.mark.parametrize("kind", ["symlink", "hardlink", "folder"])
def test_an_unusable_database_is_named_in_one_line(tmp_path, kind):
    from swarph_cli.gateway import private_files

    real, path = tmp_path / "real.db", tmp_path / "state.db"
    real.touch()
    {"symlink": lambda: path.symlink_to(real), "hardlink": lambda: os.link(real, path),
     "folder": path.mkdir}[kind]()
    with pytest.raises(SystemExit) as stop:
        private_files.prepare_database(path)
    assert str(path) in str(stop.value) and "regular file with one name" in str(stop.value)


def revoke(env):
    peer = bearer(register(env, "alpha", env.root).json()["peer_token"])
    with env.s._conn() as db:
        for name, action in (("alpha", "revoke"), ("alpha", "revoke"),
                             ("gone", "revoke")):
            db.execute("INSERT INTO peer_token_revocations(peer,key_generation,action,actor,created_at) "
                       "VALUES (?,1,?,'self',CURRENT_TIMESTAMP)", (name, action))
    return peer


def test_revocation_default(env, start):
    peer = revoke(env)
    assert env.http.get("/whoami", headers=peer).status_code == 401
    for value, expected in (("typo", 401), ("0", 200)):
        with closing(TestClient(start(MESH_REVOCATION_ENFORCE=value).app)) as http:
            assert http.get("/whoami", headers=peer).status_code == expected


def test_upgrade_notice(env, start, caplog):
    revoke(env)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        start()
    notes = [m for m in caplog.messages if "Stored revoked peer keys" in m]
    assert notes == ["Stored revoked peer keys: 1 (MESH_REVOCATION_ENFORCE=1)"]


def test_health(env, monkeypatch):
    assert env.http.get("/health").json() == {"status": "ok", "version": env.s.app.version}

    def unavailable():
        raise sqlite3.OperationalError("fixture path")

    monkeypatch.setattr(env.s, "_conn", unavailable)
    response = env.http.get("/health")
    assert response.status_code == 500
    assert response.json() == {"status": "error", "version": env.s.app.version}


def test_browser_defaults(env):
    for path in ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"):
        assert env.http.get(path).status_code == 404
    r = env.http.get("/health", headers={"Origin": "https://example.invalid"})
    assert "access-control-allow-origin" not in r.headers


def test_browser_opt_in(start):
    origin = "https://client.invalid"
    s = start(MESH_GATEWAY_DOCS="1", MESH_CORS_ORIGINS=origin + ", *")
    with closing(TestClient(s.app)) as http:
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert http.get(path).status_code == 200
        r = http.get("/health", headers={"Origin": origin})
        assert r.headers["access-control-allow-origin"] == origin
        r = http.get("/health", headers={"Origin": "https://other.invalid"})
        assert "access-control-allow-origin" not in r.headers
        assert http.post("/join/requests", json={"name": "alpha"}, headers={"Origin": origin}).status_code == 403


def test_schedule_reason(env, monkeypatch):
    monkeypatch.setattr(env.s, "SCHEDULER_LOCAL_CELLS", {"alpha", "hidden"})
    monkeypatch.setattr(env.s, "SCHEDULE_WAKE_RUNNER_ACTIVE", False)
    peer = bearer(register(env, "reader", env.root).json()["peer_token"])
    with env.s._conn() as db:
        db.executemany(
            "INSERT INTO scheduled_events(name,trigger_type,target_cell,task,context_ref,created_by,created_at) "
            "VALUES (?,'time',?,'example','{}','reader',CURRENT_TIMESTAMP)",
            [("first", "alpha"), ("second", "unknown")],
        )
    for name, code in (("first", "ALLOWLIST-BUT-NO-RUNNER"), ("second", "UNSERVED")):
        response = env.http.get("/scheduled-events/" + name, headers=peer)
        assert response.status_code == 200 and not response.json()["served"]
        reason = response.json()["served_reason"]
        assert code in reason and "source=" in reason
        assert "hidden" not in response.text
    listing = env.http.get("/scheduled-events", headers=peer)
    assert listing.json()["n"] == 2 and "hidden" not in listing.text


def test_worker_error(env, monkeypatch, tmp_path):
    s = env.s

    async def finish(_):
        with s._conn() as db:
            db.execute("UPDATE council_jobs SET status='failed', error='fixture detail'")

    monkeypatch.setattr(s, "asyncio", SimpleNamespace(sleep=finish))
    monkeypatch.setattr(s, "_PUBLIC_CHAT_KILLSWITCH_PATH", str(tmp_path / "off"))
    r = env.http.post("/api/chat-sync", headers=env.root, json={"prompt": "hello"})
    assert r.status_code == 502 and r.json() == {"detail": "worker failed"}
    with s._conn() as db:
        assert db.execute("SELECT error FROM public_chat_log").fetchone()[0] == "fixture detail"


@pytest.mark.parametrize("path", ["/join/requests", "/join/token"])
def test_origin(env, path):
    for origin in ("https://example.invalid", "null", ""):
        r = env.http.post(path, headers={"Origin": origin}, json={"name": "alpha"})
        assert r.status_code == 403 and r.headers["cache-control"] == "no-store"
    preflight = env.http.options(path, headers={
        "Origin": "https://example.invalid", "Access-Control-Request-Method": "POST",
    })
    assert preflight.status_code == 403
    with env.s._conn() as db:
        assert not db.execute("SELECT 1 FROM device_join_requests").fetchone()


@pytest.mark.parametrize("kind", ["login", "join"])
def test_admin_name(env, kind, monkeypatch):
    s, headers = env.s, getattr(env, kind)
    monkeypatch.setattr(s, "MESH_GROUP_ADMINS", {"alpha"})
    assert register(env, "alpha", headers).status_code == 403
    with s._conn() as db:
        assert not db.execute("SELECT 1 FROM claude_peers").fetchone()
        assert not db.execute("SELECT 1 FROM peer_tokens").fetchone()
    assert register(env, "alpha", env.root).status_code == 200
    assert register(env, "alpha", headers).status_code == 403
    assert register(env, "beta", env.login).status_code == 200
    monkeypatch.setattr(s, "MESH_GROUP_ADMINS", {"beta"})
    assert register(env, "beta", headers).status_code == 200
    assert register(env, "beta", env.other).status_code == 403
    assert env.http.delete("/peers/beta", headers=env.login).status_code == 200
    assert register(env, "beta", headers).status_code == 403


@pytest.mark.parametrize("kind", ["login", "join"])
def test_owner_return(env, kind):
    assert register(env, "alpha", env.login).status_code == 200
    assert env.http.delete("/peers/alpha", headers=env.login).status_code == 200
    with env.s._conn() as db:
        actor = db.execute("SELECT actor FROM peer_token_revocations WHERE peer='alpha'").fetchone()
        assert actor[0] == "one"
    assert register(env, "alpha", env.other).status_code == 403
    again = register(env, "alpha", getattr(env, kind))
    assert again.status_code == 200 and again.json()["token_status"] == "minted"
    # The newest removal decides, even after an earlier owner removal.
    assert env.http.delete("/peers/alpha", headers=env.admin).status_code == 200
    assert register(env, "alpha", getattr(env, kind)).status_code == 403
    assert register(env, "alpha", env.root).status_code == 200


@pytest.mark.parametrize("by", ["root", "peer"])
def test_removed_peer_needs_operator(env, by):
    # The caller's sub and the old peer's name can be the same string.
    peer = bearer(register(env, "one", env.root).json()["peer_token"])
    headers = env.root if by == "root" else peer
    assert env.http.delete("/peers/one", headers=headers).status_code == 200
    for headers in (env.login, env.join, env.other):
        assert register(env, "one", headers).status_code == 403
    assert register(env, "one", env.admin).status_code == 200


@pytest.mark.parametrize("prior", [False, True])
def test_removal_without_token(env, prior, caplog):
    if prior:
        register(env, "later", env.login)
        assert env.http.delete("/peers/later", headers=env.login).status_code == 200
    assert register(env, "anchor", env.root).status_code == 200
    with env.s._conn() as db:
        db.execute("UPDATE claude_peers SET ratified=1 WHERE name='anchor'")
    result = env.http.post("/peers/register", headers=env.login, json={
        "name": "later", "url": "outbound-only://later", "defer_token_mint": True,
    })
    assert result.json()["token_status"] == "deferred"
    assert env.http.delete("/peers/later", headers=env.login).status_code == 200
    with env.s._conn() as db:
        row = db.execute("SELECT key_generation,actor,reason FROM peer_token_revocations "
                         "WHERE peer='later' ORDER BY id DESC LIMIT 1").fetchone()
        assert tuple(row) == (0, "one", "deregister:owner")
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        env.s._init_db()
    assert "Stored revoked peer keys" not in caplog.text
    assert register(env, "later", env.other).status_code == 403
    peer = bearer(register(env, "later", env.join).json()["peer_token"])
    assert env.http.get("/whoami", headers=peer).json()["key_generation"] == (2 if prior else 1)


@pytest.mark.parametrize("removed", [False, True])
def test_mail_start(env, removed):
    if removed:
        assert register(env, "alpha", env.login).status_code == 200
    prior_in = send(env, "beta", "alpha", env.root).json()["id"]
    prior_out = send(env, "alpha", "beta", env.root).json()["id"]
    if removed:
        assert env.http.delete("/peers/alpha", headers=env.login).status_code == 200
    assert register(env, "alpha", env.join).status_code == 200
    equal = send(env, "beta", "alpha", env.root).json()["id"]
    later = send(env, "alpha", "beta", env.login).json()["id"]
    # One microsecond before, exactly at, and one microsecond after registration.
    with env.s._conn() as db:
        stamps = ["2026-01-01T00:00:00.00000" + str(i) + "+00:00" for i in range(1, 4)]
        db.execute("UPDATE claude_peers SET registered_at=? WHERE name='alpha'", (stamps[1],))
        db.executemany("UPDATE claude_messages SET created_at=? WHERE id=?",
                       [(stamps[0], prior_in), (stamps[0], prior_out),
                        (stamps[1], equal), (stamps[2], later)])
    assert register(env, "alpha", env.login).status_code == 200
    rows = env.http.get("/messages", headers=env.login).json()["messages"]
    assert {m["id"] for m in rows} == {equal, later}
    assert env.http.get("/messages?to_node=alpha", headers=env.login).json()["n"] == 1
    assert env.http.post(f"/messages/{prior_in}/read", headers=env.login).status_code == 403
    assert env.http.post(f"/messages/{equal}/read", headers=env.login).status_code == 200
    assert env.http.get("/messages", headers=env.root).json()["n"] == 4


def test_read_receipt_uses_recipient_start(env):
    assert register(env, "sender", env.login).status_code == 200
    key = send(env, "sender", "later", env.login).json()["id"]
    assert register(env, "later", env.join).status_code == 200
    # Still in this account's sent mail, but not the new recipient's to acknowledge.
    assert env.http.get("/messages", headers=env.login).json()["n"] == 1
    assert env.http.post(f"/messages/{key}/read", headers=env.login).status_code == 403
    with env.s._conn() as db:
        assert db.execute("SELECT read_at FROM claude_messages WHERE id=?", (key,)).fetchone()[0] is None


@pytest.mark.parametrize("column", ["created_at", "registered_at"])
def test_noncanonical_time(env, column):
    register(env, "alpha", env.login)
    key = send(env, "beta", "alpha", env.root).json()["id"]
    with env.s._conn() as db:
        if column == "created_at":
            db.execute("UPDATE claude_messages SET created_at='2099-01-01T00:00:00Z'")
        else:
            db.execute("UPDATE claude_peers SET registered_at='2020-01-01 00:00:00'")
    assert env.http.get("/messages", headers=env.login).json()["n"] == 0
    assert env.http.post(f"/messages/{key}/read", headers=env.login).status_code == 403


def test_prior_dm_retry(env):
    assert register(env, "alpha", env.login).status_code == 200
    body = {"from_node": "alpha", "to_node": "beta", "kind": "answer",
            "content": "first", "idempotency_key": "repeat"}

    def post(**changes):
        return env.http.post("/messages", headers=env.login, json={**body, **changes})

    sent = post()
    assert sent.status_code == 200 and post().json() == sent.json()
    conflict = post(content="different")
    assert conflict.status_code == 409
    assert conflict.json() == {"detail": "idempotency_key conflicts with an existing message"}
    assert env.http.delete("/peers/alpha", headers=env.login).status_code == 200
    assert register(env, "alpha", env.join).status_code == 200
    retry = post()
    assert retry.status_code == 409 and retry.content == conflict.content
    assert env.http.get("/messages", headers=env.login).json()["n"] == 0
    assert env.http.get("/messages", headers=env.root).json()["n"] == 1


@pytest.mark.parametrize("table", ["group", "channel"])
@pytest.mark.parametrize("kind", ["login", "join"])
def test_name_listed_before_its_cell_exists(env, kind, table):
    with env.s._conn() as db:
        if table == "group":
            db.execute("INSERT INTO group_members VALUES ('readers','later','admin','x')")
        else:
            db.execute("INSERT INTO channel_members(channel,peer,joined_at) VALUES ('topic','later','x')")
    assert register(env, "later", getattr(env, kind)).status_code == 403
    assert register(env, "free", getattr(env, kind)).status_code == 200
    assert register(env, "later", env.root).status_code == 200


@pytest.mark.parametrize("kind", ["login", "join"])
def test_member_returns_to_its_own_name(env, kind):
    assert register(env, "alpha", env.login).status_code == 200
    with env.s._conn() as db:
        db.execute("INSERT INTO group_members VALUES ('readers','alpha','admin','x')")
    assert env.http.delete("/peers/alpha", headers=env.login).status_code == 200
    assert register(env, "alpha", getattr(env, kind)).status_code == 200
