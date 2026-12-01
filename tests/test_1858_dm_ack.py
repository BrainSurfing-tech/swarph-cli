"""Verify one-ID acknowledgement and reply preflight at the gateway boundary."""

import json
from urllib.parse import urlsplit

import pytest

from swarph_cli import local_proxy
from swarph_cli.commands import mcp_server, mesh
from swarph_cli.proxy_routes import route_for


NOW = "2026-12-01T10:00:00+00:00"
PUSH_ID, OTHER_ID, FOREIGN_ID = 17, 18, 19


class Gateway:
    def __init__(self):
        self.unread = {PUSH_ID, OTHER_ID, FOREIGN_ID}
        self.inbound = [
            {"id": PUSH_ID, "from_node": "exec-dispatcher"},
            {"id": OTHER_ID, "from_node": "other-peer"},
        ]
        self.requests = []

    def handle(self, method, url, body=None):
        path = urlsplit(url).path
        self.requests.append((method, path, body))
        if (method, path) == ("GET", "/whoami"):
            return 200, {"peer": "local-cell", "is_root": False}
        if (method, path) == ("GET", "/messages"):
            return 200, {"messages": self.inbound}
        if (method, path) == ("POST", "/messages"):
            return 403, {"detail": "push-only service"}
        if (method, path) == ("POST", "/messages/read"):
            ids = body["ids"]
            marked = [i for i in ids if i != FOREIGN_ID and i in self.unread]
            self.unread.difference_update(marked)
            return 200, {"ids": marked, "skipped": [i for i in ids if i not in marked], "read_at": NOW}
        if method == "POST" and path.endswith("/read"):
            i = int(path.split("/")[2])
            if i == FOREIGN_ID or i not in self.unread:
                return 404, {"detail": "message not found or already read"}
            self.unread.remove(i)
            return 200, {"id": i, "read_at": NOW}
        raise AssertionError((method, path))


@pytest.fixture(params=["cli", "mcp", "mcp-proxy"])
def client(request, monkeypatch, tmp_path, capsys):
    gateway = Gateway()
    monkeypatch.setenv("SWARPH_SELF", "local-cell")
    monkeypatch.setenv("MESH_GATEWAY_URL", "http://local-fake")
    monkeypatch.setattr(mesh, "_resolve_token", lambda *_args: "test-placeholder")
    monkeypatch.setattr(mesh, "_http_get_json", lambda url, _token: gateway.handle("GET", url))
    monkeypatch.setattr(mesh, "_post_json", lambda url, body, _token: gateway.handle("POST", url, body))
    if request.param == "mcp-proxy":
        monkeypatch.setenv("SWARPH_PROXY_SOCKET", str((tmp_path / "fake.sock").resolve()))

        def call(_path, verb, args):
            method, url, body = route_for(verb, args, "local-cell")
            status, payload = gateway.handle(method, url, body)
            if status < 300:
                return {"ok": True, "status": status, "body": payload}
            return {"ok": False, "status": status, "error": "upstream_error"}

        monkeypatch.setattr(local_proxy, "call", call)
        monkeypatch.setattr(mesh, "_resolve_token", lambda *_: pytest.fail("proxy must not resolve a token"))

    def ack(i):
        if request.param != "cli":
            func = mcp_server.swarph_dm_ack if mcp_server.mcp else mcp_server._dm_ack
            return func(i)
        rc = mesh.run_mesh(["ack", str(i), "--json"])
        captured = capsys.readouterr()
        return {"error": captured.err} if rc else json.loads(captured.out)

    def reply(i):
        if request.param != "cli":
            return mcp_server._dm_reply(i, "fixture reply")
        rc = mesh.run_mesh(["reply", str(i), "--content", "fixture reply"])
        captured = capsys.readouterr()
        return {"error": captured.err} if rc else {"ok": True}

    return gateway, ack, reply


def test_ack_marks_only_requested_id_without_reply(client):
    gateway, ack, _ = client
    result = ack(PUSH_ID)
    assert result["acked"] == PUSH_ID
    assert gateway.unread == {OTHER_ID, FOREIGN_ID}
    assert gateway.requests[-1] in [
        ("POST", f"/messages/{PUSH_ID}/read", {}),
        ("POST", "/messages/read", {"ids": [PUSH_ID]}),
    ]
    assert sum(method == "POST" for method, *_ in gateway.requests) == 1


def test_ack_of_nonparticipant_reports_404(client):
    gateway, ack, _ = client
    result = ack(FOREIGN_ID)
    assert "404" in result["error"]
    assert "acked" not in result
    assert gateway.unread == {PUSH_ID, OTHER_ID, FOREIGN_ID}


def test_push_only_reply_refusal_points_to_ack_without_read_or_retry(client):
    gateway, _, reply = client
    result = reply(PUSH_ID)
    posts = [(path, body.get("to_node")) for method, path, body in gateway.requests if method == "POST"]
    assert posts == [("/messages", "exec-dispatcher")]
    assert "403" in result["error"]
    assert "swarph_dm_ack" in result["error"]
    assert f"swarph mesh ack {PUSH_ID}" in result["error"]
    assert gateway.unread == {PUSH_ID, OTHER_ID, FOREIGN_ID}
