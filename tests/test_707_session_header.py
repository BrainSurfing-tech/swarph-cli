"""Card #707: every message says which session wrote it (X-Swarph-Session)."""
import ast
import functools
import importlib
import json
import os
import pathlib
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from swarph_cli import session_header
from swarph_cli.main import main

SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "swarph_cli"
REPO = SRC.parents[1]
HEADER = "X-Swarph-Session"
SHAPE = re.compile(r"[A-Za-z0-9._:-]{1,128}")
PROC = re.compile(r"proc:[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


class _Standin(BaseHTTPRequestHandler):
    """A gateway that writes down every request and says yes."""

    def _answer(self):
        size = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(size) or b"{}")
        self.server.seen.append((self.command, self.path, self.headers.get_all(HEADER) or [], body))
        path = self.path.split("?")[0]
        if self.server.redirect_to and self.command == "POST":
            self.send_response(302)
            self.send_header("Location", self.server.redirect_to + self.path)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.command == "GET" and path == "/peers":
            out = {"peers": [{"name": n, "enabled": True} for n in ("cell-a", "cell-b", "cell-c")]}
        elif self.command == "GET" and path == "/messages":
            out = {"messages": [{"id": 5, "from_node": "cell-c", "to_node": "cell-b", "kind": "question",
                                 "content": "q", "created_at": "2026-01-01T00:00:00", "read_at": None}]}
        elif self.command == "GET" and path.startswith("/board/cards/"):
            out = {"id": 7, "project_id": 1, "title": "t", "stage": "build", "assignee": "cell-c",
                   "thread_uuid": "0b5a2f0e-1111-4222-8333-444455556666"}
        elif path == "/messages":
            out = {"id": 99, "from_node": "cell-b", "to_node": body.get("to_node"), "kind": body.get("kind"),
                   "thread_id": body.get("thread_id"), "created_at": "2026-01-01T00:00:00"}
        else:
            out = {"id": 3, "status": "closed", "closed_by": "cell-b", "close_outcome": "pass"}
        raw = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = do_PATCH = _answer

    def log_message(self, *args):
        pass


def _start():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Standin)
    server.seen, server.redirect_to = [], None
    server.url = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def gateway(monkeypatch, tmp_path):
    server = _start()
    for name in session_header.ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("MESH_GATEWAY_URL", server.url)
    monkeypatch.setenv("MESH_GATEWAY_TOKEN", "made-up-for-cell-b")
    monkeypatch.setenv("SWARPH_SELF", "cell-b")
    monkeypatch.setenv("NO_PROXY", "*")
    yield server
    server.shutdown()
    server.server_close()


def _writes(server, path="/messages"):
    return [(values, body) for method, p, values, body in server.seen
            if method == "POST" and p.split("?")[0] == path]


# --- the value -------------------------------------------------------------

@pytest.mark.parametrize("name", session_header.ENV_NAMES)
def test_the_harness_session_is_the_value(monkeypatch, name):
    for other in session_header.ENV_NAMES:
        monkeypatch.delenv(other, raising=False)
    monkeypatch.setenv(name, "sess-1.2:3_4")
    assert session_header.session_id() == "sess-1.2:3_4"


@pytest.mark.parametrize("bad", ["", " ", "a b", "a\r\nX-Other: 1", "a\n", "é", "a/b", "x" * 129])
def test_a_value_that_is_no_session_id_is_skipped_not_repaired(monkeypatch, bad):
    for name in session_header.ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", bad)
    assert PROC.fullmatch(session_header.session_id())
    monkeypatch.setenv("GROK_SESSION_ID", "x" * 128)
    assert session_header.session_id() == "x" * 128


def test_the_value_does_not_move_with_name_or_token(monkeypatch):
    for name in session_header.ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    first = session_header.session_id()
    for name, value in (("SWARPH_SELF", "cell-z"), ("MESH_GATEWAY_TOKEN", "made-up-other"),
                        ("MESH_GATEWAY_TOKEN_FILE", "/nowhere/cell-z.peer_token")):
        monkeypatch.setenv(name, value)
    assert session_header.session_id() == first
    assert PROC.fullmatch(first) and SHAPE.fullmatch(first)


# --- the commands, against a stand-in server ---------------------------------

def _mcp(function, *args):
    def call():
        from swarph_cli.commands import mcp_server
        out = getattr(mcp_server, function)(*args)
        assert "error" not in out, out
        return 0
    return call


