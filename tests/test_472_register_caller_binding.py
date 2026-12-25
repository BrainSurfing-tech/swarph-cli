"""#472 — the bundled gateway's POST /peers/register had ZERO caller binding.

`pip install swarph-cli && swarph gateway serve` stands up this gateway. Its
peers_register called _authorize and never _check_caller_binding, so any
per-peer-authenticated caller could register ANY name and be handed a freshly
minted credential for it. The deployed gateway (mesh-gateway #467b/#108) binds
the caller to req.name unconditionally, before the transaction. This ports that
one call, with the same field and site names so both trees' telemetry agrees.

The bundled gateway refuses a mismatch by default. MESH_CALLER_BINDING_ENFORCE=0
is the way back to the warn mode; a test that wants it sets it itself (conftest
strips the variable, so every other test here runs on the default).

Scope, stated: the shared (operator) token stays unbound (C2's documented
no-op; closure is C5).
"""
from __future__ import annotations

import ast
import atexit
import inspect
import logging
import os
import shutil
import sqlite3
import tempfile

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("jwt")

_TMP_DIRS: list[str] = []


def _cleanup_tmp_dirs() -> None:
    while _TMP_DIRS:
        shutil.rmtree(_TMP_DIRS.pop(), ignore_errors=True)


atexit.register(_cleanup_tmp_dirs)


@pytest.fixture(autouse=True)
def _clean_tmp_dirs_after_test():
    yield
    _cleanup_tmp_dirs()


def _load(monkeypatch, enforce=None):
    import importlib
    tmp_dir = tempfile.mkdtemp(prefix="swarph-472-")
    _TMP_DIRS.append(tmp_dir)
    monkeypatch.setenv("MESH_GATEWAY_TOKEN", "test-token")
    monkeypatch.setenv("MESH_DB_PATH", os.path.join(tmp_dir, "mesh.db"))
    if enforce is not None:
        monkeypatch.setenv("MESH_CALLER_BINDING_ENFORCE", enforce)
    from swarph_cli.gateway import server
    importlib.reload(server)
    return server


def _client(server):
    from fastapi.testclient import TestClient
    return TestClient(server.app)


def _register(client, name, token="test-token"):
    return client.post("/peers/register", headers={"Authorization": f"Bearer {token}"},
                       json={"name": name, "url": "http://x:8787", "capabilities": {}})


def _rows(server, sql, *args):
    with sqlite3.connect(server.DB_PATH) as c:
        return c.execute(sql, args).fetchall()


def _alpha(server, client):
    r = _register(client, "alpha-472")
    assert r.status_code == 200 and r.json()["peer_token"], r.text
    return r.json()["peer_token"]


# None is the default. Only "0" switches the check off, so a typo keeps it on.
@pytest.mark.parametrize("value", [None, "1", "true", "false", "off", ""])
def test_a_peer_token_cannot_register_ANOTHER_name_unless_0(monkeypatch, value):
    """The card's defect. Before: 200 and a freshly minted token for beta."""
    server = _load(monkeypatch, value)
    c = _client(server)
    tok = _alpha(server, c)
    r = _register(c, "beta-472", token=tok)
    assert r.status_code == 403, r.text
    assert "register_mint_target" in r.json()["detail"]
    assert _rows(server, "SELECT 1 FROM claude_peers WHERE name='beta-472'") == []
    assert _rows(server, "SELECT 1 FROM peer_tokens WHERE peer='beta-472'") == []


def test_warn_mode_records_the_mismatch(monkeypatch):
    """MESH_CALLER_BINDING_ENFORCE=0 (warn mode): the call proceeds, as everywhere
    C2 binds, but the mismatch is recorded."""
    server = _load(monkeypatch, "0")
    c = _client(server)
    tok = _alpha(server, c)
    assert _register(c, "gamma-472", token=tok).status_code == 200
    rows = _rows(server, "SELECT peer, metadata FROM peer_health_events "
                         "WHERE event_type='caller_binding_mismatch'")
    assert any(p == "alpha-472" and '"site": "peers_register_mint"' in m for p, m in rows), rows


def test_a_peer_can_still_re_register_ITSELF_by_default(monkeypatch):
    server = _load(monkeypatch)
    c = _client(server)
    tok = _alpha(server, c)
    r = _register(c, "alpha-472", token=tok)
    assert r.status_code == 200, r.text
    assert r.json()["token_status"] == "existing"


def test_two_cells_write_to_each_other_by_default(monkeypatch):
    """The first user's way: each cell writes under its own name, with its own token."""
    server = _load(monkeypatch)
    c = _client(server)
    tokens = {name: _register(c, name).json()["peer_token"] for name in ("alpha-472", "beta-472")}

    def send(token, sender, to):
        return c.post("/messages", headers={"Authorization": f"Bearer {token}"},
                      json={"from_node": sender, "to_node": to, "kind": "fyi", "content": "hello"})

    assert send(tokens["alpha-472"], "alpha-472", "beta-472").status_code == 200
    assert send(tokens["beta-472"], "beta-472", "alpha-472").status_code == 200
    assert send(tokens["alpha-472"], "beta-472", "alpha-472").status_code == 403
    assert _rows(server, "SELECT from_node, to_node FROM claude_messages ORDER BY id") == [
        ("alpha-472", "beta-472"), ("beta-472", "alpha-472")]


@pytest.mark.parametrize("value, says", [(None, "names are checked"), ("0", "names are NOT checked")])
def test_the_start_line_says_the_mode(monkeypatch, caplog, value, says):
    with caplog.at_level(logging.INFO, logger="mesh-gateway"):
        _load(monkeypatch, value)
    lines = [r.getMessage() for r in caplog.records if "names are" in r.getMessage()]
    assert len(lines) == 1 and says in lines[0], lines


def test_the_card_measurement_peers_register_calls_the_binder():
    """The card's own AST measurement: _check_caller_binding x0 on main."""
    from swarph_cli.gateway import server
    fn = ast.parse(inspect.getsource(server.peers_register))
    calls = [n.func.id for n in ast.walk(fn)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)]
    assert calls.count("_authorize") == 1
    assert calls.count("_check_caller_binding") >= 1
