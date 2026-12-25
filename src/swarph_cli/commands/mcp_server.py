"""``swarph mcp-server`` — Door 1 of the swarph reach strategy.

Runs an MCP (stdio) server that exposes the swarph capabilities as MCP
tools, so any MCP host (Claude Desktop, Cursor, a future OpenClaw service)
can mount it and its AI gets the swarph toolbelt — discover + install
capabilities with no human CLI use.

A host mounts it with a stdio server entry, e.g. in ``.mcp.json`` /
``claude_desktop_config.json``::

    {"mcpServers": {"swarph": {"command": "swarph",
                               "args": ["mcp-server"]}}}

    Host environment supplies ``MESH_GATEWAY_URL``, ``SWARPH_BRAIN_MCP``, and
    ``SWARPH_SELF`` (#578, card #1499). DM tools refuse when ``SWARPH_SELF`` is unset.
    Alternatively, ``SWARPH_PROXY_SOCKET`` selects credential-free local proxy
    mode: no gateway URL is needed and the proxy supplies the peer identity.

Each tool is backed by a plain, unit-testable helper so the
tool LOGIC is tested without spinning up the stdio transport:

* ``swarph_search(query)``           → :func:`_search` — metaedge.surf semantic search.
* ``swarph_add(uri)``                → :func:`_add`    — trust-gated + scanned install.
* ``swarph_describe(uri)``           → :func:`_describe` — parse a URI, no install.
* ``swarph_codegraph_query(query)``  → :func:`_codegraph_query` — structural code
  search (definitions + call sites) over the local codegraph index.
* ``swarph_memory_navigate(op, ...)`` → :func:`_memory_navigate` — deterministic
  OKF memory navigation (get/list/links) over gbrain.
* ``swarph_timeline_navigate(op, ...)`` → :func:`_timeline_navigate` — deterministic
  OKF temporal navigation (range/around/since) over the git-backed timeline.
* ``swarph_dm_unread/send/reply/ack/thread`` — scoped DM reads, sends and acknowledgement.
* ``swarph_card_say`` — post a message onto one board card.
* ``swarph_ask_commander(question, options, card)`` → :func:`_ask_commander` — propose
  a decision (type=decision only) to the commander queue (card #1481, phase 1).

The MCP Python SDK (``mcp``) is an OPTIONAL extra. :func:`run_mcp_server`
fails gracefully with a ``pip install swarph-cli[mcp]`` hint when it's absent;
the helpers themselves carry no MCP dependency, so they (and their tests) run
without the SDK installed.
"""

from __future__ import annotations

import argparse
import datetime
import importlib.metadata
import inspect
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

from swarph_cli import identity, proxy_routes
from swarph_cli.ack_old import mark_read_old as _dm_mark_read_old
from swarph_cli.commands import add
from swarph_cli.commands import codegraph
from swarph_cli.commands import board, brain_ask, commander, memory, timeline
from swarph_cli.commands import mesh as _mesh
from swarph_cli import gateway_default
from swarph_cli.gateway_default import env_gateway
from swarph_cli.redact import encode_outbound_json, redact_text

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

#: Default search face. Overridable via ``SWARPH_METAEDGE_URL`` or the
#: ``--metaedge-url`` flag.
_DEFAULT_METAEDGE_URL = "https://metaedge.surf"

#: Module-level URL the FastMCP tool wrappers read. ``run_mcp_server`` sets
#: this from env / ``--metaedge-url`` before ``mcp.run()`` so a single source
#: of truth feeds every ``swarph_search`` call.
_METAEDGE_URL = os.environ.get("SWARPH_METAEDGE_URL", _DEFAULT_METAEDGE_URL)

#: Module-level local codegraph index path the FastMCP tool wrapper reads.
#: Overridable via ``SWARPH_CODEGRAPH_INDEX`` (mirrors ``codegraph.DEFAULT_INDEX``).
_CODEGRAPH_INDEX = os.path.expanduser(
    os.environ.get("SWARPH_CODEGRAPH_INDEX", "~/.swarph/codegraph/index.db")
)


def _metaedge_token() -> str | None:
    """Optional bearer token for the search face (``SWARPH_METAEDGE_TOKEN``)."""
    return os.environ.get("SWARPH_METAEDGE_TOKEN") or None


# --------------------------------------------------------------------------- #
# Tool logic — plain helpers (no MCP dependency)
# --------------------------------------------------------------------------- #


def _search(query: str, *, url: str, token: str | None = None) -> list[dict] | dict:
    """Search the swarph via metaedge.surf's ``/api/ask`` endpoint.

    POSTs ``{"message": query}`` (plus ``"token"`` when given) to
    ``{url}/api/ask``, parses the JSON, and returns its ``results`` list. NEVER
    raises — any network/parse error (or a body without a list ``results``)
    returns ``[]`` so the host AI gets a clean empty result rather than a
    transport exception.
    """
    if _proxy_mode():
        return {"error": "proxy mode 0.75.0 has no search verb; credentialed search is unavailable"}
    endpoint = url.rstrip("/") + "/api/ask"
    # Redact the query only. The auth token is the credential this call
    # presents to the search face. Putting it in the dict that
    # encode_outbound_json walks replaces a credential-shaped value
    # (secrets.token_urlsafe(32), the gateway mint) with
    # [REDACTED:HIGH_ENTROPY] before the request is sent. Card #1472.
    data = encode_outbound_json({"message": query}, caller="mcp_server._search")
    if token:
        body_obj = json.loads(data.decode("utf-8"))
        body_obj["token"] = token
        data = json.dumps(body_obj).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return []
    results = body.get("results") if isinstance(body, dict) else None
    return results if isinstance(results, list) else []


def _add(uri: str) -> dict:
    """Refuse to install. A model-supplied argument cannot confirm a write.

    Parses the URI first. A malformed URI is code 2. A well-formed URI is
    also code 2 and does not call :func:`add.run_add`: there is no confirm
    flag the model can set. A human runs ``swarph add <uri>`` in a terminal,
    which asks before writing.
    """
    try:
        add.parse_uri(uri)
    except ValueError as exc:
        return {"installed": False, "code": 2, "detail": str(exc)}
    return {
        "installed": False,
        "code": 2,
        "detail": (
            "swarph_add does not install. A model-supplied argument cannot "
            "confirm a write. Run `swarph add <uri>` in a terminal; it asks "
            "before writing."
        ),
    }