COMMANDS = {
    "mesh send": (["mesh", "send", "cell-c", "--as", "cell-b", "--kind", "fyi", "--content", "x"], "/messages"),
    "mesh reply": (["mesh", "reply", "5", "--as", "cell-b", "--content", "x"], "/messages"),
    "board cards say": (["board", "cards", "say", "7", "--as", "cell-b", "--content", "x"], "/messages"),
    "channel post": (["channel", "post", "room", "--as", "cell-b", "--content", "x"], "/messages"),
    "obligation close": (["board", "obligations", "close", "3", "--as", "cell-b", "--outcome", "pass",
                          "--evidence", "PASS made up"], "/board/obligations/3/close"),
    "mcp send": (_mcp("_dm_send", "cell-c", "x", "fyi"), "/messages"),
    "mcp reply": (_mcp("_dm_reply", 5, "x"), "/messages"),
    "mcp card say": (_mcp("_card_say", 7, "x", "fyi"), "/messages"),
}


@pytest.mark.parametrize("command", COMMANDS)
def test_the_command_says_which_session_wrote(gateway, monkeypatch, command):
    act, path = COMMANDS[command]
    seen = []
    # cell A's session works under cell B's name and token, then B's own does
    for session in ("session-of-a", "session-of-b", None):
        if session is None:
            monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
        else:
            monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
        gateway.seen.clear()
        assert (act() if callable(act) else main(act)) in (0, None)
        [(values, body)] = _writes(gateway, path)
        assert len(values) == 1
        assert body.get("from_node", "cell-b") == "cell-b"
        seen.append(values[0])
    assert seen[:2] == ["session-of-a", "session-of-b"]
    assert PROC.fullmatch(seen[2])


