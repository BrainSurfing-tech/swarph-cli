"""Device join through the packaged app, using only temporary state and loopback."""

import hashlib
import importlib
import json
import logging
import os
import secrets
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
jwt = pytest.importorskip("jwt")
pytest.importorskip("httpx")
pytest.importorskip("rfc8785")
from fastapi.testclient import TestClient

from swarph_cli import gateway

CREATE = "/join/requests"
PREVIEW = CREATE + "/preview"
DECIDE = CREATE + "/decision"
PICKUP = "/join/token"
LOOP = "127.0.0.1"


def auth(token):
    return {"Authorization": "Bearer " + token} if token else {}


def client(app, source=LOOP):
    async def local(scope, receive, send):
        await app(dict(scope, client=(source, 12345)), receive, send)

    return TestClient(local, base_url="http://" + LOOP)


def register(g, name):
    r = g.http.post("/peers/register", headers=auth(g.root),
                    json={"name": name, "url": "outbound-only://" + name})
    assert r.status_code == 200
    return r.json()["peer_token"]


@pytest.fixture
def g(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith(("MESH_", "SWARPH_", "LANE_", "META_EDGE_")):
            monkeypatch.delenv(key)
    root, admin = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    path = tmp_path / "mesh.db"
    for key, value in {
        "HOME": tmp_path, "USERPROFILE": tmp_path, "XDG_CONFIG_HOME": tmp_path / ".config",
        "MESH_DB_PATH": path, "LANES_DB_PATH": tmp_path / "lanes.db",
        "LANE_AUDIT_PATH": tmp_path / "audit", "MESH_GATEWAY_TOKEN": root,
        "MESH_GATEWAY_COMMANDER_TOKEN": admin, "NO_PROXY": LOOP, "no_proxy": LOOP,
    }.items():
        monkeypatch.setenv(key, str(value))
    # Import the startup code afresh without changing other suites' app or DB.
    for attr in ("lanes_control", "server"):
        key = gateway.__name__ + "." + attr
        monkeypatch.setitem(sys.modules, key, None)
        del sys.modules[key]
        monkeypatch.setattr(gateway, attr, None, raising=False)
        delattr(gateway, attr)
    s = importlib.import_module("swarph_cli.gateway.server")
    clock = SimpleNamespace(now=1800000000.25)
    monkeypatch.setattr(s.device_join, "time", SimpleNamespace(time=lambda: clock.now))
    with s._conn() as db, closing(client(s.app)) as http:
        env = SimpleNamespace(s=s, root=root, admin=admin, path=path, db=db, http=http, clock=clock)
        env.peer = register(env, "witness")
        yield env


def create(g, name="new-peer", http=None):
    from swarph_cli.commands import join

    r = (http or g.http).post(CREATE, json={"name": name})
    assert r.status_code == 201
    d = r.json()
    assert d["expires_in"] == 900 and d["interval"] == 5
    assert join._SECRET.fullmatch(d["device_code"]) and join._CODE.fullmatch(d["user_code"])
    return d


def decide(g, d, action="approve", witness="witness"):
    return g.http.post(DECIDE, headers=auth(g.root), json={
        "user_code": d["user_code"], "decision": action, "witness": witness,
    })


def approved(g, name="new-peer"):
    d = create(g, name)
    assert decide(g, d).json() == {"state": "approved"}
    return d


def poll(g, d, http=None):
    return (http or g.http).post(PICKUP, json={"device_code": d["device_code"]})


def error(r, status, code):
    assert (r.status_code, r.json()) == (status, {"error": code})
    if status == 429:
        assert int(r.headers["Retry-After"]) > 0


def who(g, token):
    return g.http.get("/whoami", headers=auth(token))


def test_join_and_secrecy(g, caplog):
    from swarph_cli.commands import join

    caplog.set_level(logging.DEBUG)
    d = create(g)
    body = {"user_code": d["user_code"]}
    assert g.http.post(PREVIEW, headers=auth(g.admin), json=body).json() == {
        "name": "new-peer", "state": "pending", "source": LOOP, "expires_at": g.clock.now + 900,
    }
    assert decide(g, d).status_code == 200
    error(g.http.post(PREVIEW, headers=auth(g.root), json=body), 404, "request_not_found")
    error(decide(g, d), 404, "request_not_found")
    for table in ("claude_peers", "peer_tokens"):
        assert g.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1
    r = poll(g, d)
    assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store"
    token = r.json()["peer_token"]
    assert join._SECRET.fullmatch(token)
    assert r.json() == dict(name="new-peer", peer_token=token, witness="witness",
                            registered_unratified=True)
    assert who(g, token).json() == dict(peer="new-peer", regime="per_peer_token",
                                        key_generation=1, is_root=False)
    assert tuple(g.db.execute(
        "SELECT ratified,url,capabilities FROM claude_peers WHERE name='new-peer'"
    ).fetchone()) == (0, "outbound-only://new-peer", "{}")
    assert g.db.execute("SELECT minted_via FROM peer_tokens WHERE peer='new-peer'").fetchone()[0] == "join"
    error(poll(g, d), 400, "already_redeemed")
    digests = tuple(g.db.execute("SELECT device_hash,user_hash FROM device_join_requests").fetchone())
    assert digests == tuple(hashlib.sha256(d[k].encode()).hexdigest() for k in ("device_code", "user_code"))
    wal = Path(str(g.path) + "-wal")
    disk = g.path.read_bytes() + (wal.read_bytes() if wal.exists() else b"")
    for raw in (d["user_code"], d["device_code"], token, g.root, g.admin, g.peer):
        assert raw.encode() not in disk and raw not in caplog.text


def test_malformed_bodies_private(g, caplog):
    canary = secrets.token_urlsafe(32)
    for path, key, status in ((CREATE, "name", 422), (PICKUP, "device_code", 400),
                              (PREVIEW, "user_code", 404), (DECIDE, "user_code", 404)):
        headers = auth(g.root) if path in (PREVIEW, DECIDE) else {}
        for r in (g.http.post(path, headers=headers, json={key: [canary]}),
                  g.http.post(path, headers=headers, content=b"{" + canary.encode())):
            assert r.status_code == status and canary not in r.text
    assert canary not in caplog.text


def test_polling(g):
    d = create(g)
    error(poll(g, d), 400, "authorization_pending")
    assert decide(g, d).status_code == 200
    g.clock.now += 4.25
    r = poll(g, d)
    error(r, 429, "slow_down")
    assert r.headers["Retry-After"] == "1"
    g.clock.now += .75
    assert poll(g, d).status_code == 200
    error(poll(g, d), 400, "already_redeemed")
    other = create(g, "other")
    error(poll(g, other), 400, "authorization_pending")
    error(poll(g, other), 429, "slow_down")
    assert decide(g, other, "refuse", None).json() == {"state": "refused"}
    error(poll(g, other), 400, "access_denied")
    error(decide(g, other), 404, "request_not_found")


def test_unknown_expiry_and_purge(g):
    unknown = dict(device_code="missing", user_code="missing")
    error(poll(g, unknown), 400, "invalid_grant")
    error(decide(g, unknown), 404, "request_not_found")
    refused = create(g)
    assert decide(g, refused, "refuse").status_code == 200
    pending, allowed = create(g), approved(g)
    g.clock.now += 900
    for d in (pending, allowed):
        error(poll(g, d), 400, "expired_token")
    error(decide(g, pending), 404, "request_not_found")
    error(g.http.post(PREVIEW, headers=auth(g.root), json=pending), 404, "request_not_found")
    g.clock.now += 86400 - 900
    create(g)
    error(poll(g, refused), 400, "invalid_grant")
    error(poll(g, pending), 400, "expired_token")
    g.clock.now += 900
    create(g)
    error(poll(g, pending), 400, "invalid_grant")


def test_name_ownership(g):
    for name in ("X", "a", "foo-", "hello\n", "a" * 65, [], None):
        error(g.http.post(CREATE, json={"name": name}), 422, "invalid_name")
    for name in ("commander", "witness"):
        error(g.http.post(CREATE, json={"name": name}), 409, "name_unavailable")
    before = create(g, "before")
    register(g, "before")
    error(decide(g, before), 409, "name_unavailable")
    late = approved(g, "late")
    existing = register(g, "late")
    error(poll(g, late), 400, "name_unavailable")
    assert who(g, existing).json()["peer"] == "late"
    first, second, third = approved(g), approved(g), create(g)
    assert poll(g, second).status_code == 200
    for d in (first, third):
        error(poll(g, d), 400, "name_unavailable")


def test_removed_peer_does_not_revive_a_losing_approval(g):
    loser, winner = approved(g), approved(g)
    assert poll(g, winner).status_code == 200
    assert g.http.delete("/peers/new-peer", headers=auth(g.root)).status_code == 200
    error(poll(g, loser), 400, "name_unavailable")


def test_removal_ends_older_requests_for_the_name(g):
    allowed, waiting = approved(g), create(g)
    register(g, "new-peer")
    assert g.http.delete("/peers/new-peer", headers=auth(g.root)).status_code == 200
    error(poll(g, allowed), 400, "name_unavailable")
    error(poll(g, waiting), 400, "name_unavailable")
    error(decide(g, waiting), 404, "request_not_found")
    assert not g.db.execute("SELECT 1 FROM claude_peers WHERE name='new-peer'").fetchone()
    assert poll(g, approved(g)).status_code == 200


def test_operator_and_witness(g):
    d = create(g)
    payload = dict(user_code=d["user_code"], decision="approve", witness="witness")
    for op in (g.root, g.admin):
        assert who(g, op).json() == dict(peer=None, regime="shared_token", key_generation=None, is_root=True)
    for token, status in ((None, 401), ("bad", 401), (g.peer, 403)):
        for path in (PREVIEW, DECIDE):
            assert g.http.post(path, headers=auth(token), json=payload).status_code == status
    register(g, "disabled")
    g.db.execute("UPDATE claude_peers SET enabled=0 WHERE name='disabled'")
    error(g.http.post(CREATE, json={"name": "disabled"}), 409, "name_unavailable")
    for name in (None, "disabled", "new-peer", "unknown"):
        error(decide(g, d, witness=name), 422, "invalid_witness")
    error(decide(g, d, "other"), 422, "invalid_decision")
    assert decide(g, d).status_code == 200


def test_non_operator_logins(g, monkeypatch):
    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    monkeypatch.setenv("META_EDGE_PUBLIC_KEY", pem.decode())
    d = create(g)
    payload = dict(user_code=d["user_code"], decision="approve", witness="witness")
    for purpose, kind in (("identity", "user_identity"), ("cell-join", "cell_join")):
        claims = dict(purpose=purpose, sub="subject", owner="owner", exp=int(time.time()) + 600,
                      iss=g.s.META_EDGE_ISSUER_DEFAULT, aud=g.s.META_EDGE_AUDIENCE_DEFAULT)
        token = jwt.encode(claims, key, algorithm="RS256")
        assert who(g, token).json() == dict(peer=None, regime=kind, key_generation=None, is_root=False)
        for path in (PREVIEW, DECIDE):
            assert g.http.post(path, headers=auth(token), json=payload).status_code == 403
    error(poll(g, d), 400, "authorization_pending")


def revoke(g, name):
    g.db.execute(
        "INSERT INTO peer_token_revocations(peer,key_generation,action,actor,created_at) "
        "VALUES (?,1,'revoke','self',CURRENT_TIMESTAMP)", (name,)
    )


def test_revoked_is_never_operator(g, monkeypatch):
    revoke(g, "witness")
    assert not g.s.MESH_REVOCATION_ENFORCE
    d = create(g)
    for enforce, status in ((False, 403), (True, 401)):
        monkeypatch.setattr(g.s, "MESH_REVOCATION_ENFORCE", enforce)
        r = who(g, g.peer)
        assert r.status_code == (401 if enforce else 200)
        if not enforce:
            assert r.json()["is_root"] is False
        for path in (PREVIEW, DECIDE):
            assert g.http.post(path, headers=auth(g.peer), json=d).status_code == status
    error(poll(g, d), 400, "authorization_pending")


def test_quota_by_connection(g):
    rows = [approved(g, f"peer-{i}") for i in range(5)]
    extra = g.http.post(CREATE, json={"name": "other"}, headers={"X-Forwarded-For": "127.0.0.2"})
    error(extra, 429, "too_many_requests")
    assert poll(g, rows[0]).status_code == 200
    for _ in range(5):
        d = create(g)
        assert decide(g, d, "refuse").status_code == 200
    r = g.http.post(CREATE, json={"name": "other"})
    error(r, 429, "too_many_requests")
    assert r.headers["Retry-After"] == "60"
    g.clock.now += 60
    create(g)


def test_global_quota(g):
    for i in range(1, 11):
        with closing(client(g.s.app, f"127.0.0.{i}")) as http:
            for _ in range(5):
                create(g, http=http)
    with closing(client(g.s.app, "127.0.0.11")) as http:
        r = http.post(CREATE, json={"name": "other"})
        error(r, 429, "too_many_requests")
        g.clock.now += 900
        create(g, http=http)


def test_redraw(g, monkeypatch):
    codes = iter("A" * 16 + "B" * 8)
    monkeypatch.setattr(g.s.device_join, "secrets", SimpleNamespace(
        choice=lambda alphabet: next(codes), token_urlsafe=secrets.token_urlsafe,
    ))
    assert create(g)["user_code"] == "AAAA-AAAA"
    assert create(g)["user_code"] == "BBBB-BBBB"


def test_fresh_cockpit(g, monkeypatch, capsys):
    from swarph_cli.commands import gateway as launcher

    assert g.db.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 12
    assert g.db.execute("SELECT COUNT(*) FROM device_join_requests").fetchone()[0] == 0
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    args = ["cockpit-credential", "mint", "--db", str(g.path)]
    assert launcher.run_gateway(args) == 0
    capsys.readouterr()
    assert g.db.execute("SELECT COUNT(*) FROM cockpit_credentials WHERE revoked_at IS NULL").fetchone()[0] == 1


def test_existing_db_and_rejoin(g):
    previous = register(g, "returning")
    g.db.execute("DROP TABLE device_join_requests")
    g.s._init_db()
    g.s._init_db()
    assert g.db.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 12
    assert who(g, previous).json()["peer"] == "returning"
    assert g.http.delete("/peers/returning", headers=auth(g.root)).status_code == 200
    assert who(g, previous).status_code == 401
    assert g.db.execute("SELECT MAX(key_generation) FROM peer_token_revocations "
                        "WHERE peer='returning'").fetchone()[0] == 1
    r = poll(g, approved(g, "returning"))
    assert who(g, r.json()["peer_token"]).json()["key_generation"] == 2
    assert g.http.delete("/peers/returning", headers=auth(g.root)).status_code == 200
    assert who(g, register(g, "returning")).json()["key_generation"] == 3


def test_atomic_pickup(g):
    d = approved(g)
    g.db.execute("CREATE TRIGGER stop_mint BEFORE INSERT ON peer_tokens "
                 "BEGIN SELECT RAISE(ABORT, 'fixture'); END")
    assert poll(g, d).status_code == 503
    assert not g.db.execute("SELECT 1 FROM claude_peers WHERE name='new-peer'").fetchone()
    g.db.execute("DROP TRIGGER stop_mint")
    assert poll(g, d).status_code == 200


def test_two_pickups(g):
    def pickup(d, start):
        with closing(client(g.s.app)) as http:
            start.wait(timeout=10)
            return poll(g, d, http)

    with ThreadPoolExecutor(max_workers=2) as pool:
        for i in range(20):
            g.clock.now += 61
            name = f"peer-{i}"
            d = approved(g, name)
            start = threading.Barrier(2)
            jobs = [pool.submit(pickup, d, start) for _ in range(2)]
            won, lost = sorted((j.result() for j in jobs), key=lambda r: r.status_code)
            assert won.status_code == 200 and won.json()["peer_token"]
            error(lost, 400, "already_redeemed")
            assert g.db.execute("SELECT COUNT(*) FROM claude_peers WHERE name=?", (name,)).fetchone()[0] == 1
            assert g.db.execute("SELECT COUNT(*) FROM peer_tokens WHERE peer=?", (name,)).fetchone()[0] == 1


def test_launcher_uses_socket_peer(g, monkeypatch):
    from swarph_cli.commands import gateway as launcher

    uvicorn = pytest.importorskip("uvicorn")
    seen = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(kw))
    assert launcher._serve(SimpleNamespace(db=None, token=g.root, host=LOOP, port=0)) == 0
    assert seen["proxy_headers"] is False