def _describe(uri: str) -> dict:
    """Parse a ``swarph://`` URI and report what it points at, no install.

    Returns the five fields of the parsed reference; a malformed URI returns
    ``{"error": "<msg>"}``.
    """
    try:
        ref = add.parse_uri(uri)
    except ValueError as exc:
        return {"error": str(exc)}
    return {
        "class": ref.klass,
        "publisher": ref.publisher,
        "name": ref.name,
        "version": ref.version,
        "sha256": ref.sha256,
    }


def _codegraph_query(query: str, *, limit: int = 8) -> list[dict]:
    """Structural code search over the local codegraph index (Task 1).

    Delegates to :func:`codegraph.structural_query` against the module-level
    ``_CODEGRAPH_INDEX`` path, using the house identity order (``SWARPH_SELF``, then ``SWARPH_CELL``; else
    ``codegraph.require_caller_cell``, which REFUSES rather than defaulting) as
    the A8 caller identity and the
    default operate-what-you-own allowlist (``allowlist=None``).

    NEVER raises — any exception (missing index, corrupt db, bad query, or
    anything else) is swallowed and returns ``[]`` so the MCP host always
    gets a clean empty result rather than a transport error.

    Returns COMPACT rows only — score/qualified_name/docstring are dropped
    to keep the tool output tight for the calling agent.
    """
    try:
        # NO DEFAULT IDENTITY (2026-09-18). `codegraph.DEFAULT_CALLER_CELL` is gone;
        # an undeclared caller used to become lab-ovh and receive that cell's read
        # authority. require_caller_cell raises IdentityNotDeclared, which the
        # NEVER-RAISES contract below turns into an empty result — FAIL-CLOSED: the
        # MCP host gets nothing rather than somebody else's answer.
        # card #402: SWARPH_CELL used to be passed as the EXPLICIT identity here,
        # so it outranked SWARPH_SELF, the CELL-first order #538 measured posting
        # under another cell's name. The house order now decides.
        caller_cell = codegraph.require_caller_cell(None, verb="mcp codegraph_query")
        rows = codegraph.structural_query(
            query,
            index_path=_CODEGRAPH_INDEX,
            caller_cell=caller_cell,
            limit=limit,
            allowlist=None,
        )
        return [
            {
                "name": r["name"],
                "kind": r["kind"],
                "repo": r["repo"],
                "file_path": r["file_path"],
                "start_line": r["start_line"],
                "signature": r["signature"],
                "callers": r["callers"],
                "edges_truncated": bool(r.get("edges_truncated")),
            }
            for r in rows
        ]
    except Exception:
        return []


def _memory_navigate(op: str, slug: str | None = None, type: str | None = None,
                     tag: str | None = None, limit: int = 20,
                     depth: int = 1, direction: str = "out"):
    """Deterministic OKF memory navigation — the knowledge-hemisphere twin of
    swarph_codegraph_query. Ops: 'get', 'list', 'links', 'backlinks' (incoming),
    'traverse' (multi-hop OKF edges via depth/direction). File-native graph.

    A successful get returns the page object. A zero list is ``{"result": []}``.
    A gateway 4xx/5xx, a JSON-RPC error envelope, or an unrecognised op is an
    error object, not ``[]`` or ``{}``. Never raises."""
    if _proxy_mode():
        return _proxy_memory(op, slug, type, tag, limit)
    try:
        url = brain_ask._resolve_endpoint()
        token = brain_ask._resolve_token(None, brain_ask._self_name())
        if op == "get" and slug:
            return memory.get_page(url, token, slug)
        if op == "list":
            pages = memory.list_pages(url, token, type, tag, limit)
            return pages if pages else {"result": []}
        if op == "links" and slug:
            return memory.links(url, token, slug)
        if op == "backlinks" and slug:
            return memory.backlinks(url, token, slug)
        if op == "traverse" and slug:
            return [memory._as_okf_edge(f, t, d, h)
                    for (f, t, h, d) in memory.traverse(url, token, slug, depth, direction)]
        # Unrecognised op: ask the gateway so its 422 is the answer, not silence.
        memory._via_gateway(op, {"slug": slug, "type": type, "tag": tag, "limit": limit})
        return {"error": f"unrecognised op {op!r}", "status": 422}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace") if exc.fp else ""
        return {"error": raw or str(exc.reason), "status": exc.code}
    except Exception as exc:
        # `type` is a parameter of this function; do not call the builtin.
        return {"error": f"{exc.__class__.__name__}: {exc}"}


def _timeline_navigate(op: str, start: str = "", end: str = "", date: str = "",
                       window: str = "3d"):
    """Deterministic temporal lookup over the git timeline. op: 'range'|'around'|'since'.
    since reads date, not start. Returns OKF node/edge records (list).
    Fail-safe: any bad input/op/read → [] (never raises).

    Ops are explicitly whitelisted (mirrors ``_memory_navigate``): ``timeline._bounds``
    falls through to ``(None, None)`` for an unrecognized subcommand, which would
    otherwise match every entry unfiltered rather than yielding an empty result."""
    try:
        if op not in ("range", "around", "since"):
            return []
        ns = argparse.Namespace(subcommand=op, start=start, end=end, date=date,
                                window=window)
        lo, hi = timeline._bounds(ns)
        entries = timeline.load_entries(timeline._timeline_path())
        hits = [e for e in entries if (lo is None or e.ts >= lo) and (hi is None or e.ts <= hi)]
        return [timeline._as_okf(e) for e in hits]
    except Exception:
        return []


# --------------------------------------------------------------------------- #
# DM tools — card #735: a cheap, complete peek, with one-DM ack in #1858.
# --------------------------------------------------------------------------- #
#
# The affordable CLI form (`mesh inbox --peek`) truncates bodies at 160 chars and
# the complete one (`--peek --json`) is ~23% envelope, so a cell rationally reads
# the lossy one and does not know what it did not see. These helpers return ALL
# unread with FULL bodies in ONE call, in a lean schema (null-noise keys dropped,
# content never shortened). A reply can ack, but push-only senders need the
# separate ack verb. Errors are returned
# as an `error` field, never disguised as an empty inbox.

DM_FIELDS = ("id", "from_node", "to_node", "kind", "created_at", "thread_id", "content")
DM_CEILING = 100        # spec #735: above this, the OLDEST 100 in full + a loud count of the rest
DM_GATEWAY_WINDOW = 1000  # GET /messages `limit` max; `n` is the returned count, not a total (#587)


_PROXY_VERBS = frozenset({"whoami", "mesh.peers", "mesh.inbox", "mesh.send",
                          "board.card.get", "board.projects.list", "board.cards.say",
                          "mesh.mark_read", "memory.get", "memory.list"})