def test_two_processes_without_a_harness_differ(gateway):
    env = {k: v for k, v in os.environ.items() if k not in session_header.ENV_NAMES}
    for _ in range(2):
        done = subprocess.run([sys.executable, "-m", "swarph_cli.main", *COMMANDS["mesh send"][0]],
                              env=env, capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
    first, second = (values[0] for values, _ in _writes(gateway))
    assert PROC.fullmatch(first) and PROC.fullmatch(second) and first != second


# --- the writers that build their own request --------------------------------

def _roster(server):
    from swarph_cli.commands.roster import _post_message
    assert _post_message(server.url, "made-up", "commander", "x")


def _stall(server):
    from swarph_cli.stall_alert import _request
    _request("POST", f"{server.url}/messages", "made-up", {"content": "x"})


def _operator(server):
    from swarph_cli.operator.api import request_json
    request_json("POST", f"{server.url}/messages", "made-up", {"content": "x"})


def _join(server):
    from urllib.parse import urlsplit
    from swarph_cli.commands.join import _request
    _request(urlsplit(server.url), "POST", "/messages", {"content": "x"}, "made-up")


def _proxy(server):
    if os.name == "nt":
        pytest.skip("the proxy is POSIX only")
    from swarph_cli.local_proxy import Config, Proxy
    nowhere = pathlib.Path("/nowhere")
    Proxy(Config("cell-b", 1, server.url, nowhere, nowhere, nowhere, allow_loopback_tcp=True),
          "made-up").call_gateway("POST", "/messages", {"content": "x"})


def _mesh_post(server):
    from swarph_cli.commands.mesh import _post_json
    assert _post_json(f"{server.url}/messages", {"content": "x"}, "made-up")[0] == 200


# Every function that puts a message on the wire, and a call of it.
TRANSPORTS = {
    "commands.mesh:_post_json": _mesh_post,
    "commands.roster:_post_message": _roster,
    "stall_alert:_request": _stall,
    "operator.api:request_json": _operator,
    "commands.join:_request": _join,
    "local_proxy:Proxy.call_gateway": _proxy,
}


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_every_transport_carries_the_header(gateway, monkeypatch, transport):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-of-a")
    TRANSPORTS[transport](gateway)
    assert [values for values, _ in _writes(gateway)] == [["session-of-a"]]


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_a_redirect_does_not_take_the_header_elsewhere(gateway, monkeypatch, transport):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-of-a")
    other = _start()
    gateway.redirect_to = other.url
    try:
        TRANSPORTS[transport](gateway)
    except Exception:  # refusing the redirect is fine as well
        pass
    finally:
        other.shutdown()
        other.server_close()
    assert [values for values, _ in _writes(gateway)] == [["session-of-a"]]
    assert all(values == [] for _, _, values, _ in other.seen)


# --- the list of writers -----------------------------------------------------

_MESH = "commands.mesh:_post_json"
_STALL = "stall_alert:_request"
_OPERATOR = "operator.api:request_json"

# A place that names /messages or /posts and writes there:
# (file, function, text) -> (the call it makes, the transport that call is).
WRITERS = {
    ("commands/board.py", "_run_cards_say", "/messages"): ("_post_json", _MESH),
    ("commands/board.py", "_run_cards_say", "/posts"): ("_post_json", _MESH),
    ("commands/channel.py", "_run_post", "/messages"): ("post_json", _MESH),
    ("commands/committee.py", "_run_post", "/posts"): ("post_json", _MESH),
    ("commands/event.py", "_post_channel", "/messages"): ("post_json", _MESH),
    ("commands/join.py", "run_join", "/messages"): ("_request", "commands.join:_request"),
    ("commands/mcp_server.py", "_dm_send", "/messages"): ("_mesh._post_json", _MESH),
    ("commands/mcp_server.py", "_dm_reply", "/messages"): ("_mesh._post_json", _MESH),
    ("commands/mcp_server.py", "_card_say", "/messages"): ("board._post_json", _MESH),
    ("commands/mesh.py", "_run_send", "/messages"): ("_post_json", _MESH),
    ("commands/mesh.py", "_run_reply", "/messages"): ("_post_json", _MESH),
    ("commands/mesh.py", "_send_delivery_failure_alert", "/messages"): ("_post_json", _MESH),
    ("commands/mesh.py", "_alert_channel_deaf", "/messages"): ("_post_json", _MESH),
    ("commands/roster.py", "_post_message", "/messages"): (
        "add_session_header", "session_header:add_session_header"),  # is its own transport
    ("commands/skunkworks.py", "_default_post_card.post", "/messages"): ("_post_json", _MESH),
    ("commands/sweep.py", "run_sweep", "/messages"): ("http_post", _MESH),
    ("commands/triage.py", "run_triage.dm_sender", "/messages"): ("http_post", _MESH),
    ("commands/watchdog.py", "_dm_wake", "/messages"): ("_post_json", _MESH),
    ("dreaming/consolidate.py", "notify", "/messages"): ("_post_json", _MESH),
    ("dreaming/notify.py", "_post_to_card", "/messages"): ("_post_json", _MESH),
    ("operator/cli.py", "run_verb", "/messages"): ("_api", _OPERATOR),
    ("peer_service_reply.py", "MeshGatewayReplyTransport.send", "/messages"): ("_post_json", _MESH),
    ("stall_alert.py", "send_stall_alert_routed", "/messages"): ("_request", _STALL),
    ("stall_alert.py", "send_stall_alert", "/messages"): ("_request", _STALL),
    ("triage/backend.py", "BoardBackend.append", "/messages"): ("self._http_post", _MESH),
    ("proxy_routes.py", "route_for", "/messages"): (None, "local_proxy:Proxy.call_gateway"),  # returns the route
}

# Writers that send no header, each with its reason. None speaks to the gateway.
WITHOUT_HEADER = {
    ("bench/backends.py", "", "/v1/messages"): "the Anthropic API, not the gateway",
    ("bench/providers.py", "_check", "/v1/messages"): "the Anthropic API, not the gateway",
}

# Places that name the route and write nothing.
READERS = {
    ("ack_old.py", "mark_read_old.read", "/messages?"),
    ("commands/channel.py", "_read_url", "/messages?channel="),
    ("commands/daemon.py", "_drain_iteration", "/messages?to="),
    ("commands/mcp_server.py", "_dm_thread", "/messages?thread_id="),
    ("commands/mcp_server.py", "_dm_unread", "/messages?to="),
    ("commands/mesh.py", "_run_inbox", "/messages?"),
    ("commands/mesh.py", "_run_mint", "/messages?to="),
    ("commands/mesh.py", "_find_inbox_message", "/messages?to_node="),
    ("commands/mesh.py", "_poll_channel_subscriptions_inner", "/messages?"),
    ("commands/mesh.py", "_monitor_iteration._poll", "/messages?"),
    ("commands/watchdog.py", "_gateway_unread_via_list", "/messages"),
    ("operator/cli.py", "run_verb", "/messages?channel="),
    ("operator/cli.py", "run_verb", "/messages?to_node="),
    ("proxy_monitor.py", "_private_transport.request", "/messages"),  # renames a query field
    ("query_filters.py", "", "/messages"),  # the table of query fields
}

# These take the poster as an argument; this is where they are given it.
INJECTED = {
    "commands/sweep.py": "http_post=_mesh._post_json",
    "commands/triage.py": "http_post=_mesh._post_json",
    "triage/backend.py": "http_post=_mesh._post_json",  # in commands/triage.py
}

_ROUTE = re.compile(r"/(messages|posts)(\?|$)")
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _dotted(node):
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    return node.id if isinstance(node, ast.Name) else "?"


def _places(text):
    """(function, text) -> the names called in that function, for every string
    in the source that names one of the two routes. Docstrings do not count."""
    found = {}

    def walk(node, names, calls):
        if isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
            names = (*names, node.name)
            if isinstance(node, _FUNCTIONS):
                calls = {_dotted(n.func) for n in ast.walk(node) if isinstance(n, ast.Call)}
        body = getattr(node, "body", None)
        for child in ast.iter_child_nodes(node):
            if (isinstance(body, list) and body and child is body[0] and isinstance(child, ast.Expr)
                    and isinstance(child.value, ast.Constant)):
                continue
            walk(child, names, calls)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _ROUTE.search(node.value):
            found[".".join(names), node.value] = calls

    walk(ast.parse(text), (), set())
    return found


@functools.lru_cache(maxsize=None)
def _package():
    out = {}
    for path in sorted(SRC.rglob("*.py")):
        name = path.relative_to(SRC).as_posix()
        if name.startswith("gateway/"):  # the server side of these routes
            continue
        for (function, text), calls in _places(path.read_text(encoding="utf-8-sig")).items():
            out[name, function, text] = calls
    return out


def _object(spec):
    module, _, path = spec.partition(":")
    found = importlib.import_module(f"swarph_cli.{module}")
    for part in path.split("."):
        found = getattr(found, part)
    return found


def _called(file, name):
    """The object a name in that file stands for, module-level or imported in a function."""
    first, *rest = name.split(".")
    module = importlib.import_module("swarph_cli." + file[:-3].replace("/", "."))
    found = getattr(module, first, None)
    if found is None:
        for node in ast.walk(ast.parse((SRC / file).read_text(encoding="utf-8-sig"))):
            if isinstance(node, ast.ImportFrom) and first in {a.asname or a.name for a in node.names}:
                real = next(a.name for a in node.names if (a.asname or a.name) == first)
                home = importlib.import_module("." * node.level + (node.module or ""), module.__package__)
                found = getattr(home, real, None) or importlib.import_module(f"{home.__name__}.{real}")
    for part in rest:
        found = getattr(found, part)
    return found


def test_the_list_holds_every_place_that_names_the_routes():
    named = set(WRITERS) | set(WITHOUT_HEADER) | READERS
    found = set(_package())
    assert found - named == set(), "a new writer: give it a transport with the header, or a reason"
    assert named - found == set(), "no longer in the source"
    assert all(reason.strip() for reason in WITHOUT_HEADER.values())


@pytest.mark.parametrize("place", WRITERS, ids="-".join)
def test_every_writer_uses_a_transport_with_the_header(place):
    file, _, _ = place
    name, transport = WRITERS[place]
    assert transport in TRANSPORTS or transport == "session_header:add_session_header"
    if name is None:
        return
    assert name in _package()[place]
    if file in INJECTED:
        given = (SRC / "commands/triage.py" if file == "triage/backend.py" else SRC / file)
        assert INJECTED[file] in given.read_text(encoding="utf-8")
    elif name == "_api":
        from swarph_cli.operator import api, cli
        assert cli.request_json is api.request_json
    else:
        assert _called(file, name) is _object(transport)


def test_the_list_would_notice_a_new_writer():
    text = 'def late():\n    """POST /messages"""\n    urlopen(base + "/messages", data)\n'
    assert _places(text) == {("late", "/messages"): {"urlopen"}}


def test_nothing_but_python_writes_a_message():
    """Hooks and plugins in other languages would escape the list above."""
    route = re.compile(r"/(messages|posts)\b(?!/read)")
    for root in (SRC, REPO / "plugins", REPO / "scripts"):
        for path in root.rglob("*"):
            if path.suffix in {".sh", ".ps1", ".cmd", ".bat", ".js", ".mjs", ".ts", ".tsx"}:
                assert not route.search(path.read_text(encoding="utf-8", errors="replace")), path