def join_with(monkeypatch, tmp_path, answers, host=LOOP):
    """Run join against scripted answers. An exception is raised at connect;
    a pair (step, exception) at request, getresponse or read."""
    from swarph_cli.commands import join

    monkeypatch.setenv("HOME", str(tmp_path))
    clock, sent, answers = [0.0], [], list(answers)
    monkeypatch.setattr(join.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(join.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))

    class Connection:
        def __init__(self, *_args, **_kwargs):
            pass

        def fail_at(self, step):
            if self.answer[0] == step:
                raise self.answer[1]

        def connect(self):
            self.answer = answers.pop(0) if len(answers) > 1 else answers[0]
            if isinstance(self.answer, Exception):
                raise self.answer

        def request(self, _method, path, *_rest):
            sent.append(path)
            self.fail_at("request")

        def getresponse(self):
            self.fail_at("getresponse")

            def read(_limit):
                self.fail_at("read")
                return json.dumps(self.answer[1]).encode()

            status, headers = (200, {}) if self.answer[0] == "read" else self.answer[::2]
            return SimpleNamespace(status=status, read=read,
                                   getheader=lambda name, default=None: headers.get(name, default))

        def close(self):
            pass

    monkeypatch.setattr(join.http.client, "HTTPConnection", Connection)
    return join.run_join([f"http://{host}:1", "--name", "new-peer"]), sent, clock[0]