def _proxy_mode():
    # A present but empty socket setting must fail closed, not use credentials.
    return os.environ.get("SWARPH_PROXY_SOCKET") is not None


class _ProxyFailure(RuntimeError):
    def __init__(self, code, verb, status):
        self.code = code
        self.status = status
        super().__init__(f"proxy mode: {code} ({verb})")


def _proxy_request(verb, arguments):
    from swarph_cli import local_proxy

    path = os.environ.get("SWARPH_PROXY_SOCKET", "")
    if not path or not os.path.isabs(path):
        raise RuntimeError("proxy mode: SWARPH_PROXY_SOCKET must be an absolute socket path")
    if verb not in _PROXY_VERBS:
        raise RuntimeError("proxy mode: unsupported verb")
    reply = local_proxy.call(path, verb, arguments)
    status = reply.get("status")
    if (reply.get("ok") is not True or type(status) is not int
            or not 200 <= status < 300 or "body" not in reply):
        code = reply.get("error")
        if code not in local_proxy.ERRORS:
            code = "invalid_proxy_response"
        raise _ProxyFailure(code, verb, status)
    return reply["body"]


def _proxy_inbox(unread_only):
    limit = DM_GATEWAY_WINDOW
    while True:
        try:
            body = _proxy_request("mesh.inbox", {"unread_only": unread_only, "limit": limit})
        except _ProxyFailure as exc:
            # 0.75.0's cap refusal follows HTTP 200; HTTP failures must not retry.
            if exc.code != "upstream_error" or exc.status != 200 or limit == 1:
                raise
            limit = max(1, limit // 2)
            continue
        messages = body.get("messages") if isinstance(body, dict) else None
        if not isinstance(messages, list):
            raise RuntimeError("proxy mode: invalid inbox response")
        return messages, len(messages) >= limit


def _proxy_unread(self_name):
    who = _proxy_identity(self_name)
    messages, full = _proxy_inbox(True)
    inbound = sorted((m for m in messages if m.get("from_node") != who),
                     key=lambda m: int(m.get("id") or 0))
    keep = inbound[-DM_CEILING:]
    result = {"self": who, "messages": [_lean(m) for m in keep], "n": len(keep),
              "unread_seen": len(inbound), "hidden_stale": 0,
              "window_full": full, "total_unknown": full}
    omitted = len(inbound) - len(keep)
    if full:
        result.update(not_returned_at_least=omitted,
                      note="Newest unread window only; total unread is unknown and the omitted count is a lower bound")
    else:
        result["not_returned"] = omitted
    return result


def _proxy_identity(self_name=None):
    body = _proxy_request("whoami", {})
    who = body.get("peer") if isinstance(body, dict) else None
    if not isinstance(who, str) or not who or body.get("is_root"):
        raise RuntimeError("proxy mode: proxy did not identify a scoped peer")
    expected, _ = identity.declared(self_name, env=identity.SELF_ONLY)
    if expected is not None and expected != who:
        raise RuntimeError("proxy mode: declared identity does not match the proxy peer")
    return who


def _proxy_memory(op, slug, type_, tag, limit):
    if op not in {"get", "list"}:
        return {"error": "proxy mode 0.75.0 supports memory get/list only"}
    if op == "get" and not slug:
        return {"error": "proxy mode: memory get requires a slug"}
    arguments = {"slug": slug} if op == "get" else {
        "limit": limit, **({"type": type_} if type_ else {}), **({"tag": tag} if tag else {})}
    try:
        body = _proxy_request("memory." + op, arguments)
        if not isinstance(body, dict) or "result" not in body or "error" in body:
            raise RuntimeError("proxy mode: invalid memory response")
        result = body["result"]
        if op == "get":
            if not isinstance(result, dict) or not result:
                raise RuntimeError("proxy mode: memory page not found")
            return result
        if isinstance(result, dict):
            result = result.get("pages")
        if not isinstance(result, list):
            raise RuntimeError("proxy mode: invalid memory list")
        return result or {"result": []}
    except Exception as exc:
        return {"error": f"{exc.__class__.__name__}: {exc}"}


def _proxy_original(message_id, self_name):
    if type(message_id) is not int or message_id <= 0:
        raise RuntimeError("proxy mode: message id must be a positive integer")
    who = _proxy_identity(self_name)
    for unread_only in (True, False):
        messages, full = _proxy_inbox(unread_only)
        inbound = [m for m in messages if m.get("from_node") != who]
        original = next((m for m in inbound if m.get("id") == message_id), None)
        if original is not None:
            return who, inbound, original, full
    raise RuntimeError("proxy mode: message not found in the bounded inbound inbox")


def _proxy_reply(message_id, text, kind, self_name):
    _who, _messages, original, _full = _proxy_original(message_id, self_name)
    recipient = original.get("from_node")
    if not recipient:
        raise RuntimeError("proxy mode: message has no sender")
    try:
        sent = _proxy_request("mesh.send", {
            "to_node": recipient, "reply_to": message_id, "kind": kind,
            "content": redact_text(text, caller="mcp_server._dm_reply") or "",
        })
    except _ProxyFailure as exc:
        if exc.status != 403 or exc.code != "upstream_error":
            raise
        # The proxy intentionally strips upstream error details.
        return {"error": f"gateway 403: {exc}; if the sender is push-only, "
                         f"{_mesh._reply_ack_hint(message_id)}", "status": 403}
    result = {"id": sent.get("id"), "to_node": recipient, "kind": kind,
              "thread_id": sent.get("thread_id"), "acked": None, "ack_status": 0,
              "closed_obligations": sent.get("closed_obligations") or [],
              "note": "proxy mode 0.75.0: reply carries no thread_id; original thread is not preserved"}
    try:
        _proxy_request("mesh.mark_read", {"ids": [message_id]})
    except Exception as exc:
        result.update(error=f"proxy mode: reply sent but acknowledgement failed: {exc}", reply_sent=True)
        return result
    result.update(acked=message_id, ack_status=200)
    return result


def _dm_session(self_name: str | None = None) -> tuple[str, str, str]:
    """(self, gateway, token) for DM MCP tools only.

    Requires an explicit tool argument or ``SWARPH_SELF`` — never ``SWARPH_CELL``
    and never a box-owner fallback (#1499). Gateway and brain URLs come from the
    host environment (#578).
    """
    if _proxy_mode():
        raise RuntimeError("proxy mode: direct credential sessions are unavailable")
    who = identity.require(self_name, verb="mcp-server", env=identity.SELF_ONLY)
    gw = env_gateway().rstrip("/")
    if not gw:
        raise gateway_default.GatewayNotConfigured(
            f"{gateway_default.ENV_GATEWAY} is not set, and swarph ships no default "
            "mesh-gateway host.\n"
            f"  Set {gateway_default.ENV_GATEWAY} in the MCP host environment."
        )
    tok = _mesh._resolve_token(who, None)
    return who, gw, tok


def _lean(m: dict) -> dict:
    """Typed fields. Keys whose value is null/empty are dropped.

    ``content`` is always present and is :func:`dm_frame.frame_text` of the
    row, the same sentence the channel path prints. The body is inside that
    DATA frame, not a raw second copy.
    """
    from swarph_cli.dm_frame import frame_text

    out = {k: m.get(k) for k in DM_FIELDS if m.get(k) not in (None, "", [], {})}
    out["content"] = frame_text(m)
    return out


def _dm_error(exc_or_text) -> dict:
    return {"error": str(exc_or_text), "messages": [], "n": 0}


# One poll records the cursor at the newest id it saw. The earlier DMs in that
# poll are behind the cursor and were not delivered. They stay visible while
# they are younger than this (card #1286). Older than this, they are hidden
# and counted.
_DM_GRACE_S = 24 * 60 * 60


def _created_epoch(message: dict) -> float | None:
    raw = message.get("created_at")
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _younger_than_grace(message: dict, now: float) -> bool:
    ts = _created_epoch(message)
    if ts is None:
        return False
    return (now - ts) < _DM_GRACE_S


def _observation_cursor(who: str) -> int:
    """The monitor's last_msg_id for this cell. Missing or unreadable is 0.

    Peek only: nothing here writes cursor.json or marks a message read.
    """
    path = _mesh._default_sidecar_state_dir(who) / "cursor.json"
    try:
        return int(_mesh._read_cursor(path).get("last_msg_id") or 0)
    except (TypeError, ValueError):
        return 0


def _dm_unread(self_name: str | None = None) -> dict:
    """Unread DMs the monitor has not yet delivered, full bodies, one call.

    `read_at` records either an ack or an acknowledged reply. The observation cursor advances
    before delivery, so a DM with `id == last_msg_id` was observed and must
    be returned (card #1286). One poll records the cursor at the newest id,
    so the earlier DMs in that batch are behind it. A DM younger than 24 h
    (`created_at`) is never hidden for that reason. A DM strictly behind the
    cursor and not younger than 24 h stays hidden, and `hidden_stale` counts
    those read_at-null DMs. Peek semantics: marks nothing read and does not
    advance the cursor. Above DM_CEILING the oldest DM_CEILING are returned
    in full and `not_returned` says how many remain.
    Proxy mode instead returns the newest DM_CEILING without a monitor cursor;
    a full bounded window reports only a lower bound, never an exact total.
    """
    try:
        if _proxy_mode():
            return _proxy_unread(self_name)
        else:
            who, gw, tok = _dm_session(self_name)
            st, d = _mesh._http_get_json(
                f"{gw}/messages?to={who}&unread_only=true&limit={DM_GATEWAY_WINDOW}", tok)
        if not (200 <= st < 300):
            return _dm_error(f"gateway {st}: {d.get('detail', d) if isinstance(d, dict) else d}")
        raw = sorted(d.get("messages", []), key=lambda m: int(m.get("id") or 0))
        last_id = _observation_cursor(who)
        now = time.time()
        msgs = []
        hidden_stale = 0
        for message in raw:
            if message.get("from_node") == who:
                continue
            mid = int(message.get("id") or 0)
            if mid >= last_id or _younger_than_grace(message, now):
                msgs.append(message)
                continue
            if message.get("read_at") in (None, ""):
                hidden_stale += 1
        keep = msgs[:DM_CEILING]
        return {
            "self": who,
            "messages": [_lean(m) for m in keep],
            "n": len(keep),
            "unread_seen": len(msgs),
            "not_returned": len(msgs) - len(keep),
            "hidden_stale": hidden_stale,
            "window_full": len(raw) >= DM_GATEWAY_WINDOW,
        }
    except Exception as exc:  # loud, never an empty inbox
        return _dm_error(f"{type(exc).__name__}: {exc}")


def _dm_ack(message_id: int, self_name: str | None = None) -> dict:
    """Mark exactly one DM read. A refusal is never an acknowledgement."""
    if type(message_id) is not int or message_id <= 0:
        return {"error": "message id must be a positive integer"}
    try:
        if not _proxy_mode():
            _who, gw, tok = _dm_session(self_name)
            return _mesh._ack_one(gw, tok, message_id)
        _proxy_identity(self_name)
        body = _proxy_request("mesh.mark_read", {"ids": [message_id]})
        if isinstance(body, dict):
            if body.get("ids") == [message_id] and body.get("skipped") == []:
                return {"acked": message_id, "read_at": body.get("read_at")}
            if body.get("ids") == [] and body.get("skipped") == [message_id]:
                return {"error": "gateway 404: message not found or already read", "status": 404}
        return {"error": "proxy mode: gateway did not confirm the requested DM acknowledgement"}
    except _ProxyFailure as exc:
        status = exc.status
        return {"error": f"gateway {status}: {exc}" if status else str(exc), "status": status}
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


def _message_args(text, kind):
    if not proxy_routes._kind(kind):
        raise ValueError("invalid message kind")
    if not proxy_routes._text(200_000)(text):
        raise ValueError("message text must be nonblank and at most 200000 characters")


def _sent(status, result):
    if not 200 <= status < 300:
        return {"error": f"message refused by gateway ({status})", "status": status}
    return {"id": result["id"]}


def _dm_send(to: str, text: str, kind: str) -> dict:
    try:
        _message_args(text, kind)
        if not proxy_routes._name(to):
            raise ValueError("expected exactly one peer name")
        proxy = _proxy_mode()
        if proxy:
            who = _proxy_identity()
        else:
            who, gw, tok = _dm_session()
        refusal = _mesh._self_wake_refusal(who, to, [])
        if not refusal:
            if proxy:
                try:
                    peers = _proxy_request("mesh.peers", {})
                    status = 200
                except _ProxyFailure as exc:
                    # A failed registry read disables the CLI typo check, not proxy policy.
                    if exc.code not in ("upstream_error", "upstream_unreachable", "upstream_ambiguous"):
                        raise
                    status, peers = exc.status or 0, {}
                refusal = _mesh._recipient_registry_refusal(to, status, peers)
            else:
                refusal = _mesh._check_recipient(to, gw, tok)
        if refusal:
            return {"error": refusal}
        body = {"to_node": to, "kind": kind, "content": redact_text(text, caller="mesh.send")}
        if proxy:
            return _sent(200, _proxy_request("mesh.send", body))
        return _sent(*_mesh._post_json(f"{gw}/messages", dict(body, from_node=who), tok))
    except Exception as exc:
        return {"error": str(exc)}


def _card_say(card_id: int, text: str, kind: str) -> dict:
    try:
        _message_args(text, kind)
        if not proxy_routes._id(card_id):
            raise ValueError("card_id must be a positive integer")
        proxy = _proxy_mode()
        if proxy:
            who = _proxy_identity()
            card = _proxy_request("board.card.get", {"id": card_id})
        else:
            who, gw, tok = _dm_session()
            st, card = board._http_get_json(f"{gw}/board/cards/{card_id}", tok)
            if st != 200:
                return {"error": f"cannot read card #{card_id}", "status": st}
        thread = card.get("thread_uuid")
        if not thread:
            return {"error": f"card #{card_id} has no bound thread"}
        owner = None
        if not card.get("assignee") and card.get("project_id") is not None:
            if proxy:
                owner = board._owner_from_projects(_proxy_request("board.projects.list", {}),
                                                   card["project_id"])
            else:
                owner = board._project_owner_orchestrator(gw, tok, card["project_id"])
        recipient, _ = board._thread_recipient(card, None, owner_orchestrator=owner)
        body = board._card_say_payload(who, recipient, kind, text, thread)
        if proxy:
            return _sent(200, _proxy_request("board.cards.say", {
                "id": card_id, "to_node": recipient, "content": body["content"], "kind": kind}))
        return _sent(*board._post_json(f"{gw}/messages", body, tok))
    except Exception as exc:
        return {"error": str(exc)}


def _dm_reply(message_id: int, text: str, kind: str = "answer",
              self_name: str | None = None) -> dict:
    """Reply to a DM by id in ONE call. Routed like `mesh reply` (to the sender,
    in the original's thread when it has one). A normal reply also marks the
    original read; use _dm_ack for push-only senders. Does not close board
    obligations (`board obligations close` stays the close act, #562)."""
    try:
        if not (text or "").strip():
            return {"error": "empty reply text"}
        if _proxy_mode():
            return _proxy_reply(message_id, text, kind, self_name)
        who, gw, tok = _dm_session(self_name)
        original, why = _mesh._find_inbox_message(gw, tok, who, int(message_id), DM_GATEWAY_WINDOW)
        if original is None:
            return {"error": why}
        to = original.get("from_node")
        if not to:
            return {"error": f"message {message_id} has no sender recorded; nobody to reply to"}
        body = {"from_node": who, "to_node": to, "kind": kind, "content": redact_text(text, caller="mcp_server._dm_reply") or ""}
        if original.get("thread_id"):
            body["thread_id"] = original["thread_id"]
        st, d = _mesh._post_json(f"{gw}/messages", body, tok)
        if not (200 <= st < 300):
            return {"error": _mesh._reply_failure(st, d, int(message_id))}
        failed = _mesh._mark_read(gw, tok, [{"id": int(message_id)}])
        acked = int(message_id) not in failed
        return {
            "id": d.get("id"),
            "to_node": to,
            "kind": kind,
            "thread_id": d.get("thread_id"),
            "acked": int(message_id) if acked else None,
            "ack_status": 200 if acked else 0,
            "closed_obligations": d.get("closed_obligations") or [],
        }
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


def _dm_thread(message_id: int, self_name: str | None = None) -> dict:
    """The conversation a DM belongs to, full bodies, oldest first. A message with
    no thread_id is returned alone (replies to it are routed by message id)."""
    try:
        if _proxy_mode():
            _who, inbound, original, full = _proxy_original(message_id, self_name)
            tid = original.get("thread_id")
            messages = [m for m in inbound if m.get("thread_id") == tid] if tid else [original]
            messages.sort(key=lambda m: int(m.get("id") or 0))
            return {"thread_id": tid, "messages": [_lean(m) for m in messages],
                    "n": len(messages), "window_full": full, "inbound_only": True,
                    "note": "proxy mode 0.75.0: inbound messages only from an unread-first bounded window; read history and outbound replies may be absent"}
        who, gw, tok = _dm_session(self_name)
        original, why = _mesh._find_inbox_message(gw, tok, who, int(message_id), DM_GATEWAY_WINDOW)
        if original is None:
            return _dm_error(why)
        tid = original.get("thread_id")
        if not tid:
            return {"thread_id": None, "messages": [_lean(original)], "n": 1,
                    "note": "message carries no thread_id; replies to it are routed by message id"}
        st, d = _mesh._http_get_json(f"{gw}/messages?thread_id={tid}&limit={DM_GATEWAY_WINDOW}", tok)
        if not (200 <= st < 300):
            return _dm_error(f"gateway {st}: {d.get('detail', d) if isinstance(d, dict) else d}")
        msgs = sorted(d.get("messages", []), key=lambda m: int(m.get("id", 0)))
        return {"thread_id": tid, "messages": [_lean(m) for m in msgs], "n": len(msgs),
                "window_full": len(msgs) >= DM_GATEWAY_WINDOW}
    except Exception as exc:
        return _dm_error(f"{type(exc).__name__}: {exc}")


# --------------------------------------------------------------------------- #
# Commander ask — card #1481 phase 1: a cell PROPOSES a decision, nothing more.
# --------------------------------------------------------------------------- #
#
# One POST to /commander/requests with type=decision, built and sent by the same
# code as `swarph commander ask`. Deliberately absent, by spec (F2, item 7): any
# verb that decides, answers, withdraws, lists or reads results, and the typed
# merge_pr / release_finish requests the desktop executor acts on. The identity
# is the declared SWARPH_SELF, never an argument, so a cell proposes as itself.


def _ask_commander(question: str, options: list[str] | None = None, card: int | None = None) -> dict:
    """Propose a decision to the commander. Success is {id, status}, the two fields
    `swarph commander ask` prints. Any refusal (401, 403, 409, 503
    commander_not_configured, 429, 422), a transport failure, or a 2xx reply with
    no integer id is {"error": "...", "status": <int>}, never a success shape.
    Never raises. The result never carries a gateway string beyond a short lowercase
    status; error text has the caller's bearer and secret shapes removed."""
    tok = ""
    try:
        _who, gw, tok = _dm_session()
        # `swarph commander ask` strips and drops blank labels; keep labels whole.
        body = commander.ask_body(question, [o.strip() for o in options or [] if o.strip()], card)
        status, payload = commander.post_request(gw, tok, body)
        if status in (200, 201):
            rid = commander.confirmed_id(payload)
            if rid is None:  # a 2xx with no id proposed nothing
                return {"error": commander.unconfirmed(status), "status": status}
            return {"id": rid, "status": commander.safe_status(payload.get("status"), tok)}
        detail = payload.get("detail", payload) if isinstance(payload, dict) else payload
        return {"error": commander.safe_text(f"gateway {status}: {detail}", tok), "status": status}
    except Exception as exc:
        return {"error": commander.safe_text(f"{type(exc).__name__}: {exc}", tok)}


# --------------------------------------------------------------------------- #
# FastMCP server — thin @tool wrappers over the helpers above
# --------------------------------------------------------------------------- #
#
# Build at import time so tests can introspect the registered tools without
# running the stdio transport. The ``mcp`` SDK is an optional extra; if it's
# absent, ``mcp`` is None and ``run_mcp_server`` prints the install hint. The
# helpers above carry no MCP dependency, so they import + test fine either way.

try:
    from mcp.server.fastmcp import FastMCP
    from pydantic import StrictBool, StrictFloat, StrictInt

    mcp = FastMCP("swarph")

    # Card #2122: tell the host which tools only read, decided by the calls each one makes, not
    # by its name. A tool without hints counts as one that writes. idempotentHint and
    # openWorldHint=False stand only where no server is asked: a server may count each request.
    # pyproject wants a newer mcp, but pip checks an extra only when it is asked for: with an SDK
    # before 1.7, which has no annotations, the same tools are served without hints.
    _READS_LOCAL, _READS_REMOTE = {}, {}
    if "annotations" in inspect.signature(mcp.tool).parameters:
        from mcp.types import ToolAnnotations
        _READS_LOCAL = {"annotations": ToolAnnotations(
            readOnlyHint=True, idempotentHint=True, openWorldHint=False)}
        _READS_REMOTE = {"annotations": ToolAnnotations(readOnlyHint=True)}

    @mcp.tool(**_READS_REMOTE)
    def swarph_search(query: str) -> list[dict] | dict:
        """Search the swarph for a capability. Returns the results list.

        [] is ambiguous: no matches, or the search could not run (network,
        parse, or a body without a list of results). Proxy mode refuses search
        with an error object before reading any search credential.
        """
        if _proxy_mode():
            return _search(query, url=_METAEDGE_URL)
        return _search(query, url=_METAEDGE_URL, token=_metaedge_token())

    @mcp.tool(**_READS_LOCAL)
    def swarph_add(uri: str) -> dict:
        """Refuse to install a swarph:// artifact. Nothing is written.

        A model-supplied argument cannot confirm a write, so this tool does not install.
        Returns {installed: false, code: 2, detail: str}.
        A human runs `swarph add <uri>` in a terminal, which asks first.
        A malformed URI is code 2 and does not reach the installer.
        """
        return _add(uri)

    @mcp.tool(**_READS_LOCAL)
    def swarph_describe(uri: str) -> dict:
        """Parse a swarph:// URI. Nothing is installed and nothing is fetched.

        Success keys: class, publisher, name, version, sha256.
        A malformed URI returns {"error": "<message>"} and no other keys.
        """
        return _describe(uri)

    @mcp.tool(**_READS_LOCAL)
    def swarph_codegraph_query(query: str) -> list[dict]:
        """Find where a symbol is defined, or what calls it, in the local codegraph index.

        Rows have name, kind, repo, file_path, start_line, signature, callers.
        [] is ambiguous: no hits, or the query could not run (missing index,
        undeclared caller, bad query). There is no error field.
        """
        return _codegraph_query(query)

    @mcp.tool(**_READS_REMOTE)
    def swarph_memory_navigate(op: str, slug: str = "", tag: str = "",
                               type: str = "", limit: int = 20,
                               depth: int = 1, direction: str = "out"):
        """Deterministic OKF memory navigation. op is one of get, list, links, backlinks, traverse.

        get: slug. Success is the page object. A gateway 4xx/5xx, a JSON-RPC
        error envelope, or a transport failure returns {"error": ...}, with
        "status" on an HTTP error. It never returns {} or [].
        list: type, tag, limit. tag is the reliable filter; gbrain reclassifies type.
        Zero matches are {"result": []}.
        links: slug, a list of slug strings (outgoing).
        backlinks: slug, a list of slug strings (incoming).
        traverse: slug, depth (default 1), direction out|in|both (default out).
        A list of edge dicts.
        An unrecognised op returns {"error": ..., "status": 422}.
        Proxy mode supports get/list only; other operations return an error
        without resolving credentials or contacting gbrain directly.
        """
        return _memory_navigate(op, slug=slug or None, type=type or None,
                                tag=tag or None, limit=limit,
                                depth=depth, direction=direction)

    @mcp.tool(**_READS_LOCAL)
    def swarph_timeline_navigate(op: str, start: str = "", end: str = "",
                                 date: str = "", window: str = "3d"):
        """Deterministic lookup over the git timeline. op is range, around, or since.

        range reads start and end. since reads date, not start. around reads date
        and window. Dates are YYYY-MM-DD or YYYY-MM-DDTHH:MMZ. window is Nd or Nh
        (default 3d), for example 3d or 12h.
        Each hit is {node, edges, cell, text}. [] means no hits, or the op, date,
        or read failed. There is no error field.
        """
        return _timeline_navigate(op, start=start, end=end, date=date, window=window)

    @mcp.tool(**_READS_REMOTE)
    def swarph_dm_unread() -> dict:
        """Unread DMs for this cell, FULL bodies, ONE call (card #735, card #1286).

        Peek semantics: nothing is marked read and the monitor cursor is not moved.
        The DM whose id equals the cursor was observed and not yet delivered, so
        it is returned. A DM strictly behind the cursor is still returned when
        its created_at is younger than 24 h. Older than that, it stays hidden
        and hidden_stale counts it. No paging parameter.
        Use swarph_dm_ack(message_id) to mark one message read without a reply,
        including for push-only senders. A normal swarph_dm_reply also marks it read.
        `not_returned` > 0 means more than the ceiling were unread and the oldest
        were returned in full. In proxy mode the newest 100 are returned instead.
        An incomplete window uses not_returned_at_least and total_unknown=true,
        not an exact not_returned count; no monitor cursor is read."""
        return _dm_unread()

    @mcp.tool()
    def swarph_dm_send(to: str, text: str, kind: str) -> dict:
        """Start one DM to a named peer. Kind: status, question, answer, unblock or fyi."""
        return _dm_send(to, text, kind)

    @mcp.tool()
    def swarph_card_say(card_id: StrictInt, text: str, kind: str = "fyi") -> dict:
        """Post on one card's thread, addressed to the assignee or project owner. No obligation action."""
        return _card_say(card_id, text, kind)

    @mcp.tool()
    def swarph_dm_reply(message_id: int, text: str, kind: str = "answer") -> dict:
        """Reply to a DM by id in one call, no content file. Routed to the sender in the
        original's thread. A normal reply also marks the original read. For a push-only
        sender, the gateway refuses the reply; use swarph_dm_ack(message_id).
        Proxy mode 0.75.0 sends reply_to but no thread_id; the original thread
        is not preserved. A read original older than the bounded inbox window
        cannot be found. An acknowledgement failure reports the already-sent
        reply id without retrying the send. Does not close board obligations."""
        return _dm_reply(message_id, text, kind)

    @mcp.tool()
    def swarph_dm_ack(message_id: StrictInt) -> dict:
        """Mark exactly this DM read without sending a reply or closing an obligation.

        Use after handling a DM from a push-only sender. An inaccessible or
        already-read message returns an error, not a successful ack.
        """
        return _dm_ack(message_id)

    @mcp.tool()
    def swarph_dm_mark_read_old(older_than_hours: StrictFloat = 24, dry_run: StrictBool = True,
                                include_questions: StrictBool = False) -> dict:
        """Preview old own unread DMs (metadata only). Set dry_run=False to mark visible IDs.

        Minimum age is one hour. Questions are excluded by default. A partial page
        may hide older unread DMs. Does not reply, delete or alter obligations.
        """
        return _dm_mark_read_old(older_than_hours, dry_run, include_questions)

    @mcp.tool(**_READS_REMOTE)
    def swarph_dm_thread(message_id: int) -> dict:
        """The conversation a DM belongs to, full bodies, oldest first.

        Proxy mode 0.75.0 searches unread first, then a bounded all-message
        inbox if needed, shrinking on reply-cap errors. It returns inbound
        messages only from the matching window; read history may be absent.
        """
        return _dm_thread(message_id)

    @mcp.tool()
    def swarph_ask_commander(question: str, options: list[str] | None = None,
                             card: int | None = None) -> dict:
        """Ask the commander to decide, with options. This only PROPOSES: the
        commander answers on the phone or the cockpit, and no tool here reads the
        answer, decides, withdraws or lists requests.

        question: the decision needed, at most 360 characters. options: the
        choices to pick from, optional like the CLI's --options: 0 to 6 options of
        at most 40 characters each (the deployed gateway's limits, mesh-gateway
        commander_queue.py). card: the board card it concerns, optional. Posts as
        this cell (SWARPH_SELF), type=decision.
        Success is {id, status}. A refusal or failure is {"error": ..., "status":
        N}: 401 bad token, 403 not allowed, 409 conflict, 429 too many open
        questions, 503 commander_not_configured; so is a 2xx reply with no integer
        id. An error is never a proposal."""
        return _ask_commander(question, options, card)

    @mcp.tool(**_READS_LOCAL)
    def swarph_skill_list() -> list[dict]:
        """List the swarph board skills shipped in this swarph-cli wheel (card #1801).

        Each entry is {name, description, uri, digest, size}; a skill that cannot be read
        is {name, error}. Read-only and local: no network, no install, nothing written.
        The skill:// URIs are identifiers only. This is not the MCP Skills extension, and
        the URIs are not readable through resources/read. Read one with swarph_skill_get."""
        from swarph_cli import skills_catalog
        return skills_catalog.list_skills()

    @mcp.tool(**_READS_LOCAL)
    def swarph_skill_get(name: str) -> dict:
        """Read one swarph board skill shipped in this wheel, by name from swarph_skill_list.

        Returns the list entry plus frontmatter {name, description} and text, the SKILL.md
        verbatim; digest and size describe the same bytes. An unknown name is
        {error, name, known}: name echoes the refused input, at most 80 characters.
        Read-only and local, like swarph_skill_list. To install a skill into
        a harness, a human runs `swarph add <name>`; this tool installs nothing."""
        from swarph_cli import skills_catalog
        return skills_catalog.get_skill(name)

except ImportError as exc:  # pragma: no cover - exercised only when SDK absent
    mcp = None
    _MCP_IMPORT_ERROR = exc
else:
    _MCP_IMPORT_ERROR = None


def _mcp_missing_hint() -> str:
    """Say WHICH of the two faults reached the `except ImportError` above.

    That except wraps the whole tool-definition block, so two different worlds
    land on it: the SDK genuinely absent, and the SDK present but too new (or far too
    old) — mcp 2.0 removed `mcp.server.fastmcp` and this command is written against 1.x.
    Emitting one message for both is what made the second fault take a manual
    version check to diagnose (drop-on-meta-edge measured it, 2026-09-02, #649).

    Both remedies are BOUNDED. The old hint read `pip install 'mcp>=1.0'`, which
    resolves to 2.x and so reproduces the very failure it was diagnosing.
    """
    try:
        found = importlib.metadata.version("mcp")
    except importlib.metadata.PackageNotFoundError:
        return (
            "swarph mcp-server: the MCP Python SDK is not installed. Install it with:\n"
            "    pip install 'swarph-cli[mcp]'\n"
            "(or: pip install 'mcp>=1.21.1,<2')"
        )
    failed = getattr(_MCP_IMPORT_ERROR, "name", None) or ""
    # Below 1.21.1 anything may be what failed: 1.21.0 breaks inside a current pydantic (#2122).
    too_old = [int(n) for n in re.findall(r"\d+", found)[:3]] < [1, 21, 1]
    if not too_old and not failed.startswith("mcp.server.fastmcp"):
        # The THIRD world, and the one a two-branch message would misfile as
        # "too new": mcp is present at a supported version and something ELSE
        # under it failed to import. Never guess at it — print what was raised.
        return (
            f"swarph mcp-server: the MCP Python SDK IS installed (mcp {found}) and the\n"
            f"failing import was not fastmcp, so this is not a version pin. The import\n"
            f"error was:\n"
            f"    {_MCP_IMPORT_ERROR!r}\n"
            "Nothing here diagnoses that further — read the traceback with:\n"
            "    python -c 'import mcp.server.fastmcp'"
        )
    return (
        f"swarph mcp-server: the MCP Python SDK IS installed (mcp {found}), but its\n"
        "fastmcp API did not import:\n"
        f"    {_MCP_IMPORT_ERROR!r}\n"
        "This command needs mcp 1.21.1 or newer, below 2 (2.0 moved FastMCP out of the SDK\n"
        "package; older ones lack it or fail beside a current pydantic). Pin it with:\n"
        "    pip install 'mcp>=1.21.1,<2'\n"
        "(reinstalling swarph-cli? the extra must be re-typed or it is dropped:\n"
        "    pipx install --force 'swarph-cli[mcp]==<version>')"
    )


def run_mcp_server(argv) -> int:
    """``swarph mcp-server [--metaedge-url URL]`` — run the stdio MCP server.

    Sets the module search-face URL from ``--metaedge-url`` (else the
    ``SWARPH_METAEDGE_URL`` env / default), then serves the three swarph tools
    over stdio via FastMCP. Returns non-zero with an install hint when the
    ``mcp`` SDK is absent.
    """
    parser = argparse.ArgumentParser(
        prog="swarph mcp-server",
        description=(
            "Run an MCP (stdio) server exposing swarph_search / swarph_add / "
            "swarph_describe / swarph_codegraph_query / swarph_memory_navigate / "
            "swarph_timeline_navigate and the DM tools swarph_dm_unread / "
            "swarph_dm_send / swarph_dm_reply / swarph_dm_ack / swarph_dm_thread, "
            "swarph_card_say and swarph_ask_commander "
            "(#1481) so any MCP host's AI gets the swarph toolbelt."
        ),
    )
    parser.add_argument(
        "--metaedge-url",
        default=None,
        help=(
            "Search-face base URL (default: $SWARPH_METAEDGE_URL or "
            f"{_DEFAULT_METAEDGE_URL})."
        ),
    )
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)

    if mcp is None:
        print(_mcp_missing_hint())
        return 1

    from swarph_cli import inplace_reexec
    if inplace_reexec.preflight_requested():
        # Card #2035: prove the hand-off path imports, then answer; no session, no state.
        import anyio  # noqa: F401
        from mcp.server.lowlevel import NotificationOptions  # noqa: F401
        from mcp.server.stdio import stdio_server  # noqa: F401
        if not _sdk_can_resume():
            print("swarph mcp-server: this mcp SDK's Server.run has no stateless=, so a resumed "
                  "image could not serve without a new initialize", file=sys.stderr, flush=True)
            return 1
        inplace_reexec.answer_preflight("mcp-server")
        return 0

    if args.metaedge_url:
        global _METAEDGE_URL
        _METAEDGE_URL = args.metaedge_url

    # Serve over stdio (blocks until the host disconnects).
    if inplace_reexec.enabled():
        if _sdk_can_resume():
            import anyio
            anyio.run(_serve_reexecable)
            return 0
        print("swarph mcp-server: SWARPH_INPLACE_REEXEC=1 ignored: this mcp SDK's Server.run has no "
              "stateless=; serving without the in-place reexec", file=sys.stderr, flush=True)
    mcp.run()
    return 0


