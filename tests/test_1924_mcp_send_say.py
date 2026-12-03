"""Exercise registered MCP writers against recording transports; no live peer or token."""
import asyncio
import json
import uuid
from urllib.parse import urlsplit

import pytest

from swarph_cli import local_proxy
from swarph_cli.commands import board, mcp_server as m


pytestmark = pytest.mark.skipif(m.mcp is None, reason="optional MCP SDK not installed")
DM = "swarph_dm_send"
SAY = "swarph_card_say"
SECRET = "ghp_" + "Ab" * 16
THREAD = "00000000-0000-4000-8000-000000000042"


@pytest.fixture(params=["direct", "proxy"])
def gateway(request, monkeypatch, tmp_path):
    writes = []
    card = {"id": 42, "assignee": "peer", "project_id": 8, "thread_uuid": THREAD}
    projects = [{"id": 8, "owner_orchestrator": "owner"}]
    reads = {"/board/cards/42": card, "/board/projects": projects,
             "/peers": {"peers": [{"name": "peer"}]}}

    def post(path, body, token):
        if path != "https://fixture/messages":
            pytest.fail(f"unexpected gateway write {path}")
        writes.append(body)
        return 201, {"id": 73}

    def get(path, token):
        return 200, reads[path.removeprefix("https://fixture")]

    def upstream(method, path, body=None, *, deadline):
        if method == "GET":
            return 200, reads[urlsplit(path).path]
        if method != "POST":
            pytest.fail(f"unexpected gateway method {method}")
        return post("https://fixture" + path, body, None)

    monkeypatch.setenv("SWARPH_SELF", "sender")
    if request.param == "direct":
        monkeypatch.delenv("SWARPH_PROXY_SOCKET", raising=False)
        monkeypatch.setattr(m, "_dm_session", lambda: ("sender", "https://fixture", "fake"))
        for module in (board, m._mesh):
            monkeypatch.setattr(module, "_http_get_json", get)
            monkeypatch.setattr(module, "_post_json", post)
    else:
        socket = tmp_path / "fake.sock"
        monkeypatch.setenv("SWARPH_PROXY_SOCKET", str(socket))
        reads["/whoami"] = {"peer": "sender"}
        proxy = local_proxy.Proxy(local_proxy.Config("sender", 42, "https://fixture",
                                  tmp_path / "absent", socket, tmp_path / "audit"), "fixture-token")
        monkeypatch.setattr(proxy, "call_gateway", upstream)
        monkeypatch.setattr(proxy, "audit", lambda *a: None)
        monkeypatch.setattr(local_proxy, "call", lambda _, verb, args: proxy.request(
            {"request_id": str(uuid.uuid4()), "verb": verb, "args": args}))
        monkeypatch.setattr(m, "_dm_session", lambda *a: pytest.fail("credential fallback"))
    return writes, card, projects


def call(name, **args):
    result = asyncio.run(m.mcp.call_tool(name, args))
    return result[1] if isinstance(result, tuple) else json.loads(result[0].text)


def test_dm_lands_once_redacted(gateway):
    writes, _, _ = gateway
    result = call(DM, to="peer", text="note " + SECRET, kind="question")
    assert result["id"] == 73
    assert len(writes) == 1
    body = writes[0]
    assert SECRET not in body["content"] and "REDACTED" in body["content"]
    assert body == {"from_node": "sender", "to_node": "peer", "kind": "question",
                    "content": body["content"]}


@pytest.mark.parametrize("recipient", ["assignee", "owner", "unresolved", "threadless"])
def test_card_uses_cli_recipient_and_thread(gateway, recipient):
    writes, card, projects = gateway
    if recipient in ("owner", "unresolved"):
        card["assignee"] = None
    if recipient == "unresolved":
        projects.clear()
    if recipient == "threadless":
        card["thread_uuid"] = None
    result = call(SAY, card_id=42, text=SECRET, kind="status")
    if recipient in ("unresolved", "threadless"):
        assert result.get("error") and not writes
    else:
        assert result["id"] == 73
        assert len(writes) == 1
        body = writes[0]
        assert SECRET not in body["content"] and "REDACTED" in body["content"]
        assert body == {"from_node": "sender", "to_node": "owner" if recipient == "owner" else "peer",
                        "kind": "status", "thread_id": THREAD, "content": body["content"]}


@pytest.mark.parametrize("to,why", [("peer,owner", "one peer"), ("sender", "own sender"),
                                    ("absent", "not a registered peer")])
def test_recipient_refusals_do_not_send(gateway, to, why):
    writes, _, _ = gateway
    result = call(DM, to=to, text="hello", kind="fyi")
    assert why in result["error"]
    assert not writes


def test_list_recipient_is_not_coerced(gateway):
    from mcp.server.fastmcp.exceptions import ToolError

    with pytest.raises(ToolError, match="string"):
        call(DM, to=["peer", "owner"], text="hello", kind="fyi")
    assert not gateway[0]


@pytest.mark.parametrize("kind", ["status", "question", "answer", "unblock", "fyi"])
def test_five_kinds_and_literal_text(gateway, kind):
    writes, _, _ = gateway
    result = call(DM, to="peer", text="@literal-file-name", kind=kind)
    assert result["id"] == 73 and len(writes) == 1
    assert writes[0]["kind"] == kind and writes[0]["content"] == "@literal-file-name"


def test_unavailable_registry_retains_cli_typo_check_semantics(gateway, monkeypatch):
    writes, _, _ = gateway
    if m._proxy_mode():
        original = local_proxy.call
        def registry_down(socket, verb, args):
            if verb == "mesh.peers":
                return {"ok": False, "error": "upstream_error", "status": 503}
            return original(socket, verb, args)
        monkeypatch.setattr(local_proxy, "call", registry_down)
    else:
        monkeypatch.setattr(m._mesh, "_http_get_json", lambda *a: (503, {}))
    assert call(DM, to="peer", text="note", kind="fyi")["id"] == 73
    assert len(writes) == 1


@pytest.mark.parametrize("tool,target", [(DM, {"to": "peer"}), (SAY, {"card_id": 42})])
@pytest.mark.parametrize("text,kind,why", [("hello", "other", "kind"), ("  ", "fyi", "text")])
def test_bad_message_does_not_post(gateway, tool, target, text, kind, why):
    assert why in call(tool, **target, text=text, kind=kind)["error"]
    assert not gateway[0]


@pytest.mark.parametrize("tool,target", [(DM, {"to": "peer"}), (SAY, {"card_id": 42})])
def test_proxy_denial_never_uses_direct_credentials(monkeypatch, tmp_path, tool, target):
    monkeypatch.setenv("SWARPH_PROXY_SOCKET", str(tmp_path / "fake.sock"))
    monkeypatch.setattr(m, "_dm_session", lambda *a: pytest.fail("credential fallback"))
    monkeypatch.setattr(local_proxy, "call", lambda *a: {"ok": False, "error": "peer_not_allowed"})
    assert "peer_not_allowed" in call(tool, **target, text="hello", kind="fyi")["error"]