CREATED = (201, {"device_code": "d" * 43, "user_code": "BCDF-GHJK", "expires_in": 900, "interval": 5}, {})
PENDING = (400, {"error": "authorization_pending"}, {})
DENIED = (400, {"error": "access_denied"}, {})


@pytest.mark.skipif(os.name == "nt", reason="join requires POSIX credential storage")
def test_join_waits_through_a_server_restart(monkeypatch, tmp_path, capsys):
    refused = ConnectionRefusedError()
    rc, sent, _ = join_with(monkeypatch, tmp_path, [CREATED, PENDING, refused, refused, PENDING, DENIED])
    assert rc == 1 and sent == [CREATE] + ["/join/token"] * 3  # nothing left while refused
    assert "access_denied" in capsys.readouterr().err


@pytest.mark.skipif(os.name == "nt", reason="join requires POSIX credential storage")
@pytest.mark.parametrize("gone", [[ConnectionRefusedError(), OSError("no IPv6 here")], [OSError("no IPv6 here"), ConnectionRefusedError()]])
def test_join_waits_through_a_restart_on_localhost_too(monkeypatch, tmp_path, capsys, gone):
    from swarph_cli.commands import join

    monkeypatch.setattr(join, "_resolve_loopback_ips", lambda *_: ["127.0.0.1", "::1"])  # one answer per address
    rc, sent, _ = join_with(monkeypatch, tmp_path, [CREATED, PENDING, *gone, PENDING, DENIED], host="localhost")
    assert rc == 1 and sent == [CREATE] + ["/join/token"] * 3
    assert "access_denied" in capsys.readouterr().err