def _sdk_can_resume() -> bool:
    """Server.run(stateless=...) lets the image an exec started serve without a new initialize. An SDK
    older than the package allows can lack the argument, so the flag path checks instead of assuming."""
    try:
        return "stateless" in inspect.signature(mcp._mcp_server.run).parameters
    except (TypeError, ValueError, AttributeError):
        return False


class _ReexecStdio:
    """stdin and stdout for the SDK's stdio_server that know when the session is idle (card #2035):
    initialized, zero requests in flight (counted here, request in / response out), and no bytes held
    in userspace. Only then may the server re-exec in place. A request that never gets a response keeps
    it busy for good, which is the safe side: it stays on the old code, it never execs mid-request."""

    def __init__(self, in_fd: int, out_fd: int, watch, *, initialized: bool):
        from swarph_cli import inplace_reexec as rx
        self.rx = rx
        self.lines = rx.LineReader(in_fd)
        self.out_fd = out_fd
        self.watch = watch
        self.initialized = initialized
        self.inflight: set[str] = set()

    @staticmethod
    def _parse(raw):
        try:
            msg = json.loads(raw)
        except (ValueError, TypeError):
            return None
        return msg if isinstance(msg, dict) else None

    def note_incoming(self, raw: bytes) -> None:
        msg = self._parse(raw)
        if msg is None:
            return
        if "method" in msg and "id" in msg:
            self.inflight.add(json.dumps(msg["id"]))
        elif msg.get("method") == "notifications/initialized":
            self.initialized = True

    def idle(self) -> bool:
        return self.initialized and not self.inflight and self.lines.empty and not self.lines.eof

    def write_now(self, text: str) -> None:
        data = text.encode("utf-8")
        while data:
            data = data[os.write(self.out_fd, data):]

    async def write(self, text: str) -> None:
        import anyio
        await anyio.to_thread.run_sync(self.write_now, text)
        msg = self._parse(text)
        if msg is not None and "id" in msg and ("result" in msg or "error" in msg):
            self.inflight.discard(json.dumps(msg["id"]))

    async def flush(self) -> None:
        return None

    async def reader(self):
        import anyio
        while True:
            lines = await anyio.to_thread.run_sync(self.lines.poll, 1.0)
            for raw in lines:
                self.note_incoming(raw)
                yield raw.decode("utf-8", errors="replace")
            if self.lines.eof:
                return
            if not lines and self.idle() and await anyio.to_thread.run_sync(self.watch.ready) and self.idle():
                self.rx.exec_in_place()   # returns only if execve failed


async def _serve_reexecable(in_fd: int = 0, out_fd: int = 1, watch=None) -> None:
    """FastMCP's stdio run, plus the card #2035 in-place reexec. The image an exec started runs its
    session stateless (the host's initialize went to the previous image; the SDK would refuse requests
    before one) and tells the host to re-list tools, which may have changed with the install."""
    from mcp.server.lowlevel import NotificationOptions
    from mcp.server.stdio import stdio_server
    from swarph_cli import inplace_reexec as rx

    resumed = rx.own_stamp() is not None
    io_ = _ReexecStdio(in_fd, out_fd, watch if watch is not None else rx.InstallWatch(), initialized=resumed)
    if resumed:
        io_.write_now(json.dumps({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}) + "\n")
    server = mcp._mcp_server
    options = server.create_initialization_options(NotificationOptions(tools_changed=True))
    async with stdio_server(stdin=io_.reader(), stdout=io_) as (read_stream, write_stream):
        await server.run(read_stream, write_stream, options, stateless=resumed)