@pytest.mark.skipif(os.name == "nt", reason="join requires POSIX credential storage")
def test_join_stops_when_the_server_stays_away(monkeypatch, tmp_path, capsys):
    rc, _, waited = join_with(monkeypatch, tmp_path, [CREATED, PENDING, ConnectionRefusedError()])
    assert rc == 1 and waited == 900
    assert "gateway request failed" in capsys.readouterr().err


@pytest.mark.skipif(os.name == "nt", reason="join requires POSIX credential storage")
@pytest.mark.parametrize("step", ["request", "getresponse", "read"])
@pytest.mark.parametrize("lost", [TimeoutError(), ConnectionResetError(), ConnectionRefusedError()])
def test_join_never_repeats_a_pickup_that_may_have_arrived(monkeypatch, tmp_path, step, lost):
    rc, sent, _ = join_with(monkeypatch, tmp_path, [CREATED, PENDING, (step, lost), PENDING])
    assert rc == 1 and sent == [CREATE] + ["/join/token"] * 2


@pytest.mark.skipif(os.name == "nt", reason="join requires POSIX credential storage")
def test_join_says_when_to_try_again(monkeypatch, tmp_path, capsys):
    rc, _, _ = join_with(monkeypatch, tmp_path, [(429, {"error": "slow_down"}, {"Retry-After": "61"})])
    assert rc == 1
    assert "try again in 2 min" in capsys.readouterr().err


@pytest.fixture
def loopback(g):
    uvicorn = pytest.importorskip("uvicorn")
    config = uvicorn.Config(g.s.app, proxy_headers=False, lifespan="off", log_config=None)
    server = uvicorn.Server(config)
    with socket.socket() as sock:
        sock.bind((LOOP, 0))
        url = f"http://{LOOP}:{sock.getsockname()[1]}"
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(.01)
            assert server.started
            yield url
        finally:
            server.should_exit = True
            thread.join(10)
            assert not thread.is_alive()


@pytest.mark.skipif(os.name == "nt", reason="join and mint require POSIX credential storage")
@pytest.mark.parametrize("credential", ["peer", "shared", "revoked"])
def test_loopback_readers(g, loopback, credential, monkeypatch, tmp_path, capsys, caplog):
    """Use real HTTP. For negative controls change only which key is presented."""
    from swarph_cli import ack_old
    from swarph_cli.commands import join, mesh, onboard, peer_rotate

    caplog.set_level(logging.INFO)
    monkeypatch.setattr(g.s, "MESH_REVOCATION_ENFORCE", True)
    monkeypatch.setattr(join, "_stdin_is_tty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "yes" if "Confirm" in prompt else "my answer")
    ok = credential == "peer"
    request = join._request
    codes = []

    def present(name, token):
        if credential == "revoked":
            revoke(g, name)
        return g.root if credential == "shared" else token

    def exchange(url, method, path, body=None, token=None, timeout=15, *, transport=None):
        if path == "/whoami":
            token = present("new-peer", token)
        result = request(url, method, path, body, token, timeout, transport=transport)
        if path == CREATE:
            status, created, _ = result
            assert status == 201
            codes.extend((created["device_code"], created["user_code"]))
            args = SimpleNamespace(code=created["user_code"], witness="witness", gateway=loopback,
                                   allow_unsafe_http=False, token_file=None, refuse=False)
            assert join.approve_join(args) == 0
        return result

    monkeypatch.setattr(join, "_request", exchange)
    rc = join.run_join([loopback, "--name", "new-peer"])
    output = capsys.readouterr()
    assert rc == (0 if ok else 1)
    if ok:
        assert "Code: " + codes[1] in output.out
        assert "name: new-peer" in output.out
        assert g.db.execute(
            "SELECT content FROM claude_messages WHERE from_node='new-peer' AND to_node='witness'"
        ).fetchone()[0].startswith("Handshake for new-peer")
    else:
        assert "authenticated identity check failed" in output.err
    path = tmp_path / ".config" / "swarph" / "new-peer.peer_token"
    assert path.stat().st_mode & 0o777 == 0o600
    token = path.read_text().strip()
    if credential == "shared":
        path.write_text(g.root + "\n")
    checked = path.read_text().strip()
    onboard.run_onboard(["new-peer", "--gateway", loopback, "--check"])
    report = capsys.readouterr().out
    # The identity rung can pass while ratification is still outstanding.
    assert ("[x] token identifies as this peer" if ok else "[ ] token identifies as this peer") in report
    url = join._gateway(loopback)[0]
    if ok:
        # The next step that join prints keeps the address join registered; --url still wins.
        step = ["new-peer", "--gateway", loopback, "--token-file", str(path), "--state-dir", str(tmp_path / "state")]
        for extra, address in ([], "outbound-only://new-peer"), (["--url", "http://box:1"], "http://box:1"):
            assert onboard.run_onboard(step + extra) == 0
            assert g.db.execute("SELECT url FROM claude_peers WHERE name='new-peer'").fetchone()[0] == address
        capsys.readouterr()
        assert peer_rotate._identity(url, checked) == ("new-peer", 1)
    else:
        with pytest.raises(peer_rotate.Refused):
            peer_rotate._identity(url, checked)
    result = ack_old.mark_read_old(self_name="new-peer", gateway=loopback, token_file=str(path))
    assert ("error" not in result) == ok
    get = mesh._http_get_json

    def check(url, token):
        assert url == loopback + "/whoami"
        return get(url, present("minted", token))

    monkeypatch.setattr(mesh, "_http_get_json", check)
    dest = tmp_path / "minted.token"
    rc = mesh.run_mesh(["mint", "minted", "--gateway", loopback, "--out", str(dest),
                        "--url", "outbound-only://minted"])
    output = capsys.readouterr()
    assert rc == (0 if ok else 1)
    if ok:
        assert "key_generation=1" in output.out
    else:
        assert "key generation could not be read" in output.err
    wal = Path(str(g.path) + "-wal")
    disk = g.path.read_bytes() + (wal.read_bytes() if wal.exists() else b"")
    for value in (*codes, token, dest.read_text().strip(), g.root):
        assert value and value not in caplog.text and value.encode() not in disk
