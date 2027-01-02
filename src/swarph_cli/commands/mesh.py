"""``swarph mesh`` — provider-agnostic mesh DM tools and the monitor engine.

This module also hosts the DELIVERY ENGINE behind ``swarph monitor`` (card #122).
It lives here, next to the gateway primitives it drives (``_http_get_json``,
``_tmux_wake``, ``_log_dm``), for two reasons:

  1. ``swarph mesh sidecar`` is the deprecated alias for ``swarph monitor start
     --deliver tmux:<target>``, and there must be exactly ONE implementation
     underneath. A second copy is how the deployed :8788 gateway and the CLI's
     forked gateway drifted ~1800 lines apart; we are not repeating that.
  2. The sidecar's regression suites monkeypatch ``mesh._tmux_wake`` /
     ``mesh._http_get_json`` / ``mesh._log_dm``. Those patches only bite if the
     engine's call sites resolve through THIS module's namespace.

``src/swarph_cli/commands/monitor.py`` is the CLI surface (start/status/stop) and
imports from here; the import is one-directional on purpose.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import uuid

from swarph_cli import identity
import swarph_cli
from swarph_cli.redact import redact_text, encode_outbound_json, redact_opt_out_context
import urllib.request
from collections import deque
from collections.abc import MutableMapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .. import tokens
from .. import _credential_args
from ._content import ContentError, add_content_args, resolve_content
from ._display import sanitize_terminal
from swarph_cli.gateway_default import GatewayNotConfigured, env_gateway
from swarph_cli.session_header import add_session_header
import swarph_cli.proc_limit as proc_limit


def _format_inbox_line(dm: dict) -> str:
    """One inbox line, terminal-safe: peer-authored content/from_node/kind are
    sanitized so a hostile DM can't inject terminal escapes on display (0.29.2)."""
    read = "read" if dm.get("read_at") else "unread"
    content = sanitize_terminal((dm.get("content") or "").replace("\n", " "))[:160]
    who = sanitize_terminal(dm.get("from_node"))
    kind = sanitize_terminal(dm.get("kind"))
    return f"id={dm.get('id')} {read} from={who} kind={kind} {content}"


# NO MODULE-LEVEL GATEWAY CONSTANT (#578). #546 put the gateway's tailnet IP here,
# correctly at the time; that box was retired 2026-08-25 and the literal expired.
# The constant is gone rather than emptied: read at IMPORT time it captured whatever
# the packaging/importing shell exported, and MEASURED in seat-A review of PR #318 it
# still returned that value after the environment was cleared — the one channel by
# which a test could depend on a developer's shell. env_gateway() is called at
# parser-BUILD time instead (parsers are built per invocation).
_DEFAULT_POLL_S = 30
_BACKOFF_EMPTY_THRESHOLD = 5
_BACKOFF_EMPTY_SECONDS = 60
_BACKOFF_5XX_THRESHOLD_SECONDS = 300
_BACKOFF_5XX_SECONDS = 300
_DEFAULT_WAKE_MIN_INTERVAL_S = 60


def _build_parser(parser_type=argparse.ArgumentParser) -> argparse.ArgumentParser:
    p = parser_type(
        prog="swarph mesh",
        description="Provider-agnostic mesh DM commands.",
    )
    sub = p.add_subparsers(dest="command", required=True)
    for verb in ("rotate", "whoami"):
        sub.add_parser(verb, help=f"operator: {verb} using a private credential file")

    send = sub.add_parser("send", help="send a mesh DM")
    send.add_argument("to", help="recipient peer name")
    send.add_argument("--kind", required=True, help="message kind: status, question, answer, unblock, or fyi")
    send.add_argument(
        "--thread",
        default=None,
        metavar="HANDLE",
        help="join HANDLE, or 'new' to originate a card-less thread (#623). "
             "The printed handle is one pasteable token (the gateway UUID). "
             "A post whose from_node equals to_node, or whose from_node is "
             "in --cc, is refused (#185 / #409 — no self-wake).",
    )
    send.add_argument(
        "--cc",
        action="append",
        default=[],
        help="extra recipient (repeatable). from_node in this list is refused.",
    )
    send.add_argument(
        "--reply-to",
        type=int,
        default=None,
        metavar="ID",
        help="id of the message this one answers, sent as reply_to (card #1224). "
             "The gateway refuses an id that does not exist. It binds nothing "
             "by itself and does NOT set thread_id.",
    )
    add_content_args(send)
    _add_common(send)

    reply = sub.add_parser(
        "reply", help="reply to a DM IN ITS OWN THREAD (does NOT close the "
                      "obligation — the close act is `board obligations close`, #562)")
    reply.add_argument("message_id", type=int, help="the DM being replied to")
    reply.add_argument("--kind", default="answer",
                       help="message kind (default: answer). NOT gated — a reply is "
                            "universal across every DM kind.")
    reply.add_argument("--search-limit", type=int, default=200,
                       help="how far back in this inbox to look for the message")
    reply.add_argument("--json", action="store_true",
                       help="machine-readable result. Most callers here are automated "
                            "and both outcomes exit 0, so stdout prose is not a signal. "
                            "READ obligation_check, NOT closed_obligation: the latter is "
                            "a legacy projection of the first closed id and its null "
                            "means cannot-tell OR none OR never-looked. "
                            "obligation_check tells them apart (null = this gateway does "
                            "not report closures at all).")
    add_content_args(reply)
    _add_common(reply)

    ack = sub.add_parser("ack", help="ack one DM, or preview old unread DMs")
    target = ack.add_mutually_exclusive_group(required=True)
    target.add_argument("message_id", nargs="?", type=int, help="the single DM to mark read")
    target.add_argument("--older-than", type=float, metavar="HOURS", help="preview own unread DMs older than HOURS (minimum 1)")
    mode = ack.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="mark the eligible visible IDs read")
    mode.add_argument("--dry-run", action="store_true", help="preview only (bulk default)")
    ack.add_argument("--include-questions", action="store_true", help="include old questions in bulk mode")
    ack.add_argument("--json", action="store_true", help="machine-readable result")
    _add_common(ack)

    inbox = sub.add_parser("inbox", help="read this peer's mesh inbox")
    inbox.add_argument("--unread", action="store_true", help="only unread DMs")
    inbox.add_argument("--limit", type=int, default=20, help="max messages")
    inbox.add_argument("--json", action="store_true", help="print raw JSON")
    inbox.add_argument(
        "--consume",
        action="store_true",
        help="allow the destructive read when the identity was NOT named with --as. "
             "Without it, an ambiently-resolved identity is refused rather than "
             "silently consuming somebody else's unread state.",
    )
    inbox.add_argument(
        "--peek",
        action="store_true",
        help="show the inbox WITHOUT marking anything read (default: reading CONSUMES -- "
             "it marks every DM shown as read for the resolved identity)",
    )
    inbox.add_argument(
        "--thread",
        default=None,
        metavar="HANDLE",
        help="read this thread's ordered set (GET /threads/{handle}) instead of "
             "the inbox. Non-destructive. Handle is the one-token UUID.",
    )
    _add_common(inbox)

    threads = sub.add_parser(
        "threads",
        help="list threads this caller participates in (#623). "
             "Peer identity tokens are scoped by the gateway (FM3); this "
             "command does not widen that.",
    )
    threads.add_argument("--limit", type=int, default=50, help="max threads")
    threads.add_argument("--json", action="store_true", help="print raw JSON")
    _add_common(threads)

    register = sub.add_parser("register", help="self-register this peer")
    register.add_argument(
        "--url",
        default=None,
        help="peer service URL (default: http://<self>:8787)",
    )
    register.add_argument(
        "--capability",
        action="append",
        default=[],
        help="capability as KEY=VALUE; VALUE parsed as JSON when possible",
    )
    register.add_argument(
        "--force",
        action="store_true",
        help="allow register when a local per-peer token file already exists",
    )
    register.add_argument(
        "--replace",
        action="store_true",
        help="REPLACE the advertised capability blob with exactly the "
             "--capability keys given (sends full=true). Default is MERGE: "
             "the peer's currently-registered keys are read first and "
             "re-submitted, so updating one field does not destroy the rest "
             "(#124).",
    )
    _add_common(register)

    # #1577: operator mint. The cell name is the positional argument — this
    # parser deliberately has no --as, so $SWARPH_SELF cannot choose the peer.
    mint = sub.add_parser(
        "mint",
        help="operator: mint a peer token for NAME and write it to --out",
    )
    mint.add_argument(
        "name",
        help="peer to mint; taken from this argument, never from the environment",
    )
    mint.add_argument(
        "--out",
        required=True,
        metavar="FILE",
        help="exclusive create for the once-only peer token (mode 0600)",
    )
    mint.add_argument(
        "--url",
        default=None,
        help="peer service URL (default: http://<name>:8787)",
    )
    mint.add_argument(
        "--gateway",
        default=env_gateway(),
        help="mesh-gateway base URL",
    )
    mint.add_argument(
        "--token-file",
        default=None,
        help="operator credential file (not a cell's own peer token)",
    )

    approve = sub.add_parser("approve", help="operator: review a device code and approve or refuse onboarding")
    approve.add_argument("code")
    decision = approve.add_mutually_exclusive_group(required=True)
    decision.add_argument("--witness", help="ratified peer chosen to receive the client's own-words handshake")
    decision.add_argument("--refuse", action="store_true")
    approve.add_argument("--gateway", default=env_gateway())
    approve.add_argument("--token-file", help="operator credential, never the newcomer's token")
    approve.add_argument("--allow-unsafe-http", action="store_true")

    peers = sub.add_parser(
        "peers",
        help="list registered peers with their reported swarph_cli_version; "
             "--stale-than X names only peers REPORTING older than X, and "
             "names the UNREPORTED separately (#535)",
    )
    peers.add_argument(
        "--stale-than", default=None, metavar="VERSION",
        help="list only peers whose reported swarph_cli_version is older "
             "than VERSION; peers with no reported version are named "
             "UNREPORTED, never counted as current",
    )
    peers.add_argument(
        "--as", dest="self_name", default=None,
        help="optional peer identity. IF OMITTED the ambient shared token "
             "(MESH_GATEWAY_TOKEN) is used — a registry read does not require "
             "a self identity. Pass --as to use a stored per-peer token instead.",
    )
    peers.add_argument(
        "--gateway",
        default=env_gateway(),
        help="mesh-gateway base URL",
    )
    peers.add_argument("--token-file", default=None, help="explicit bearer token file")
    peers.add_argument(
        "--json",
        action="store_true",
        help="emit a JSON list where each peer has ONLY the allowlisted keys "
             "{name, swarph_cli_version, last_seen, health_verdict} (#1513). "
             "swarph_cli_version is the registration-time report stored on "
             "register (#535), never a live probe; health_verdict is null on "
             "today's gateway because GET /peers does not return a status "
             "(server.py:4700-4703); raw /peers rows and capabilities blobs "
             "are never dumped.",
    )

    sidecar = sub.add_parser("sidecar", help="poll inbox and wake a tmux cell")
    sidecar.add_argument("--tmux-target", default=None, help="tmux target pane")
    sidecar.add_argument("--state-dir", default=None, help="state directory")
    sidecar.add_argument("--poll-seconds", type=int, default=_DEFAULT_POLL_S)
    sidecar.add_argument(
        "--wake-min-interval",
        type=int,
        default=_DEFAULT_WAKE_MIN_INTERVAL_S,
        help="minimum seconds between tmux wake prompts",
    )
    sidecar.add_argument("--once", action="store_true", help="poll once and exit")
    _add_common(sidecar)

    wait = sub.add_parser(
        "wait",
        help="block until the next real DM, print it, and exit",
    )
    wait.add_argument("--once", action="store_true", required=True,
                      help="one-shot: exit after the next real DM or the timeout")
    wait.add_argument("--as", dest="self_name", required=True,
                      help="cell whose sidecar inbox to wait on. Required. "
                           "Does not fall back to SWARPH_SELF.")
    wait.add_argument("--max-wait-s", type=float, default=1500,
                      help="give up after this many seconds (default 1500) and "
                           "print the re-arm line. On first start, a row already "
                           "in the inbox is delivered when its created_at is within "
                           "30 s before process start, or any time after it.")
    wait.add_argument("--since", type=int, default=None,
                      help="on first start, deliver ids above this anchor "
                           "instead of seeking past them")

    return p


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--as", dest="self_name", default=None,
        help="sender/self peer. IF OMITTED THIS FALLS BACK TO $SWARPH_SELF -- it does "
             "not fail. On a box where several cells share one environment that is "
             "the box owner's identity, so pass --as explicitly when you are not it.",
    )
    p.add_argument(
        "--gateway",
        default=env_gateway(),
        help="mesh-gateway base URL",
    )
    p.add_argument("--token-file", default=None, help="explicit bearer token file")
    p.add_argument(
        "--no-redact", action="store_true", default=False,
        help="bypass outbound redaction (logged)",
    )


def _peer_token_path(self_name: str) -> Path:
    return Path.home() / ".config" / "swarph" / f"{self_name}.peer_token"


# _TOKEN_KEYS moved to swarph_cli.tokens.TOKEN_KEYS (#332). Not re-exported:
# a second copy of a constant in a second module is precisely how the two token
# PARSERS diverged in the first place. One definition, one address.


def _read_token_file(path: Path) -> str:
    """Read a bearer token from a token file OR an env-style file.

    THE IMPLEMENTATION MOVED to `swarph_cli.tokens.read_token_file` (#332).
    droplet's "one parser behind one flag" work (2026-07-26) lived here, in a
    COMMAND module \u2014 so every other verb either reimplemented it or reached
    into a sibling command's private helper. gpt-ops flagged that during the
    #332 review: `onboard` must not depend on `mesh`'s internals. The parser is
    byte-for-byte unchanged; only its address is.

    This wrapper stays because it is a PATCH POINT: existing suites monkeypatch
    `mesh._read_token_file`, and deleting the name would make those patches
    silently miss (the same trap documented on `_tmux_wake` above).
    """
    from swarph_cli.tokens import read_token_file

    return read_token_file(path)


def _read_secrets_token(path: Path) -> str:
    if not path.exists():
        return ""
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip() == "MESH_GATEWAY_TOKEN":
            return value.strip().strip('"').strip("'")
    return ""


def _resolve_self_name(
    arg: Optional[str],
    *,
    state_dir: Optional[Path] = None,
) -> str:
    name, _ = identity.declared(arg, env=identity.SELF_ONLY)
    if name is not None:
        return name
    if state_dir is not None:
        return state_dir.name
    raise RuntimeError("cannot resolve self identity; pass --as or set SWARPH_SELF")


def _resolve_self_with_source(arg: Optional[str]) -> tuple:
    """(name, source) — WHERE the identity came from, not just what it is.

    >>> A COMMAND THAT ACTS AS SOMEBODY MUST SAY WHO. <<< $SWARPH_SELF is set
    machine-wide on a co-resident box, so a cell that forgets --as silently
    inherits the box owner's identity. It is not an authz hole -- the token really
    is that peer's -- which is precisely why nothing alerts. The 2026-08-18
    fresh-eyes onboarding audit hit this on its FIRST command: a brand-new cell ran
    `swarph mesh inbox` and was shown 20 unread DMs belonging to four other peers.
    Reading consumes, so an unlucky first command marks another peer's queue read,
    silently, exit 0. Same family as board #360 (identity fails TOWARD lab-ovh).
    """
    name, source = identity.declared(arg, env=identity.SELF_ONLY)
    if name is not None:
        return name, ("--as" if source == "flag" else source)
    raise RuntimeError("cannot resolve self identity; pass --as or set SWARPH_SELF")


def _resolve_token(
    self_name: str,
    token_file_arg: Optional[str],
    *,
    allow_peer_token: bool = True,
    identity_is_explicit: bool = True,
) -> str:
    """Delegates to swarph_cli.tokens.resolve_token — see that module for why
    three separate resolvers was the defect, not three separate bugs.

    `identity_is_explicit` defaults True here because every mesh verb reaches
    this through _resolve_self_name, which either took --as, took SWARPH_SELF,
    or derived the name from the state dir the operator pointed at. In all three
    the caller has said which cell it is, so that cell's own credential outranks
    an ambient MESH_GATEWAY_TOKEN — which is the whole fix.

    Parsing goes through tokens.read_token_file — the same strict reader #332
    extracted, which validates latin-1 encodability and names the offending file
    and line. mesh._read_token_file remains as a delegating shim because the
    sidecar suites monkeypatch that name.
    """
    res = tokens.resolve_token(
        self_name,
        token_file_arg,
        env_keys=("MESH_GATEWAY_TOKEN",),
        identity_is_explicit=identity_is_explicit,
        allow_peer_token=allow_peer_token,
        secrets_path=Path.home() / ".swarph" / "secrets.toml",
    )
    if res is not None:
        return res.token
    # #579: the old message named the very file `register` exists to MINT, which
    # reads as a chicken-and-egg to anyone bootstrapping a NEW peer (droplet hit
    # exactly this onboarding friendly-coder, 2026-08-25). `swarph onboard`
    # already explains the operator path; this now says the same thing.
    #
    # >>> THE BOOTSTRAP PARAGRAPH BELONGS TO `register` ALONE. <<< It first shipped
    # unconditionally, so `mesh send`/`reply`/`inbox`/`sidecar` — which all reach here
    # with the default allow_peer_token=True — told a user with a missing token that
    # "minting it is what this command does", which is FALSE for send. Measured in
    # seat-A review of PR #318. allow_peer_token=False is exactly the register path
    # (:848 is its only caller), so it is the condition, not a new flag.
    bootstrap = (
        f"\n"
        f"  If you are BOOTSTRAPPING {self_name!r}, that token does not exist yet:\n"
        f"  minting it is what this command does, so it cannot also be the way in.\n"
        f"  Registering a peer that is not yourself is an OPERATOR action. Another\n"
        f"  cell's per-peer token 403s: `swarph gateway serve` checks names by default.\n"
        f"  Where a gateway is older or runs with MESH_CALLER_BINDING_ENFORCE=0, it is\n"
        f"  simply the wrong credential.\n"
        f"      swarph mesh register --as {self_name} --token-file <operator-token>\n"
        f"      MESH_GATEWAY_TOKEN=<operator-token> swarph mesh register --as {self_name}"
    ) if not allow_peer_token else (
        f"\n"
        f"  If it does not exist yet, {self_name!r} has no credential on this mesh —\n"
        f"  `swarph mesh register` (an OPERATOR action) is what mints one."
    )
    raise RuntimeError(
        f"cannot resolve a mesh credential for {self_name!r}.\n"
        f"\n"
        f"  looked for:  ${{MESH_GATEWAY_TOKEN}}\n"
        f"               {_peer_token_path(self_name)}\n"
        f"\n"
        f"  If {self_name!r} ALREADY EXISTS, its per-peer token is the right\n"
        f"  credential — place it at the path above (mode 600) and re-run.\n"
        + bootstrap
    )



def _require_absolute_gateway_url(url: str) -> None:
    """#578: no gateway host ships as a default.

    Guarding here rather than at the dispatcher is deliberate: the gateway is
    needed only when a REQUEST is made. A dispatcher-level check also fired for
    paths that never touch the network (sidecar target validation, --json shape
    tests) and turned 10 failures into 26. The observable that means
    "unconfigured" is a url that is not absolute — `/peers` instead of
    `http://host:8788/peers` — so key on that.
    """
    if not str(url).startswith(("http://", "https://")):
        # GatewayNotConfigured (a RuntimeError) rather than a bare RuntimeError:
        # cli used to carry TWO refusal shapes for one variable and one remedy —
        # require_gateway at dispatch and this one at request time — so the package
        # disagreed with itself about what "no gateway" raises. One family now.
        raise GatewayNotConfigured(
            "MESH_GATEWAY_URL is not set, and swarph ships no default gateway host.\n"
            "  A baked-in address expires the day that box is retired "
            "(card #578; it happened on 2026-08-25).\n"
            "  Set MESH_GATEWAY_URL=http://<host>:<port>, or pass --gateway.\n"
            f"  (tried to request {url!r})"
        )

def _post_json(
    url: str,
    body: dict,
    token: str,
    *,
    timeout: float = 10.0,
    encoded: bytes | None = None,
) -> tuple[int, dict]:
    _require_absolute_gateway_url(url)
    # event.emit redacts with no chain token, then passes the bytes with the
    # CLI --chain-token already attached. Encoding those bytes again would
    # strip that one value. Every other caller leaves encoded unset.
    if encoded is None:
        data = encode_outbound_json(body, caller="mesh._post_json")
    else:
        data = encoded
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    add_session_header(req)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        try:
            err_body = json.loads(exc.read().decode("utf-8") or "{}")
        except Exception:
            err_body = {"detail": str(exc)}
        return exc.code, err_body
    except urllib.error.URLError as exc:
        return 0, {"detail": str(exc)}


def _http_get_json(
    url: str,
    token: str,
    *,
    timeout: float = 10.0,
) -> tuple[int, dict]:
    _require_absolute_gateway_url(url)
    # #356: refuse a GET whose query names a filter the endpoint does not
    # accept. FastAPI ignores unknown params; the result is an unfiltered
    # superset that reads as a working query.
    from swarph_cli.query_filters import UnknownQueryFilter, refuse_unknown_query_on_url
    try:
        refuse_unknown_query_on_url(url)
    except UnknownQueryFilter as exc:
        return 400, {"detail": str(exc)}
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        try:
            err_body = json.loads(exc.read().decode("utf-8") or "{}")
        except Exception:
            err_body = {"detail": str(exc)}
        return exc.code, err_body
    except urllib.error.URLError as exc:
        return 0, {"detail": str(exc)}


def _parse_capability(spec: str) -> tuple[str, object]:
    if "=" not in spec:
        raise argparse.ArgumentTypeError(f"capability {spec!r} not KEY=VALUE shape")
    key, value = spec.split("=", 1)
    try:
        return key.strip(), json.loads(value)
    except json.JSONDecodeError:
        return key.strip(), value


def _write_secret_file_mode_600(path: Path, value: str) -> None:
    # Home moved to swarph_cli.tokens.write_secret_file (#564-C) — a helper
    # in a COMMAND module is an import-closure trap (the daemon's AST walk
    # reaches function-body imports). Alias kept so call sites stay put.
    from swarph_cli.tokens import write_secret_file
    write_secret_file(path, value)



def _near_names(to: str, names: list) -> list:
    """Candidate peer names for a refused recipient. SEVERAL, deliberately.

    >>> A CONFIDENT SINGLE SUGGESTION CAN ROUTE MAIL TO THE WRONG CELL. <<< Measured
    against the real registry, `drop` scores 0.73 against `droplet` and 0.38 against
    `drop-on-meta-edge` — so plain difflib ranks a REAL, DIFFERENT PEER first while the
    intended one falls below any sane cutoff. `drop` had 17 undelivered messages on
    2026-08-18 and every one was meant for drop-on-meta-edge.

    So: union prefix matches, tail-token matches, and fuzzy matches, and show up to
    three WITHOUT ranking one as the answer. Being handed three names forces a choice;
    being handed one invites a reflex.

    Cutoff is 0.5, not difflib's 0.6 default, because the case that cost three hours —
    `ws-lc` vs `workstation-lc` — scores 0.53.
    """
    lowered = to.lower()
    tail = lowered.rsplit("-", 1)[-1]
    out = []
    for n in names:
        nl = n.lower()
        if nl.startswith(lowered) or lowered.startswith(nl.split("-", 1)[0]):
            out.append(n)                      # prefix either way: drop -> BOTH droplets
        elif tail and len(tail) > 1 and nl.endswith("-" + tail):
            out.append(n)                      # ws-LC -> workstation-LC
    for n in difflib.get_close_matches(to, names, n=3, cutoff=0.5):
        if n not in out:
            out.append(n)
    return out[:3]


def _check_recipient(to: str, gateway: str, token: str) -> str | None:
    """Refuse a send to a peer the LIVE registry does not contain.

    >>> THE LIST MUST BE LIVE, NOT CACHED. <<< A stale local copy refuses a peer that
    registered an hour ago, which turns a typo-guard into an outage for exactly the
    newest cells. The commander's wording when he asked for this: "compare it to the
    live peers list".

    Returns an error message to print, or None to proceed.

    WHY THIS EXISTS: on 2026-08-18 the mesh held 63 undelivered messages across 14
    recipient names that are not peers. The gateway accepts any string as `to_node`,
    stores it, and returns 200. Top two were `drop` (17) and `lab` (16) — ROLE names,
    where the mesh names are drop-on-meta-edge and lab-ovh. Nobody's client said a word.

    >>> IF THE REGISTRY CANNOT BE READ, PROCEED — DO NOT BLOCK. <<< A validator that
    fails closed on its OWN failure converts every gateway hiccup into total messaging
    loss, which is far worse than the bug it prevents. Warn, and send. This is the
    CANNOT-EVALUATE branch and it is deliberately the permissive one, unlike most in
    this codebase, because the cost asymmetry runs the other way.
    """
    status, payload = _http_get_json(f"{gateway.rstrip('/')}/peers", token)
    return _recipient_registry_refusal(to, status, payload)


def _recipient_registry_refusal(to: str, status: int, payload) -> str | None:
    """Apply the CLI recipient rule to a direct or proxy registry response."""

    # >>> EVERY UNEXPECTED SHAPE IS A CANNOT-EVALUATE, NOT AN EXCEPTION. <<< (Copilot,
    # reviewing #263.) The first version guarded the STATUS and the EMPTY case but
    # assumed the BODY was a dict of dicts. A 2xx carrying a bare list or {detail: ...}
    # would raise inside payload.get()/p.get() and propagate — BLOCKING THE SEND, which
    # is the exact opposite of this function's stated contract and of the two tests
    # written to pin it. A guard that fails closed on its own confusion is the outage it
    # was meant to prevent.
    #
    # Same isinstance ladder monitor._verify_self_is_registered already uses
    # (monitor.py:149-156) — reused rather than reinvented.
    def _unchecked(why: str):
        print(f"swarph mesh send: {why} — sending WITHOUT a recipient check",
              file=sys.stderr)
        return None

    if status < 200 or status >= 300:
        return _unchecked(f"could not read the peer registry "
                          f"({status or 'unreachable'})")
    if not isinstance(payload, dict):
        return _unchecked("unexpected /peers shape (not an object)")
    peers = payload.get("peers")
    if not isinstance(peers, list):
        return _unchecked("unexpected /peers shape (no peer list)")
    names = [p.get("name") for p in peers
             if isinstance(p, dict) and isinstance(p.get("name"), str) and p.get("name")]
    if not names:
        return _unchecked("peer registry returned no names")
    # Case-insensitive (droplet, reviewing #263). The registry is the authority on the
    # EXACT spelling, so a capitalised variant of a real peer is still that peer — it
    # would otherwise fall through to the suggestion path and be REFUSED, when
    # _near_names lowercases for its own comparison anyway and would have suggested the
    # very name the caller already typed. An unnecessary refusal is a small failure, but
    # it is a failure of THIS function's only job.
    if to in names or to.lower() in {n.lower() for n in names}:
        return None

    near = _near_names(to, names)
    msg = (f"swarph mesh send: REFUSED — {to!r} is not a registered peer.\n"
           f"  The gateway would accept it, store it, and return 200. Nobody would "
           f"read it.")
    if near:
        # SUGGEST, NEVER SUBSTITUTE. A mesh that silently reroutes a message to
        # whichever name it guessed is a much worse failure than refusing one.
        #
        # SORTED, ONE PER LINE (Copilot, #263): a single line in _near_names' own order
        # reads as a ranked answer with a best guess at the front. These are OPTIONS —
        # `drop` legitimately means either droplet or drop-on-meta-edge, and the whole
        # reason this returns several is that difflib ranks the WRONG one first.
        msg += "\n  Did you mean:\n" + "\n".join(f"    {n}" for n in sorted(near))
    return msg


def _self_wake_refusal(from_node: str, to_node: str, cc: list) -> Optional[str]:
    """#185 / #409: a participant must not be woken by their own post.

    One post, one to_node — the 226 self-wakes were the addressed peer BEING
    the poster, not a fan-out. Refuse from_node == to_node and from_node in cc.
    Returns a message or None.
    """
    if from_node and to_node and from_node == to_node:
        return (
            f"swarph mesh send: REFUSED — from_node {from_node!r} equals to_node. "
            f"A post must not wake its own sender (#185 / #409)."
        )
    cc_hits = [c for c in (cc or []) if c == from_node]
    if cc_hits:
        return (
            f"swarph mesh send: REFUSED — from_node {from_node!r} is in --cc. "
            f"A post must not wake its own sender (#185 / #409)."
        )
    return None


def _originate_thread(gateway: str, token: str, from_node: str, to_node: str) -> tuple:
    """Mint a card-less thread via POST /threads. Returns (uuid, None) or (None, err).

    A bare client UUID on POST /messages 500s — the row must exist in
    claude_threads first. thread_name is an internal key (idempotent mint);
    the HANDLE the caller pastes is the UUID, one token, no quoting.
    """
    stamp = uuid.uuid4().hex[:12]
    # Gateway thread_name max 128. Peers are max 64 each; keep the name short.
    name = f"{from_node}↔{to_node}:t{stamp}"
    if len(name) > 128:
        name = f"t{stamp}"
    status, payload = _post_json(
        f"{gateway.rstrip('/')}/threads",
        {"thread_name": name},
        token,
    )
    if status < 200 or status >= 300 or not isinstance(payload, dict):
        detail = payload.get("detail", payload) if isinstance(payload, dict) else payload
        return None, f"gateway {status}: {detail}"
    handle = payload.get("thread_uuid")
    if not handle or not isinstance(handle, str):
        return None, f"gateway minted no thread_uuid: {payload}"
    # One token: no whitespace, no shell metacharacters.
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", handle):
        return None, f"handle is not a pasteable UUID token: {handle!r}"
    return handle, None


def _run_send(args: argparse.Namespace) -> int:
    try:
        content = resolve_content(args.content, getattr(args, "content_file", None))
    except ContentError as exc:
        print(f"swarph mesh send: {exc}", file=sys.stderr)
        return 1
    content = redact_text(content, opt_out=getattr(args, "no_redact", False), caller="mesh.send") or ""
    self_name = _resolve_self_name(args.self_name)
    token = _resolve_token(self_name, args.token_file)
    cc = list(getattr(args, "cc", None) or [])
    refusal = _self_wake_refusal(self_name, args.to, cc)
    if refusal:
        print(refusal, file=sys.stderr)
        return 1
    body = {
        "from_node": self_name,
        "to_node": args.to,
        "kind": args.kind,
        "content": content,
    }
    if cc:
        body["cc"] = cc
    if getattr(args, "reply_to", None) is not None:
        body["reply_to"] = args.reply_to
    thread_arg = getattr(args, "thread", None)
    if thread_arg:
        if thread_arg == "new":
            handle, err = _originate_thread(args.gateway, token, self_name, args.to)
            if err:
                print(f"swarph mesh send: cannot originate thread — {err}", file=sys.stderr)
                return 1
        else:
            handle = thread_arg.strip()
            if not re.fullmatch(r"[0-9a-fA-F-]{36}", handle):
                print(
                    f"swarph mesh send: REFUSED — thread handle {handle!r} is not "
                    f"one pasteable UUID token (or 'new').",
                    file=sys.stderr,
                )
                return 1
        body["thread_id"] = handle
    refusal = _check_recipient(args.to, args.gateway, token)
    if refusal:
        print(refusal, file=sys.stderr)
        return 1

    with redact_opt_out_context(getattr(args, "no_redact", False)):
        status, payload = _post_json(
            f"{args.gateway.rstrip('/')}/messages",
            body,
            token,
        )
    if status < 200 or status >= 300:
        detail = payload.get("detail", "<gateway error>")
        print(f"swarph mesh send: gateway {status}: {detail}", file=sys.stderr)
        return 1
    line = (
        f"sent id={payload.get('id')} from={payload.get('from_node')} "
        f"to={payload.get('to_node')} kind={payload.get('kind')}"
    )
    handle_out = payload.get("thread_id") or body.get("thread_id")
    if handle_out:
        line += f" thread={handle_out}"
    print(line)
    return 0


def _run_inbox_thread(args: argparse.Namespace, self_name: str, handle: str) -> int:
    """Ordered set for one thread. Non-destructive. FM3 scoping is the gateway's."""
    handle = (handle or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", handle):
        print(
            f"swarph mesh inbox: REFUSED — thread handle {handle!r} is not "
            f"one pasteable UUID token.",
            file=sys.stderr,
        )
        return 1
    token = _resolve_token(self_name, args.token_file)
    url = f"{args.gateway.rstrip('/')}/threads/{handle}?limit={int(args.limit)}"
    status, payload = _http_get_json(url, token)
    if status < 200 or status >= 300:
        detail = payload.get("detail", "<gateway error>") if isinstance(payload, dict) else payload
        print(f"swarph mesh inbox: gateway {status}: {detail}", file=sys.stderr)
        return 1
    msgs = payload.get("messages") if isinstance(payload, dict) else None
    if msgs is None:
        print(f"swarph mesh inbox: unexpected /threads shape: {payload}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(payload, indent=2, default=str))
        return 0
    print(f"thread {handle} ({len(msgs)} message(s), identity {self_name})")
    for dm in msgs:
        print(_format_inbox_line(dm))
    if not msgs:
        print("  empty")
    return 0


def _run_threads(args: argparse.Namespace) -> int:
    """List threads. Gateway scopes a peer-identity token to participants (FM3)."""
    self_name = _resolve_self_name(args.self_name)
    token = _resolve_token(self_name, args.token_file)
    url = f"{args.gateway.rstrip('/')}/threads?limit={int(args.limit)}"
    status, payload = _http_get_json(url, token)
    if status < 200 or status >= 300:
        detail = payload.get("detail", "<gateway error>") if isinstance(payload, dict) else payload
        print(f"swarph mesh threads: gateway {status}: {detail}", file=sys.stderr)
        return 1
    rows = payload.get("threads") if isinstance(payload, dict) else None
    if rows is None:
        print(f"swarph mesh threads: unexpected shape: {payload}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(payload, indent=2, default=str))
        return 0
    print(f"threads {self_name} ({len(rows)})")
    for r in rows:
        uid = r.get("thread_uuid") or ""
        topic = sanitize_terminal(r.get("topic") or "")
        pair = sanitize_terminal(r.get("peer_pair") or "")
        print(f"{uid}  {pair}  {topic}")
    return 0


def _find_inbox_message(gateway: str, token: str, self_name: str,
                        message_id: int, limit: int):
    """The DM being replied to, or (None, reason). Never raises, never guesses.

    >>> THERE IS NO GET /messages/{id}. <<< The gateway exposes a filtered LIST and a
    per-message read-receipt, so a reply has to find its target by scanning this
    peer's own inbox. That is a BOUNDED search, and the bound is the interesting
    part: a message older than `limit` is INDISTINGUISHABLE from one that never
    existed unless the refusal says which was searched. "not found" alone would send
    the operator hunting for a delivery bug that is really a paging window.
    """
    st, d = _http_get_json(
        f"{gateway.rstrip('/')}/messages?to_node={self_name}&limit={int(limit)}", token)
    if not (st and 200 <= st < 300):
        return None, f"gateway {st or 'unreachable'}: {d.get('detail', d) if isinstance(d, dict) else d}"
    msgs = d if isinstance(d, list) else d.get("messages", [])
    for m in msgs:
        if int(m.get("id", -1)) == int(message_id):
            return m, None
    return None, (
        f"message {message_id} is not in {self_name}'s inbox "
        f"(searched the most recent {len(msgs)} of --search-limit {limit}). "
        f"It may be older than that window, or addressed to a different peer — "
        f"those are different problems and this cannot tell them apart."
    )


def _reply_ack_hint(message_id: int) -> str:
    return f"use swarph_dm_ack({message_id}) or 'swarph mesh ack {message_id}' instead"


def _reply_failure(status: int, payload: dict, message_id: int) -> str:
    detail = payload.get("detail", payload) if isinstance(payload, dict) else payload
    error = f"gateway {status}: {detail}"
    if status == 403 and detail == "push-only service":
        error += f"; {_reply_ack_hint(message_id)}"
    return error


def _run_reply(args: argparse.Namespace) -> int:
    """Reply to a DM IN ITS THREAD. Since #562 this does NOT close the
    obligation — closing is the distinct act `board obligations close`
    (POST /board/obligations/{id}/close); the reply path only REMINDS via
    the open_obligations field.

    >>> A REPLY IS UNIVERSAL ACROSS KINDS, DELIBERATELY. <<< The spec's constraint:
    not gated by kind. Gating would mean a peer could owe you an answer on a DM whose
    kind nobody thought to allow, and the obligation would be unanswerable through
    the product — the exact "waiting on a seat" shape #307 exists to kill.

    >>> AND A THREADLESS REPLY MUST NOT REPORT THE SAME LINE AS A THREADED ONE. <<<
    Most DMs carry no thread. Refusing them would make this verb useless for the
    common case; sending them silently would let an operator believe they had closed
    an obligation when nothing could have closed. So both are SENT and the two
    outcomes PRINT DIFFERENTLY. One message for two causes hides which one happened.
    """
    try:
        content = resolve_content(args.content, getattr(args, "content_file", None))
    except ContentError as exc:
        print(f"swarph mesh reply: {exc}", file=sys.stderr)
        return 1
    content = redact_text(content, opt_out=getattr(args, "no_redact", False), caller="mesh.reply") or ""
    self_name = _resolve_self_name(args.self_name)
    token = _resolve_token(self_name, args.token_file)
    gw = args.gateway.rstrip("/")

    original, why = _find_inbox_message(gw, token, self_name,
                                        args.message_id, args.search_limit)
    if original is None:
        print(f"swarph mesh reply: {why}", file=sys.stderr)
        return 1

    to_node = original.get("from_node")
    if not to_node:
        print(f"swarph mesh reply: message {args.message_id} has no sender recorded, "
              f"so there is nobody to reply TO.", file=sys.stderr)
        return 1

    body = {"from_node": self_name, "to_node": to_node,
            "kind": args.kind, "content": content}
    thread_id = original.get("thread_id")
    if thread_id:
        body["thread_id"] = thread_id

    with redact_opt_out_context(getattr(args, "no_redact", False)):
        status, payload = _post_json(f"{gw}/messages", body, token)
    if status < 200 or status >= 300:
        print(f"swarph mesh reply: {_reply_failure(status, payload, args.message_id)}", file=sys.stderr)
        return 1

    # >>> THIS COMMAND CANNOT KNOW WHETHER AN OBLIGATION CLOSED, AND THE FIRST VERSION
    # SAID IT DID. <<< POST /messages returns id/from/to/kind/thread_id/created_at —
    # no close fact. Closing is #307 Task 2's SIDE EFFECT and it fails OPEN for a
    # ghost holder, a non-holder, or no row at all. So "an open obligation is now
    # closed" was prose asserted on exit 0 — THE EXACT SHAPE OF "#91 is waiting on a
    # seat", written inside the tool built to kill it. (grok-researcher, blocking
    # review on PR #253.) The threadless branch was already honest; this one now
    # matches it. Report the fact that was returned; name the thing that was not.
    #
    # >>> #525 SHIPPED THE CLOSE FACT, SO THE DISCLAIMER IS NOW CONDITIONAL ON THE SERVER
    # THAT ANSWERED — NOT ON A VERSION, A DATE, OR ANYTHING ANYONE HAS TO REMEMBER. <<<
    # The gateway returns `obligation_check` (no_thread / checked / not_applicable /
    # not_checked) alongside `closed_obligations`. Gate on the FIELD'S PRESENCE:
    #
    #   present  -> report the server's fact, which is the whole point of the card
    #   absent   -> keep the disclaimer, because the server really did not say
    #
    # A merge is not a deploy. #123 merged at 09:54 while the live gateway had been up
    # since the previous morning, serving pre-#525 code with no signal anywhere that the
    # two had diverged (card #496, one layer over). Keying on a version would have made
    # this command assert a fact the running server was not returning. Keying on the field
    # means it corrects itself the moment the gateway restarts and nobody sequences
    # anything. (drop-on-meta-edge, who measured the pid and the mtime.)
    #
    # AND IT HONOURS grok's PR #253 REVIEW RATHER THAN REVERSING IT: the rule was never
    # assert what you do not know. When the server does not say, this still does not claim.
    # PRESENCE, not truthiness. `if check:` would be a PROXY for this -- correct today
    # only because all four values happen to be non-empty strings, and silently wrong the
    # day one of them becomes "" or null. The comment above states presence; this is the
    # line that implements it. (drop-on-meta-edge, PR #270.)
    has_check = "obligation_check" in payload
    check = payload.get("obligation_check")
    closed = payload.get("closed_obligations")
    if args.json:
        print(json.dumps({
            "id": payload.get("id"), "to_node": to_node, "kind": args.kind,
            "thread_id": thread_id,
            # attached_to_thread is what this command KNOWS on its own. Deliberately not
            # named closed_obligation: an automated caller must not read a delivery fact
            # as a closure fact. (gpu-wsl: both outcomes return 0 and most callers here
            # are automated, so stdout prose is not a signal.)
            "attached_to_thread": bool(thread_id),
            # `null` on BOTH keys when the server said nothing — which is what an older
            # gateway is. A caller distinguishes "no obligation closed" from "this server
            # cannot tell me" by obligation_check being null, exactly as the server-side
            # field distinguishes them for itself.
            "closed_obligations": closed if has_check else None,
            "obligation_check": check,
            # >>> KEPT AS A PRECAUTION, NOT BECAUSE A CALLER WAS MEASURED NEEDING IT
            # -- AND THOSE JUSTIFY DIFFERENT AMOUNTS OF PERMANENCE. <<< There is NO
            # in-tree consumer of this key outside this command and its tests; the
            # caller doing `.get("closed_obligation", False)` is hypothetical. What is
            # real is that deleting a published key turns "cannot tell" into a
            # confident False for any such caller on the very day closures started
            # being reported, which is a silent downgrade nobody would see.
            #
            # AND IT IS AMBIGUOUS BY DESIGN: null here means cannot-tell OR looked-and-
            # none OR never-looked -- the exact ambiguity #525 exists to kill,
            # surviving inside the PR that ships the fix. Read `obligation_check` to
            # tell them apart; this key cannot. Said in --json's help too, where a
            # caller looks before writing .get. (drop-on-meta-edge, PR #270.)
            "closed_obligation": (closed[0] if has_check and closed else None),
        }, indent=2))
        return 0
    if check:
        if closed:
            ids = ", ".join(f"#{i}" for i in closed)
            print(f"replied id={payload.get('id')} to={to_node} kind={args.kind} "
                  f"in thread {thread_id} — CLOSED obligation {ids} (reported by the "
                  f"gateway, not inferred here).")
        elif check == "checked":
            print(f"replied id={payload.get('id')} to={to_node} kind={args.kind} "
                  f"in thread {thread_id} — the gateway LOOKED and closed nothing: no "
                  f"obligation on this thread is held by {self_name}.")
        else:
            print(f"replied id={payload.get('id')} to={to_node} kind={args.kind} "
                  f"— no obligation lookup ran ({check}), so nothing closed.")
    elif thread_id:
        print(f"replied id={payload.get('id')} to={to_node} kind={args.kind} "
              f"in thread {thread_id} — if {self_name} holds an open obligation on "
              f"this thread the gateway closes it, and THIS COMMAND CANNOT CONFIRM "
              f"THAT: this gateway returns no close fact. Check the card.")
    else:
        print(f"replied id={payload.get('id')} to={to_node} kind={args.kind} "
              f"(ordinary DM; no thread, closes no obligation)")
    return 0


def _ack_one(gateway: str, token: str, message_id: int) -> dict:
    status, body = _post_json(f"{gateway.rstrip('/')}/messages/{message_id}/read", {}, token)
    if not 200 <= status < 300:
        detail = body.get("detail", body) if isinstance(body, dict) else body
        return {"error": f"gateway {status or 'unreachable'}: {detail}", "status": status}
    if not isinstance(body, dict) or type(body.get("id")) is not int or body["id"] != message_id:
        return {"error": "gateway did not confirm the requested DM acknowledgement"}
    return {"acked": message_id, "read_at": body.get("read_at")}


def _run_ack(args: argparse.Namespace) -> int:
    if args.older_than is not None:
        from swarph_cli.ack_old import mark_read_old
        result = mark_read_old(args.older_than, not args.apply, args.include_questions,
                               self_name=args.self_name, gateway=args.gateway, token_file=args.token_file)
        print(json.dumps(result))
        return int("error" in result)
    if args.apply or args.dry_run or args.include_questions:
        raise RuntimeError("bulk ack options require --older-than HOURS")
    if args.message_id <= 0:
        raise RuntimeError("mesh ack requires a positive message id")
    self_name = _resolve_self_name(args.self_name)
    token = _resolve_token(self_name, args.token_file)
    result = _ack_one(args.gateway, token, args.message_id)
    if "error" in result:
        print(f"swarph mesh ack: {result['error']}", file=sys.stderr)
        return 1
    print(json.dumps(result) if args.json else f"marked message {args.message_id} read")
    return 0


_BULK_READ_MAX = 500


def _mark_read(gateway: str, token: str, messages: list) -> list:
    """Mark every unread DM we just surfaced as read. Best-effort.

    One POST /messages/read per 500 ids. The gateway's single worker spends a
    synchronous sqlite write on every request, so a per-id loop is how a drain
    turns into HTTP 503. A 404 means that route is not on this gateway yet, and
    only then does this fall back to one POST per id.

    A mark-read failure must NEVER fail the listing — the caller has already seen
    the messages, and losing the read receipt is strictly less bad than losing them.
    """
    base = gateway.rstrip("/")
    ids = []
    for dm in messages:
        if isinstance(dm, dict):
            if dm.get("read_at"):
                continue
            msg_id = dm.get("id")
        else:
            msg_id = dm
        if msg_id is None:
            continue
        ids.append(msg_id)
    failed = []
    for start in range(0, len(ids), _BULK_READ_MAX):
        chunk = ids[start:start + _BULK_READ_MAX]
        try:
            status, _ = _post_json(f"{base}/messages/read", {"ids": chunk}, token)
        except Exception:  # network, DNS, timeout — never break the listing
            failed.extend(chunk)
            continue
        if status == 404:
            for msg_id in chunk:
                try:
                    one, _ = _post_json(f"{base}/messages/{msg_id}/read", {}, token)
                    if one < 200 or one >= 300:
                        failed.append(msg_id)
                except Exception:
                    failed.append(msg_id)
            continue
        if status < 200 or status >= 300:
            failed.extend(chunk)
    if failed:
        print(
            f"swarph mesh inbox: mark-read failed for id(s) {failed} "
            "(messages shown above; they will be re-listed as unread)",
            file=sys.stderr,
        )
    return failed


def _run_inbox(args: argparse.Namespace) -> int:
    self_name, id_source = _resolve_self_with_source(args.self_name)
    thread_handle = getattr(args, "thread", None)
    if thread_handle:
        return _run_inbox_thread(args, self_name, thread_handle)

    # >>> A DESTRUCTIVE READ UNDER AN UNNAMED IDENTITY IS REFUSED, NOT WARNED. <<<
    # Printing the identity was the first fix and it is not sufficient, for two
    # reasons drop established in review of PR #247:
    #   1. THE USERS ARE AGENTS. A line of output is not a control for a caller that
    #      pipes to head/tail -- demonstrated first-party the same night, when lab
    #      piped `swarph ratify` to tail, saw steps 3-4 of 6, and misread a SUCCESS
    #      as a failure. A warning nobody reads is not a warning.
    #   2. THE HARM IS ASYMMETRIC AND UNOBSERVABLE BY THE VICTIM. Reading consumes,
    #      the loss is irreversible, and the peers whose unread state is destroyed
    #      cannot see it happen. A warning informs the one actor who is NOT harmed.
    # So: refuse only where BOTH conditions hold -- the identity was inferred rather
    # than named, AND the operation is destructive. Naming --as, or opting in with
    # --consume, proceeds exactly as before. Every internal caller already passes
    # --as, so this refuses nothing the mesh does to itself.
    destructive = not getattr(args, "peek", False)
    if destructive and id_source != "--as" and not getattr(args, "consume", False):
        print(
            f"swarph mesh inbox: REFUSING a destructive read as {self_name!r}, an "
            f"identity taken from {id_source} rather than named with --as.\n"
            f"  Reading marks every DM shown as READ, and that is not reversible.\n"
            f"  If you meant {self_name}: swarph mesh inbox --as {self_name}\n"
            f"  To look without consuming:  swarph mesh inbox --peek\n"
            f"  To proceed anyway:          swarph mesh inbox --consume",
            file=sys.stderr,
        )
        return 1

    token = _resolve_token(self_name, args.token_file)
    params = {"to": self_name, "limit": str(args.limit)}
    if args.unread:
        params["unread_only"] = "true"
    url = f"{args.gateway.rstrip('/')}/messages?{urllib.parse.urlencode(params)}"
    status, payload = _http_get_json(url, token)
    if status < 200 or status >= 300:
        detail = payload.get("detail", "<gateway error>")
        print(f"swarph mesh inbox: gateway {status}: {detail}", file=sys.stderr)
        return 1
    messages = payload.get("messages", [])
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        if not getattr(args, "peek", False):
            _mark_read(args.gateway, token, messages)
        return 0
    # The identity is printed BEFORE the mail, on every path including empty --
    # an inbox you cannot attribute is worse than no inbox, and the empty case is
    # exactly where a wrong identity looks like good news.
    print(f"inbox {self_name} (identity from {id_source})")
    if not messages:
        print("  empty")
        return 0
    for dm in messages:
        print(_format_inbox_line(dm))
    if not getattr(args, "peek", False):
        _mark_read(args.gateway, token, messages)
        # >>> CONSUMPTION ANNOUNCES ITSELF. <<< Marking read is destructive and was
        # previously silent, so consuming the WRONG peer's queue produced no signal
        # at all. Not inverted to peek-by-default: PullSink -- the default monitor
        # sink -- advances its ledger on exactly this ACK, so a peek default would
        # leave `monitor status` reporting DMs pending forever.
        print(f"  marked {len(messages)} read as {self_name}")
    return 0


def _run_register(args: argparse.Namespace) -> int:
    self_name = _resolve_self_name(args.self_name)
    token_path = _peer_token_path(self_name)
    if token_path.exists() and not args.force:
        print(
            f"swarph mesh register: token file already exists: {token_path}. "
            "Use --force to re-register without clobbering by accident.",
            file=sys.stderr,
        )
        return 1
    token = _resolve_token(self_name, args.token_file, allow_peer_token=False)
    caps = {}
    for spec in args.capability:
        key, value = _parse_capability(spec)
        caps[key] = value
    # >>> #124, CLIENT HALF: MERGE OVER THE STORED BLOB BY DEFAULT. <<< The
    # gateway replaces capabilities wholesale, so submitting only the keys
    # this invocation cares about silently destroys the rest (gemini-
    # researcher's role/agent_type, lost to a model_default update). Read
    # the peer's currently-registered blob and re-submit it merged:
    # submitted keys override, stored-only keys survive. --replace opts into
    # the deliberate wholesale replace (full=true, which the gateway's #124
    # guard accepts without its 409). A register that CANNOT READ the
    # registry — first registration, gateway unreachable — proceeds with
    # what it has: the read must never BLOCK the write; there is nothing to
    # destroy on a row that does not exist yet.
    gateway = args.gateway.rstrip("/")
    stored_caps: dict = {}
    found_stored_caps = False
    if not args.replace:
        gstatus, gpayload = _http_get_json(f"{gateway}/peers/{self_name}", token)
        if gstatus == 200 and isinstance(gpayload.get("capabilities"), dict):
            stored_caps = gpayload["capabilities"]
            found_stored_caps = True
    if args.replace:
        merged = caps or {"can_claim_tasks": True}
    elif found_stored_caps or caps:
        merged = {**stored_caps, **caps}
    else:
        merged = {"can_claim_tasks": True}
    # #535: report what version this cell RUNS, on every register — a
    # SUBMITTED key, so the merge refreshes it on re-register and preserves
    # it across partial updates. Without a stored version field, "who is
    # stale" is unanswerable and "the fix propagates" is unfalsifiable.
    merged["swarph_cli_version"] = swarph_cli.__version__
    body = {
        "name": self_name,
        "url": args.url or f"http://{self_name}:8787",
        "capabilities": merged,
    }
    if args.replace:
        body["full"] = True
    status, payload = _post_json(
        f"{args.gateway.rstrip('/')}/peers/register",
        body,
        token,
    )
    if status < 200 or status >= 300:
        detail = payload.get("detail", "<gateway error>")
        print(f"swarph mesh register: gateway {status}: {detail}", file=sys.stderr)
        return 1
    peer_token = payload.get("peer_token")
    token_status = payload.get("token_status")
    if peer_token:
        _write_secret_file_mode_600(token_path, peer_token)
        print(
            f"registered {payload.get('name', self_name)} "
            f"token_status={token_status or 'minted'} token_file={token_path}"
        )
        return 0
    print(
        f"registered {payload.get('name', self_name)} "
        f"token_status={token_status or 'existing'}; no new token returned"
    )
    return 0


def _ensure_dir_0700(directory: Path) -> None:
    """Create directory and any missing parents at mode 0700.

    mkdir's mode is masked by umask, so chmod after the create. Directories
    that already exist are left alone — chmodding a shared parent (the home
    directory, /tmp) is not this command's job.
    """
    if directory.exists():
        return
    parent = directory.parent
    if parent != directory:
        _ensure_dir_0700(parent)
    try:
        os.mkdir(directory, 0o700)
    except FileExistsError:
        return
    os.chmod(directory, 0o700)


def _mint_public_detail(payload: object) -> str:
    """A gateway error string that cannot be a credential dump."""
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if not isinstance(detail, str) or not detail:
        return "gateway error"
    if "peer_token" in detail or "Bearer " in detail:
        return "gateway error"
    return detail


def _mint_binding_cause(detail: str) -> str:
    """Name the credential the gateway actually refused with.

    A per-peer token's 403 says "caller-binding: authenticated peer ...".
    An SSO credential's 403 says "caller-binding: SSO identity ..."
    (mesh-gateway server.py). Any other bound credential stays named as
    bound — calling every 403 a per-peer token is how an SSO refusal was
    misreported.
    """
    if "SSO identity" in detail:
        return "an SSO identity"
    if "authenticated peer" in detail:
        return "a per-peer token"
    if "cell-join" in detail:
        return "a cell-join credential"
    return "a bound credential"


def _mint_binding_refusal(detail: str, name: str, out_path: Path) -> str:
    cause = _mint_binding_cause(detail)
    return (
        f"swarph mesh mint: this credential is {cause}; "
        "an operator credential is required.\n"
        f"  Minting {name} is an operator action. Use the operator token, "
        "not a cell's own peer token.\n"
        f"      swarph mesh mint {name} --token-file <operator-token> "
        f"--out {out_path}"
    )


def _run_mint(args: argparse.Namespace) -> int:
    """``swarph mesh mint <name> --out FILE`` — operator mint (#1577).

    The peer name is args.name. defer_token_mint is always false: this verb
    exists to mint, including on an established mesh where ``swarph onboard``
    defers. The operator credential is --token-file or $MESH_GATEWAY_TOKEN,
    never the named cell's own peer-token file.

    The exclusive file is created and forced to mode 0600 before the register
    request, and removed again unless a token was actually written. Native
    Windows is refused before that create.
    """
    # Real platform, checked before any create and before any request.
    # os.fchmod is not a usable Windows mode API; operators run this from
    # Linux or WSL.
    if os.name == "nt" or sys.platform == "win32":
        print(
            "swarph mesh mint: refusing to mint on native Windows. "
            "Run the command from Linux or WSL.",
            file=sys.stderr,
        )
        return 1

    name = args.name
    out_path = Path(args.out).expanduser()
    # Refuse before any HTTP call. A register that succeeds and then finds
    # the file taken has already burned the once-only mint. A symlink is
    # an existing path even when its target is missing; do not follow it.
    if out_path.exists() or out_path.is_symlink():
        print(
            f"swarph mesh mint: refusing to write {out_path}: file already exists",
            file=sys.stderr,
        )
        return 1

    res = tokens.resolve_token(
        None,
        args.token_file,
        env_keys=("MESH_GATEWAY_TOKEN",),
        identity_is_explicit=False,
        allow_peer_token=False,
        secrets_path=None,
    )
    if res is None or not res.token:
        print(
            "swarph mesh mint: no operator credential.\n"
            "  Pass --token-file <operator-token> or set MESH_GATEWAY_TOKEN "
            "to the operator token, not a cell's own peer token.",
            file=sys.stderr,
        )
        return 1
    operator_token = res.token

    parent = out_path.parent
    if parent and str(parent) not in ("", "."):
        try:
            _ensure_dir_0700(parent)
        except OSError:
            print(
                f"swarph mesh mint: could not create {out_path}. Nothing was written.",
                file=sys.stderr,
            )
            return 1

    # Open and fchmod BEFORE the register POST, and before any byte is
    # written. The mint is once-only: a path we cannot keep must not burn
    # a generation. This is not tokens.write_secret_file — that helper
    # truncates, and it chmods only after the bytes are written.
    try:
        fd = os.open(out_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        print(
            f"swarph mesh mint: refusing to write {out_path}: file already exists",
            file=sys.stderr,
        )
        return 1
    except OSError:
        print(
            f"swarph mesh mint: could not create {out_path}. Nothing was written.",
            file=sys.stderr,
        )
        return 1

    wrote = False
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            print(
                f"swarph mesh mint: could not create {out_path}. Nothing was written.",
                file=sys.stderr,
            )
            return 1

        gateway = str(args.gateway or "").rstrip("/")
        body = {
            "name": name,
            "url": args.url or f"http://{name}:8787",
            "capabilities": {"can_claim_tasks": True},
            "defer_token_mint": False,
        }
        try:
            status, payload = _post_json(
                f"{gateway}/peers/register",
                body,
                operator_token,
            )
        except GatewayNotConfigured:
            raise
        except Exception:
            print(
                "swarph mesh mint: gateway register request failed",
                file=sys.stderr,
            )
            return 1
        if not isinstance(payload, dict):
            payload = {}

        detail = payload.get("detail")
        if status == 403 and isinstance(detail, str) and "caller-binding" in detail:
            print(_mint_binding_refusal(detail, name, out_path), file=sys.stderr)
            return 1
        if status < 200 or status >= 300:
            print(
                f"swarph mesh mint: gateway {status}: {_mint_public_detail(payload)}",
                file=sys.stderr,
            )
            return 1

        # token_status=existing wins even if a token field is unexpectedly set:
        # nothing is written, and the body (which can carry a secret) is not printed.
        if payload.get("token_status") == "existing":
            print(
                f"swarph mesh mint: token_status=existing for {name}; nothing was written.\n"
                f"An operator must DELETE /peers/{name} first, which purges the old "
                f"token and writes a revocation row; the next register then mints a "
                f"fresh generation.",
                file=sys.stderr,
            )
            return 1

        peer_token = payload.get("peer_token")
        if (
            not isinstance(peer_token, str)
            or not peer_token
            or "\n" in peer_token
            or "\r" in peer_token
        ):
            shown = payload.get("token_status")
            print(
                f"swarph mesh mint: gateway minted no token for {name} "
                f"(token_status={shown!r}); nothing was written.",
                file=sys.stderr,
            )
            return 1

        try:
            # Same fd from the exclusive create. closefd stays false so the
            # cleanup below still owns the descriptor.
            fp = os.fdopen(fd, "w", encoding="utf-8", closefd=False, newline="\n")
            try:
                fp.write(peer_token)
                fp.write("\n")
                fp.flush()
                os.fsync(fd)
                wrote = True
            finally:
                fp.close()
        except Exception:
            print(
                f"swarph mesh mint: could not write {out_path}. The token is not shown.",
                file=sys.stderr,
            )
            return 1

        # key_generation is not in the register JSON. Read it back as the new
        # peer. A failed read is still a mint: the file stays, the token is
        # not printed. Never log the Authorization header or the token.
        try:
            wstatus, who = _http_get_json(f"{gateway}/whoami", peer_token)
        except Exception:
            wstatus, who = 0, {}
        gen = who.get("key_generation") if isinstance(who, dict) else None
        if wstatus == 404:
            # Older server without /whoami: probe the minted peer token against
            # /messages to verify it authenticates without printing the token.
            qname = urllib.parse.quote(name, safe="")
            try:
                mstatus, _ = _http_get_json(
                    f"{gateway}/messages?to={qname}&limit=1", peer_token
                )
            except Exception:
                mstatus = 0
            if mstatus == 200:
                print(
                    f"swarph mesh mint: wrote {out_path} "
                    "(key generation could not be read; this server has no /whoami)."
                )
                return 0
            print(
                f"swarph mesh mint: wrote {out_path} but key generation could not be read "
                f"(fallback check returned HTTP {mstatus})",
                file=sys.stderr,
            )
            return 1
        if wstatus != 200 or type(gen) is not int:
            print(
                f"swarph mesh mint: wrote {out_path} but key generation could not be read",
                file=sys.stderr,
            )
            return 1
        print(f"swarph mesh mint: {out_path} key_generation={gen}")
        return 0
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        if not wrote:
            try:
                os.unlink(out_path)
            except OSError:
                pass


def _version_tuple(text: object) -> Optional[tuple[int, ...]]:
    """Parse "0.45.1" into (0, 45, 1). Returns None for anything that is not
    a dotted-numeric version — an unparseable version is UNMEASURABLE, not
    current (#535's falsifier clause)."""
    if not isinstance(text, str):
        return None
    parts = text.strip().split(".")
    if not parts or any(not p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts)


def _version_is_stale(reported: object, cutoff: str) -> Optional[bool]:
    """True = reported is older than cutoff; False = current-or-newer;
    None = unmeasurable (missing/unparseable). Numeric tuple compare, so
    0.45.10 > 0.45.9 — lexicographic would call 0.9.0 newer than 0.10.0."""
    have, want = _version_tuple(reported), _version_tuple(cutoff)
    if have is None or want is None:
        return None
    width = max(len(have), len(want))
    return have + (0,) * (width - len(have)) < want + (0,) * (width - len(want))


# #1513: partner clients (A-I-D chantier 37) get a fixed allowlisted shape per
# peer — never the raw /peers row or its capabilities blob, which can carry
# claude-service /health snapshots, host paths, URLs, and other internals.
# swarph_cli_version is the registration-time report stored by `mesh register`.
_PEERS_JSON_ALLOWLIST: tuple[str, ...] = (
    "name",
    "swarph_cli_version",
    "last_seen",
    "health_verdict",
)


def _peer_json_row(p: dict) -> dict:
    """Project one /peers row onto _PEERS_JSON_ALLOWLIST (#1513).

    swarph_cli_version is read strictly from capabilities.swarph_cli_version,
    matching _run_peers so --stale-than and --json never disagree.
    last_health in GET /peers is a timestamp (mesh-gateway server.py:5257),
    never a verdict, so health_verdict comes only from health_verdict or
    last_health_status and is None (JSON null) otherwise.
    """
    caps = p.get("capabilities")
    raw_ver = caps.get("swarph_cli_version") if isinstance(caps, dict) else None
    version = (
        raw_ver.strip()
        if isinstance(raw_ver, str) and _version_tuple(raw_ver) is not None
        else None
    )
    last_seen = p.get("last_seen") if isinstance(p.get("last_seen"), str) else None
    raw_health = (
        p.get("health_verdict")
        if p.get("health_verdict") is not None
        else p.get("last_health_status")
    )
    if isinstance(raw_health, dict):
        raw_health = raw_health.get("status") or raw_health.get("verdict")
    health_verdict = raw_health if isinstance(raw_health, str) else None
    full_row = {
        **p,
        "name": p["name"],
        "swarph_cli_version": version,
        "last_seen": last_seen,
        "health_verdict": health_verdict,
    }
    return {k: full_row[k] for k in _PEERS_JSON_ALLOWLIST}


def _run_peers(args: argparse.Namespace) -> int:
    """#535: answer "which peers run older than X" from the STORED field —
    never by asking each cell out of band, never by assuming.

    A registry READ does not require a self identity: an operator asking
    "who is stale" on any box with the shared token is not acting AS a
    cell. --as still works (its peer token outranks the ambient one)."""
    from swarph_cli.tokens import resolve_token
    resolution = resolve_token(args.self_name, args.token_file,
                               identity_is_explicit=bool(args.self_name))
    if resolution is None:
        print("swarph mesh peers: no token (set MESH_GATEWAY_TOKEN, pass "
              "--token-file, or --as a peer with a stored token)",
              file=sys.stderr)
        return 2
    token = resolution.token
    gateway = args.gateway.rstrip("/")
    status, payload = _http_get_json(f"{gateway}/peers", token)
    if status < 200 or status >= 300:
        detail = payload.get("detail", "<gateway error>") if isinstance(payload, dict) else "<gateway error>"
        print(f"swarph mesh peers: gateway {status}: {detail}", file=sys.stderr)
        return 1
    peers = payload.get("peers") if isinstance(payload, dict) else None
    if not isinstance(peers, list):
        print("swarph mesh peers: unexpected /peers shape (no peer list)",
              file=sys.stderr)
        return 1

    cutoff = args.stale_than
    if cutoff is not None and _version_tuple(cutoff) is None:
        print(f"swarph mesh peers: --stale-than {cutoff!r} is not a "
              f"dotted-numeric version", file=sys.stderr)
        return 2

    stale, unreported, current = [], [], []
    json_rows: list[dict] = []
    for p in peers:
        if not isinstance(p, dict) or not isinstance(p.get("name"), str):
            continue
        caps = p.get("capabilities")
        version = caps.get("swarph_cli_version") if isinstance(caps, dict) else None
        version_is_valid = _version_tuple(version) is not None
        verdict = _version_is_stale(version, cutoff) if cutoff else None
        if cutoff and verdict is True:
            stale.append((p["name"], version))
            json_rows.append(_peer_json_row(p))
        elif not version_is_valid:
            unreported.append(p["name"])
            json_rows.append(_peer_json_row(p))
        else:
            current.append((p["name"], version))
            if not cutoff:
                json_rows.append(_peer_json_row(p))

    if getattr(args, "json", False):
        print(json.dumps(json_rows, indent=2))
        return 0

    if cutoff:
        for name, version in stale:
            print(f"STALE       {name}  reports {version} (< {cutoff})")
        for name in unreported:
            # Named, never silently counted as current: absence of the field
            # is unmeasurability, not health — the falsifier clause.
            print(f"UNREPORTED  {name}  (no swarph_cli_version — unmeasurable, "
                  f"NOT known-current)")
        print(f"{len(stale)} stale, {len(unreported)} unreported, "
              f"{len(current)} current (cutoff {cutoff})")
    else:
        for name, version in current:
            print(f"{name}  {version or 'UNREPORTED'}")
        for name in unreported:
            print(f"{name}  UNREPORTED")
    return 0


def _default_sidecar_state_dir(self_name: str) -> Path:
    # NOT renamed to .../monitor when `swarph monitor` shipped (card #122).
    # `swarph init` pins this exact path as the cell's cursor_path and the
    # watchdog reads it (see commands/init.py); renaming it would have silently
    # split every existing cell's cursor from its reader.
    return Path.home() / "swarph_state" / self_name / "mesh-sidecar"


def _read_cursor(path: Path) -> dict:
    if not path.exists():
        return {"last_msg_id": 0, "last_wake_at": 0.0, "channel_cursors": {}, "pending_channel_posts": []}
    try:
        cursor = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(
            f"[monitor] ignoring unreadable cursor {path}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return {"last_msg_id": 0, "last_wake_at": 0.0, "channel_cursors": {}, "pending_channel_posts": []}
    if not isinstance(cursor, dict):
        return {"last_msg_id": 0, "last_wake_at": 0.0, "channel_cursors": {}, "pending_channel_posts": []}
    cursor.setdefault("last_msg_id", 0)
    cursor.setdefault("last_wake_at", 0.0)
    cursor.setdefault("channel_cursors", {})
    cursor.setdefault("pending_channel_posts", [])
    return cursor


def _write_cursor_atomic(path: Path, cursor: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(cursor, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _persist_wake_stamp(state: "MonitorState") -> None:
    """Rewrite cursor.json once a wake stamp exists.

    The observation save runs before any sink, so it records last_wake_at
    while the name is still unknown. Without this second write the file
    keeps 0.0 after a keystroke (#405).
    """
    stamps: list[float] = []
    for led in state.ledgers.values():
        raw = led.get("last_wake_at")
        if raw is None:
            continue
        try:
            stamp = float(raw)
        except (TypeError, ValueError):
            continue
        if stamp > 0:
            stamps.append(stamp)
    if not stamps:
        return
    newest = max(stamps)
    previous = state.observed.get("last_wake_at")
    try:
        previous_f = float(previous) if previous is not None else 0.0
    except (TypeError, ValueError):
        previous_f = 0.0
    if previous_f == newest:
        return
    state.observed["last_wake_at"] = newest
    _write_cursor_atomic(state.cursor_path, dict(state.cursor))


# ─────────────────────────────────────────────────────────────────────────────
# card #122 — pluggable delivery
#
# TWO PIECES OF STATE. They answer different questions and must never share a
# variable:
#
#   OBSERVATION CURSOR (cursor.json, `last_msg_id`)
#       what this monitor has READ from the gateway. One per monitor. Advances
#       on observation, ALWAYS, gated on nothing downstream.
#
#   DELIVERY LEDGER (ledgers.json, `last_delivered_id`)
#       what has been DELIVERED to a GIVEN sink. One per sink. Advances only
#       when that sink is satisfied. May lag arbitrarily far.
#
# `pending_wake` (PR #138) was the degenerate one-sink form of the ledger; this
# is that generalized, not a special case bolted beside it. The bug class being
# retired is "one variable, two questions": `last_msg_id` was named a cursor and
# was ALSO a wake receipt, so a dead tmux pane froze it forever and every poll
# re-selected the same DMs with no backoff and no alarm (droplet, 2026-07-26).
#
# Consequence worth stating plainly: NOVELTY IS A PROPERTY OF A SINK'S LEDGER,
# not of the cursor. Attach a sink tomorrow and it replays from inbox.log — the
# data was never consumed, only that sink's pointer is new.
# ─────────────────────────────────────────────────────────────────────────────

_MONITOR_REPLAY_LIMIT = 50   # matches the gateway's 50-message window
_MONITOR_PIDFILE = "monitor.pid"
# Card #1617: proxy-mode inbox poll shrink. Only the proxy transport marks a
# refusal with proxy_cap_exceeded; direct mode never sees it.
_INBOX_BLOCKED_FILE = "inbox_blocked.json"
_INBOX_BLOCKED_STATE = "inbox_blocked_oversized_newest"


class MonitorSinkError(RuntimeError):
    """A --deliver spec that must fail LOUDLY (unknown sink, or a held gate)."""


class Sink:
    """A named delivery target with its own independent ledger.

    Subclasses override `deliver` (push) or `observe` (pull). Nothing in the
    engine branches on sink type: a sink that behaves differently says so
    through these flags, so adding one never means special-casing a leg.
    """

    keeps_ledger = True   # False => no ledger, and therefore no unread tracking
    is_push = False       # True => the engine calls deliver() when the ledger lags

    def __init__(self, name: str):
        self.name = name
        # Card #1452 rework 1 (item 6): True when the send a deliver() call
        # just made was a standing-wake expiry REFRESH, not a first delivery
        # of newly owed DMs. The engine reads it after a True outcome: a
        # refresh must not reset the deferred-tick stall count or clear a
        # stall alert — no send may hide a cell that never drains.
        self.refresh_send = False
        # Card #2060 (validate #9466 V1): True when a None outcome was an
        # UNCERTAIN send (a prompt may have landed), not a deferral. The
        # engine counts it toward the caught-up refresh bound like a send.
        self.uncertain_send = False

    def deliver(self, state: "MonitorState", dms: list, up_to_id: int) -> Optional[bool]:
        """Push `dms` (may be a bounded/empty replay). Three outcomes:
        True == delivered (cursor advances); False == FAILED (loud, counted —
        the sink is probably gone); None == DEFERRED (still owed, but neither
        delivered nor failed — e.g. TmuxSink's politeness gate finding a
        human mid-write. A deferral never increments consecutive_failures:
        a busy composer is not a dead sink)."""
        raise NotImplementedError

    def observe(self, state: "MonitorState", ledger: dict, window: list) -> bool:
        """Called with every poll's raw window. True == this ledger changed."""
        return False

    def pending_label(self, count: int) -> str:
        plural = "s" if count != 1 else ""
        return f"{count} DM{plural} pending for {self.name}"


class PullSink(Sink):
    """The DEFAULT. Consumer-pulled: the monitor pushes nothing at all.

    Its ledger advances on ACK — a message being marked read by the gateway when
    the agent runs `swarph mesh inbox` — and NEVER on observation. That is what
    lets `status` answer "you have DMs" as cursor-minus-ledger without inventing
    any new state.

    Why this is the floor and not a nicety: every PUSH sink's liveness is a
    precondition for hearing anything, and the mesh has gone silently deaf twice
    that way (tmux crash kills the wake Monitor, SessionStart drains but does not
    re-arm, and "no wake" is indistinguishable from "no mail"). A pull check run
    BY the cell lives one layer above tmux and cannot die with it.
    """

    is_push = False

    def __init__(self):
        super().__init__("pull")

    def observe(self, state: "MonitorState", ledger: dict, window: list) -> bool:
        observed = int(state.observed.get("last_msg_id", 0))
        mine = sorted(
            (int(m.get("id", 0)), bool(m.get("read_at")))
            for m in window
            if m.get("from_node") != state.self_name
        )
        new = int(ledger["last_delivered_id"])
        for msg_id, is_read in mine:
            # Stop at the OLDEST unread: an ACK on id 62 says nothing about 61.
            if not is_read:
                break
            new = max(new, msg_id)
        else:
            # Nothing unread anywhere in the window -> the consumer is caught up
            # to the cursor, including DMs the window no longer carries.
            new = max(new, observed)
        if new == int(ledger["last_delivered_id"]):
            return False
        ledger["last_delivered_id"] = new
        ledger["last_delivery_at"] = time.time()
        return True

    def pending_label(self, count: int) -> str:
        # #126: this is NOT gateway-unread. It is inbox.log entries newer than
        # last_delivered_id — on a frozen ledger it grows at the cell's DM rate
        # forever. Naming it "unread" taught cells to distrust status.
        plural = "s" if count != 1 else ""
        return (
            f"{count} DM{plural} newer than last delivery "
            f"(inbox.log after ledger — not gateway unread)"
        )


class NoneSink(Sink):
    """Genuinely nothing: observe, append inbox.log, no ledger, no unread track.

    `none` MEANS none. An earlier draft had it keeping a ledger so `status` could
    still report unread; droplet rejected the NAME rather than the mechanism
    (DM #8532), because a flag whose name and behaviour diverge is the bug class
    we spent two days digging out — `count` that was a decaying weight, `MID` that
    straddled a mode boundary, `last_msg_id` that was also a wake receipt. The
    mechanism became `pull`; the word `none` stayed true.
    """

    keeps_ledger = False
    is_push = False

    def __init__(self):
        super().__init__("none")


def _stamp_wake(led: dict) -> None:
    """The keystroke, not the delivery report.

    `last_delivery_at` also moves when a standing wake returns True with no
    keystroke. `last_wake_at` moves only here, beside `last_wake_injected_at`.
    The name is absent until this runs; 0.0 is not a time.
    """
    now = time.time()
    led["last_wake_at"] = now
    led["last_wake_injected_at"] = now


# Card #1452: standing-wake expiry — ONE implementation shared by every sink
# that holds a standing wake (TmuxSink, MuseSink, CodexSink). A standing
# wake is trusted for at most STANDING_WAKE_EXPIRY_S without DRAIN PROGRESS
# (unread decreasing); past that it is expired and the sink owes one fresh
# wake. A poll that sends nothing reports the DM owed (None), never
# delivered. The clock restarts only on a real send or on observed drain
# progress — never on a bare poll, so a stuck cell still expires.
STANDING_WAKE_EXPIRY_S = 600.0
# Card #1452 rework 1 (note 89766 item 4): the trust limit BACKS OFF per
# consecutive expiry refresh — STANDING_WAKE_EXPIRY_S x 2^k, capped at
# STANDING_WAKE_EXPIRY_CAP_S. k (`wake_backoff_k` in the ledger) resets on
# drain progress or on a drain to 0, so a cell that is actually reading
# never pays the backed-off limit.
STANDING_WAKE_EXPIRY_CAP_S = 3600.0
# Card #1452 rework 1 (note 89766 item 3): with NOTHING newly owed (the
# delivery ledger already covers the observed cursor — the lost-wake case),
# a standing wake earns at most this many refreshes for the same delivered
# id; then refreshes stop and the stall alert is raised once. A new DM
# resets the count.
STANDING_WAKE_MAX_CAUGHTUP_REFRESHES = 3


def _standing_wake_limit(led: dict) -> float:
    """Current trust limit for a standing wake: 600s x 2^k, cap 3600s."""
    k = int(led.get("wake_backoff_k", 0) or 0)
    if k < 0:
        k = 0
    return min(STANDING_WAKE_EXPIRY_S * float(2 ** min(k, 16)),
               STANDING_WAKE_EXPIRY_CAP_S)


def _standing_wake_verdict(led: dict, unread, *, now=None) -> str:
    """Classify a standing wake: drained/unreadable/progress/hold/expired.

    Mutates only the progress bookkeeping (`wake_last_unread`,
    `wake_progress_at`, `wake_backoff_k`). `hold` mutates neither clock
    field. The expiry anchor is the LATER of `wake_progress_at` and
    `last_wake_injected_at` (rework 1 item 1: preferring an old progress
    stamp over a newer injection read a fresh wake as instantly expired).
    """
    if unread is None:
        return "unreadable"
    if unread == 0:
        led["wake_backoff_k"] = 0  # a drain to 0 resets the backoff
        return "drained"
    if now is None:
        now = time.time()
    prev = led.get("wake_last_unread")
    led["wake_last_unread"] = int(unread)
    if prev is not None and int(unread) < int(prev):
        led["wake_progress_at"] = now
        led["wake_backoff_k"] = 0  # drain progress resets the backoff
        return "progress"
    anchor = max(float(led.get("wake_progress_at") or 0.0),
                 float(led.get("last_wake_injected_at") or 0.0))
    if anchor <= 0 or now - anchor >= _standing_wake_limit(led):
        return "expired"
    return "hold"


def _note_fresh_wake(led: dict, unread=None, *, expired=False) -> None:
    """Restart the standing-wake clock after a real send.

    An expiry refresh (`expired=True`) raises the backoff step k for the
    NEXT interval; a first/fresh send leaves k where the last progress or
    drain reset put it. A failed caught-up refresh counts like a sent one
    (rework 2, note 89818 item 3): the engine calls this with
    `expired=True` because the sink only reaches it on success.
    """
    if expired:
        led["wake_backoff_k"] = int(led.get("wake_backoff_k", 0) or 0) + 1
    led["wake_progress_at"] = time.time()
    if unread is None:
        led.pop("wake_last_unread", None)
    else:
        led["wake_last_unread"] = int(unread)


def _standing_refresh_prompt(unread, up_to_id: int) -> str:
    """Wake text for a caught-up standing-wake refresh (item 5).

    The original DM body is no longer owed (the ledger already covers it),
    so the text names what is unread instead of replaying a body.
    """
    return (
        f"You have {unread} unread mesh DM(s). "
        f"(Standing-wake refresh: the last delivered DM id is {up_to_id}, "
        "and the inbox still shows unread mail.) "
        "Read each and act per your standing instructions."
    )


class TmuxSink(Sink):
    """Poke a tmux pane — the behaviour `mesh sidecar` has always had.

    WAKE IS EDGE-TRIGGERED ON THE DRAIN, NOT PER DM BATCH (commander,
    2026-08-24): a wake stands until the inbox is observed DRAINED (gateway
    unread == 0). While one stands, further DM batches do NOT re-inject —
    the old level-trigger stacked one wake per batch into the composer
    ('check meshcheck mesh…' ×7 observed live on cursor-lin). If the pane
    observably still HOLDS an unsubmitted wake, the gate sends a single
    verified Enter nudge instead of new text — the anti-stack retry.

    POLITENESS GATE (commander, 2026-08-24, same day): even a verified wake
    INJECTS BLIND — '-l' appends to whatever sits in the composer, so a wake
    landing mid-keystroke merges into the human's half-typed line. The gate:
    no inject and no nudge unless the composer is OBSERVED in a compatible
    state ("clear" to inject, "wake"-only to nudge). A BUSY composer DEFERS
    (deliver returns None): the wake stays owed, the cursor does not advance,
    and no failure is counted — a human typing is not a dead sink. An
    UNREADABLE composer FAILS without a keystroke: never type blind, and a
    dead pane must keep the failure loud.
    """

    is_push = True

    def __init__(self, target: str):
        super().__init__(f"tmux:{target}")
        self.target = target

    def deliver(self, state: "MonitorState", dms: list, up_to_id: int) -> Optional[bool]:
        led = state.ledger(self.name)
        self.failure_reason = None
        self.refresh_send = False
        # #1010: the deferral cause, named for the monitor's DEFERRED log —
        # a hardcoded cause is a lie on every path that defers for another
        # reason (the standing-wake hold defers with a CLEAR composer).
        self.deferred_reason = None
        # #723: a rate-limit or usage-limit screen is not deliverable. An
        # empty composer beside "Retry failed: rate limit" used to inject
        # again, and the 1.0.44 upgrade modal (no Grok footer) used to
        # return False and log DELIVERY FAILED. Defer with a named reason
        # and send nothing.
        pane = _capture_pane_lines(self.target)
        if pane:
            reason = _grok_block_reason(pane)
            if reason:
                print(f"[monitor] {self.name}: {reason} — deferring, zero keys",
                      flush=True)
                return None
        # #1034: a pane in copy-mode (or view-mode) swallows the wake keys --
        # tmux runs them as copy-mode commands, the TUI never sees them, and the
        # capture still reads idle. Ask tmux, not the screen; if in a mode, send
        # nothing and keep the DM owed (the same owed-state #1010/#1126 use).
        if _pane_in_mode(self.target):
            self.deferred_reason = "pane in copy-mode"
            print(f"[monitor] {self.name}: pane in copy-mode — deferring, zero keys",
                  flush=True)
            return None
        # #620: a wake's job is done the moment a TURN is observed running —
        # the cell is awake, whoever woke it (our injected wake fired, or
        # the human typed). Both older clearing paths miss the zombie
        # window: re-arm needs deliver() entered with unread == 0 (deliver()
        # is only entered when a NEW DM exists), and the #616 stale bound
        # waits ten minutes. Measured live 2026-08-26 10:18-10:26Z: the
        # 10:18 wake fired, the flag stood, and the 10:22 DM read
        # anchor-fresh + composer-clear -> 'standing wake' -> marked
        # delivered with ZERO keystrokes while the cell slept; three DMs
        # piled up before the commander nudged. Clear on the running
        # observation and let the fresh path take over — it defers while
        # running (#619) and injects at the first idle poll.
        agent_state = (_agent_running(self.target)
                       if led.get("wake_outstanding") else None)
        if agent_state:
            # Opencode keeps the finished ▣ header on screen, so a deferral
            # during the turn must not clear the flag: the next idle poll
            # still owes a wake. Cursor's #620 clear stays.
            verdict = _opencode_in_progress(self.target, led)
            if verdict:
                # Card #1052: name the real deferral cause — without this
                # the log says "composer holds human text" on a CLEAR
                # composer while a finished header misreads as live.
                self.deferred_reason = (
                    "opencode turn in progress" if verdict == "running"
                    else "opencode maybe starting")
                return None
            if _grok_in_progress(self.target):
                self.deferred_reason = "grok turn in progress"
                return None
            led["wake_outstanding"] = False
        elif agent_state is False:
            # Card #989 rework: the stateless guard reads a booting
            # turn's first frame (bare header, footer not yet rendered)
            # as idle. The ledger-backed verdict defers that frame;
            # anything else falls through to the inject path below
            # with the flag intact (no clear here — the pane is idle
            # and the wake is still owed).
            verdict = _opencode_in_progress(self.target, led)
            if verdict:
                self.deferred_reason = (
                    "opencode turn in progress" if verdict == "running"
                    else "opencode maybe starting")
                return None
        if led.get("wake_outstanding"):
            # Lazy: watchdog imports mesh module-level, so the reverse must
            # not. None (gateway error) reads as NOT-drained — re-arming on an
            # unreadable drain signal would re-open the stack.
            from swarph_cli.commands.watchdog import _gateway_unread_count
            unread = _gateway_unread_count(state.gateway, state.self_name,
                                           state.token)
            # Card #1452: shared standing-wake verdict (see
            # _standing_wake_verdict). Unreadable and drain-progress polls
            # send nothing and hold the DM owed; expiry is honoured by the
            # stale bound in the clear-composer arm below.
            swake = _standing_wake_verdict(led, unread)
            if swake == "unreadable":
                print(f"[monitor] {self.name}: standing wake, unread "
                      f"unreadable (None) — DM held owed, no send this poll",
                      flush=True)
                self.deferred_reason = (
                    "standing wake, unread unreadable — DM held owed, "
                    "no send")
                return None
            if swake == "progress":
                print(f"[monitor] {self.name}: standing wake, drain "
                      f"progress (unread now {unread}) — DM held owed, "
                      f"no send this poll", flush=True)
                self.deferred_reason = (
                    "standing wake, drain progress — DM held owed, no send")
                return None
            if swake == "drained":
                led["wake_outstanding"] = False  # drained since — re-arm
            else:
                composer = _composer_state(self.target)
                if composer == "wake":
                    # #619: an Enter into a RUNNING TUI queues the text
                    # instead of submitting it, and the queue is input-gated
                    # — the nudge would convert a submittable draft into a
                    # wake that never fires. Defer to the first idle poll.
                    if _agent_running(self.target):
                        return None
                    _tmux_enter(self.target)  # one verified nudge, no new text
                    _note_fresh_wake(led, unread, expired=(swake == "expired"))
                    self.refresh_send = (swake == "expired")
                    return True
                if composer == "clear":
                    # A finished opencode turn leaves a ▣ header with a
                    # trailing duration and a clear box. The standing-wake
                    # claim would swallow every later DM. Inject again.
                    if (_opencode_turn_finished_target(self.target)
                            or _grok_turn_finished_target(self.target)):
                        ok = _tmux_wake(self.target)
                        if ok:
                            _stamp_wake(led)
                            _note_fresh_wake(led, unread, expired=(swake == "expired"))
                            self.refresh_send = (swake == "expired")
                            return True
                        if ok is None:
                            return None
                        return False
                    # #611: a clear composer proves the wake SUBMITTED only if
                    # the pane it was injected into is still the pane we are
                    # reading. The ledger flag survives a respawn; the wake
                    # text does not. Compare the session's birth against the
                    # last ACTUAL INJECTION (last_wake_injected_at — NOT
                    # last_delivery_at, which the silent-True path re-anchors
                    # every poll and which would mask the respawn on the very
                    # next iteration). A session newer than the last injection
                    # means the standing wake is unverifiable: re-inject once,
                    # still politeness-gated, and re-anchor. Unknown session
                    # age keeps the old behaviour — no blind keystrokes.
                    created = _tmux_session_created(self.target)
                    injected_at = float(led.get("last_wake_injected_at", 0))
                    if created is not None and created > injected_at:
                        # #619: never re-inject mid-turn — the queue is
                        # input-gated; defer to the first idle poll.
                        if _agent_running(self.target):
                            return None
                        ok = _tmux_wake(self.target)
                        if ok:
                            _stamp_wake(led)
                            _note_fresh_wake(led, unread, expired=(swake == "expired"))
                            self.refresh_send = (swake == "expired")
                            return True
                        if ok is None:
                            return None  # human adopted mid-settle: defer
                        return False     # unreadable: loud failure
                    # #616: a wake that has not drained the inbox within
                    # _WAKE_STALE_S of injection is LOST, not pending — the
                    # follow-up it queued never fired (injected mid-turn and
                    # raced a human's own line, or the TUI dropped it), and
                    # the re-arm above (unread == 0) is unreachable for a
                    # sleeping cell: this deliver() is only entered when a NEW
                    # DM exists, which makes unread >= 1 by construction.
                    # Measured live 2026-08-26: one wake lost at 08:49Z to a
                    # mid-turn injection, every DM after it "delivered" in
                    # silence. Trust a wake for one bound, then verify by
                    # retry; re-anchoring on success rate-limits the retry to
                    # one per bound, and the politeness gate still applies.
                    # This check must precede the STANDING-wake log below
                    # (lab-ovh's rebase ruling): a line that says "no
                    # keystroke this poll" immediately followed by a keystroke
                    # is the lie both PRs exist to stop.
                    if swake == "expired":
                        # #619: a stale re-inject into a RUNNING TUI lands in
                        # the input-gated queue — lost again, just later.
                        # Defer; the first idle poll re-injects for real.
                        if _agent_running(self.target):
                            return None
                        ok = _tmux_wake(self.target)
                        if ok:
                            _stamp_wake(led)
                            _note_fresh_wake(led, unread, expired=True)
                            self.refresh_send = True
                            return True
                        if ok is None:
                            return None  # human adopted mid-settle: defer
                        return False     # unreadable: loud failure
                    # #1010 STRAND-ONLY (lab's ruling after the 5th FAIL,
                    # science-claude #1101): this return was the ONLY
                    # delivery report backed by no fresh keystroke, and it
                    # STRANDED the DM batch it reported. The ledger cursor
                    # advanced to the newest id, the monitor then owed
                    # nothing, and this poll was the last one that would
                    # ever look at the batch — measured by droplet on
                    # friendly-coder: its tail was down, typing was its only
                    # wake, and the standing-wake claim "delivered" every
                    # DM with ZERO keystrokes while the cell idled at an
                    # empty prompt, forever. Fix WITHOUT classification:
                    # report the hold, not a delivery. deliver returns None
                    # — the cursor does not advance, the batch stays OWED
                    # and is retried on every poll — and BASE'S OWN stale
                    # bound below (_WAKE_STALE_S, 600 s from the injection)
                    # re-injects and types at the first idle poll past it.
                    # Bounded, loud, never silently dropped; no pane
                    # classifier is consulted, so every pane keeps base's
                    # behaviour. The anti-stack property survives: zero
                    # keystrokes while the window stands.
                    print(f"[monitor] {self.name}: standing wake inside its "
                          f"{_WAKE_STALE_S:.0f}s trust window (injected "
                          f"{time.time() - injected_at:.0f}s ago) — DM held "
                          f"owed, zero keys this poll; the stale bound "
                          f"re-injects and types")
                    self.deferred_reason = (
                        f"standing wake inside the {_WAKE_STALE_S:.0f}s "
                        "trust window — DM held owed, the stale bound "
                        "re-injects and types")
                    return None
                if composer == "busy":
                    # Human text shares the composer (possibly merged into our
                    # wake) — an Enter here submits THEIR line (#403's shape).
                    return None
                self.failure_reason = _sink_failure_detail(self.target)
                return False  # pane unreadable: keep the failure loud
        # Fresh path, gated on the OBSERVED composer (gpt-ops REVISE, #312):
        # "wake" — wake text already sits ALONE in the composer (a monitor
        # restart loses wake_outstanding; the ledger flag is gone but the
        # keystrokes landed). Nudge it with one Enter — injecting here would
        # stack a second copy, the exact defect the gate exists to prevent.
        # "busy" DEFERS (None — a human mid-write is not a dead sink).
        # Unreadable FAILS (False) without a single keystroke: we never type
        # blind into a pane, and a dead pane must stay loud — deferring it
        # would silently freeze the dead-sink alarm the ledger exists to ring.
        composer = _composer_state(self.target)
        if composer == "wake":
            # #619: nudging while the agent runs queues the text instead of
            # submitting it — and the queue is input-gated. Defer to idle.
            if _agent_running(self.target):
                return None
            if _tmux_enter(self.target):
                led["wake_outstanding"] = True
                # The wake text was OBSERVED already sitting in this pane, so
                # the injection anchor stays valid for this session — nudging
                # it does not re-anchor (the text predates us).
                if "last_wake_injected_at" not in led:
                    _stamp_wake(led)
                return True
            return False
        if composer == "busy":
            return None
        if composer != "clear":
            self.failure_reason = _sink_failure_detail(self.target)
            return False
        # #619: never inject mid-turn. A wake into a RUNNING TUI lands in
        # cursor's follow-up queue, which is input-gated (measured live
        # 2026-08-26, twice: queued wakes fired only when the human next
        # typed). On an unattended cell a queued wake never fires. Defer —
        # the wake stays owed, no failure is counted, and the first poll
        # after the turn ends injects into an IDLE composer, where Enter
        # submits immediately. Cost: <= one poll interval of delay.
        if _agent_running(self.target):
            seen = _capture_pane_lines(self.target)
            if seen and _muse_running(seen):
                print(
                    f"[monitor] {self.name}: muse turn in progress — "
                    "deferring, zero keys",
                    flush=True,
                )
            return None
        # Module-global lookup on purpose: the sidecar regression suites patch
        # `mesh._tmux_wake`, and a `from`-import here would silently bypass them.
        ok = _tmux_wake(self.target)
        if ok is None:
            # The human ADOPTED the composer mid-settle (gpt-ops, #312 round
            # 5): the wake text never submitted as ours. DEFER — the cursor
            # must NOT advance, or the wake is silently lost when the human
            # never sends their line.
            return None
        if ok:
            led["wake_outstanding"] = True
            _stamp_wake(led)
            # Card #1452 rework 1 (item 1): a fresh Tmux wake resets the
            # progress clock, as Codex and Muse already do — otherwise a
            # progress stamp from a drained episode hours ago reads the
            # fresh wake as instantly expired and a DM a minute later
            # double-wakes inside the trust limit.
            _note_fresh_wake(led)
            return True
        # False splits by what the pane actually holds: text observably STUCK
        # in the composer -> mark outstanding so the next poll nudges instead
        # of stacking; nothing there / unreadable -> leave the flag clear so
        # the next poll retries the inject (and the failure stays loud).
        if _wake_still_pending(self.target) is True:
            led["wake_outstanding"] = True
        return False

    def pending_label(self, count: int) -> str:
        plural = "s" if count != 1 else ""
        return f"{count} DM{plural} not yet delivered to {self.name}"


class TmuxNotifySink(Sink):
    """Show a tmux status-line notice without modifying the pane input buffer."""

    is_push = True

    def __init__(self, target: str):
        super().__init__(f"tmux-notify:{target}")
        self.target = target

    def deliver(self, state: "MonitorState", dms: list, up_to_id: int) -> bool:
        # A notification is deliberately content-free: it must not leak DM text
        # into a shared status line, and unlike TmuxSink it never submits input.
        return _tmux_notify(self.target, max(1, len(dms)))

    def pending_label(self, count: int) -> str:
        plural = "s" if count != 1 else ""
        return f"{count} DM{plural} not yet notified to {self.name}"


class StdoutSink(Sink):
    """Write the DM to stdout. Delivery always succeeds."""

    is_push = True

    def __init__(self):
        super().__init__("stdout")

    def _emit(self, line: str) -> None:
        print(line, flush=True)

    def deliver(self, state: "MonitorState", dms: list, up_to_id: int) -> bool:
        if not dms:
            # The ledger says something is owed but inbox.log cannot produce it
            # (log rotated, or `_log_dm` was bypassed). Say so rather than
            # marking the gap delivered in silence.
            self._emit(
                f"[monitor] stdout: {up_to_id} observed but no body recoverable "
                "from inbox.log for the owed range"
            )
            return True
        for dm in dms:
            self._emit(_format_inbox_line(dm))
        return True


class CursorPrintSink(Sink):
    """Deliver DM CONTENT to a cursor cell via ``cursor-agent --print`` (#454).

    The Windows keystroke surface (psmux send-keys, ``-l`` literal bugs,
    capture→send races, pane-id ambiguity) is bypassed entirely: the DMs
    become the prompt of a headless invocation, with session continuity from
    cursor's own ``--continue``. Delivery blocks for the agent turn and
    returns True only on a CONFIRMED result envelope — launching is not
    success, and measured 2026-08-23 neither is exit 0 (#184's class).
    """

    is_push = True

    #: A real DM turn is minutes, not seconds. Sized generously; a timeout is
    #: a FAILED delivery (ledger stays, next iteration retries), never a
    #: silent drop.
    DEFAULT_TIMEOUT_S = 900.0

    def __init__(self, cell_name: str, *, timeout_s: float = DEFAULT_TIMEOUT_S):
        super().__init__(f"cursor-print:{cell_name}")
        self.cell_name = cell_name
        self.timeout_s = timeout_s

    def _prompt(self, dms: list) -> str:
        # NOT _format_inbox_line: that truncates content at 160 chars for
        # terminal display. This prompt IS the delivery — the full body must
        # cross, or the cell answers a message it never received.
        lines = [
            f"You have {len(dms)} new mesh DM(s). "
            "Read each and act per your standing instructions.",
            "",
        ]
        for dm in dms:
            lines.append(
                f"--- id={dm.get('id')} from={dm.get('from_node')} "
                f"kind={dm.get('kind')} ---"
            )
            lines.append(dm.get("content") or "")
            lines.append("")
        return "\n".join(lines)

    def deliver(self, state: "MonitorState", dms: list, up_to_id: int) -> bool:
        if not dms:
            # Nothing recoverable to hand over (log rotated) — do NOT claim a
            # delivery; the ledger stays and the gap stays visible.
            return False
        # Lazy: mesh.py must not pay spawn.py's import cost at module load,
        # and the sink only exists on boxes that run a cursor cell anyway.
        from swarph_cli.cell import load_cell, resolve_cell_path
        from swarph_cli.commands.spawn import run_cursor_print

        try:
            cell = load_cell(resolve_cell_path(self.cell_name))
        except Exception as exc:
            print(f"[monitor] cursor-print: cannot load cell "
                  f"'{self.cell_name}': {exc}", file=sys.stderr, flush=True)
            return False
        rc = run_cursor_print(cell, self._prompt(dms), timeout=self.timeout_s)
        return rc == 0

    def pending_label(self, count: int) -> str:
        plural = "s" if count != 1 else ""
        return f"{count} DM{plural} not yet delivered to {self.name}"


_MUSE_SEND_TIMEOUT_S = 120.0


def _muse_send(session: str, text: str, *,
               _run=subprocess.run,
               _which=shutil.which,
               _timeout: float = _MUSE_SEND_TIMEOUT_S,
               ) -> tuple:
    """One `muse session-message send --target <session>` with `text` on stdin.

    Returns (True, "") on a verified send, else (False, NAMED reason).
    Every refusal is named — ingress unavailable, unverified receipt,
    non-zero exit, missing binary, launch/timeout failure — so a dead wake
    path reads as a reason, never as silence. `_run`/`_which` are injectable
    so the result mapping is testable without a muse binary on PATH.
    """
    prog = _which("muse")
    if not prog:
        return (False, "muse binary not found on PATH")
    argv = [prog, "session-message", "send", "--target", session]
    try:
        proc = _run(argv, input=text, capture_output=True, text=True,
                    timeout=_timeout)
    except FileNotFoundError:
        return (False, "muse binary not found on PATH")
    except subprocess.TimeoutExpired:
        return (False,
                f"muse session-message send timed out after {_timeout:.0f}s")
    except OSError as exc:
        return (False, f"muse session-message send failed to launch: {exc}")
    out = ((getattr(proc, "stdout", None) or "")
           + "\n" + (getattr(proc, "stderr", None) or ""))
    if "external agent ingress is unavailable" in out:
        # Fires when the SENDING process lacks the gate (measured: sender
        # gate off, any target) — never the target. Say so, or the operator
        # debugs the wrong session (#844 review).
        return (False, "sender ingress unavailable: sending process lacks "
                       "MUSE_EXPERIMENTAL_EXTERNAL_AGENT_INGRESS=on "
                       "(external agent ingress is unavailable)")
    if "external_agent_ingress_closed" in out:
        # The target session runs without the ingress gate (observed by
        # drop-on-meta-edge on throwaway sessions, #844; this shell path
        # surfaces unverified_target_receipt first, so this branch is pinned
        # by unit mapping until a sender path emits it end to end).
        return (False, "target ingress closed: target session runs without "
                       "MUSE_EXPERIMENTAL_EXTERNAL_AGENT_INGRESS=on "
                       "(external_agent_ingress_closed)")
    if "unverified_target_receipt" in out:
        return (False, "send refused (unverified_target_receipt): "
                       "the runtime admits session messages only from the "
                       "sending session's own model tool, not a shell CLI")
    if getattr(proc, "returncode", 1) != 0:
        snippet = out.strip().splitlines()
        detail = snippet[-1][:200] if snippet else "no output"
        return (False,
                f"muse session-message send exited "
                f"{getattr(proc, 'returncode', '?')}: {detail}")
    return (True, "")


class MuseSink(Sink):
    """Wake a live muse session with `session-message send` instead of typing.

    Edge-triggered on the drain like TmuxSink, with the card #1452 expiry:
    while `wake_outstanding` stands and drain progress continues, further
    deliveries hold the DM owed (None) with NO new send; after
    STANDING_WAKE_EXPIRY_S without progress exactly one fresh wake is sent;
    the next delivery after the drain sends again. There is no
    composer to read — a muse session has no TUI pane — so there is no
    politeness gate, only the outstanding flag plus the gateway drain check.
    A refused or failed send returns False with a NAMED reason printed loud;
    it never advances the cursor in silence.
    """

    is_push = True
    send_label = "muse send"

    def __init__(self, session: str):
        super().__init__(f"muse:{session}")
        self.session = session

    def _send(self, text: str) -> tuple:
        # Module-global lookup on purpose: the sidecar regression suites patch
        # `mesh._muse_send`, and a bound reference would silently bypass them.
        return _muse_send(self.session, text)

    def _prompt(self, dms: list) -> str:
        # Full bodies cross: this prompt IS the delivery, and the cell must
        # answer the message it actually received, not a 160-char preview.
        lines = [
            f"You have {len(dms)} new mesh DM(s). "
            "Read each and act per your standing instructions.",
            "",
        ]
        for dm in dms:
            lines.append(
                f"--- id={dm.get('id')} from={dm.get('from_node')} "
                f"kind={dm.get('kind')} ---"
            )
            lines.append(dm.get("content") or "")
            lines.append("")
        return "\n".join(lines)

    def deliver(self, state: "MonitorState", dms: list, up_to_id: int) -> Optional[bool]:
        led = state.ledger(self.name)
        self.deferred_reason = None
        self.refresh_send = False
        self.uncertain_send = False
        unread = None
        if led.get("wake_outstanding"):
            # Lazy: watchdog imports mesh module-level, so the reverse must
            # not. Card #1452: shared standing-wake verdict — a poll that
            # sends nothing holds the DM owed (None), never delivered.
            from swarph_cli.commands.watchdog import _gateway_unread_count
            unread = _gateway_unread_count(state.gateway, state.self_name,
                                           state.token)
            swake = _standing_wake_verdict(led, unread)
            if swake == "drained":
                led["wake_outstanding"] = False  # drained since — re-arm
                led["uncertain_count"] = 0
                if not dms and up_to_id <= int(led.get("last_delivered_id", 0)):
                    # Caught-up evaluation (item 2): the engine has already
                    # advanced the ledger on this drain (item 5) — no send.
                    return None
            elif swake == "expired":
                if not dms and up_to_id > int(led.get("last_delivered_id", 0)):
                    print(f"[monitor] {self.name}: {up_to_id} observed but no body "
                          f"recoverable from inbox.log for the owed range", flush=True)
                    return False
                n_unc = (int(led.get("uncertain_count", 0) or 0)
                         if led.get("uncertain_for_id") == up_to_id else 0)
                if dms and n_unc >= STANDING_WAKE_MAX_CAUGHTUP_REFRESHES:
                    # Card #2060 (validate #9466 V1, owed path): the same owed
                    # body went out this many times with no proof and no drain.
                    # Each resend may queue one more copy in the TUI, so stop;
                    # the deferred-tick stall alert carries the stall. A drain
                    # or a new DM ends this hold.
                    print(f"[monitor] {self.name}: {self.send_label} uncertain "
                          f"{n_unc} times for id {up_to_id} — no further resend; "
                          f"DM held owed", flush=True)
                    self.deferred_reason = (f"{self.send_label} uncertain {n_unc} "
                                            f"times for id {up_to_id}: no further resend")
                    return None
                # Item 5: with nothing newly owed the original body is gone
                # from the owed range; the refresh names what is unread.
                text = (self._prompt(dms) if dms
                        else _standing_refresh_prompt(unread, up_to_id))
                ok, reason = self._send(text)
                if ok is None:
                    return self._hold_uncertain(led, reason, unread, expired=True,
                                                owed_id=up_to_id if dms else None)
                if ok:
                    limit = _standing_wake_limit(led)
                    led["wake_outstanding"] = True
                    led["last_wake_injected_at"] = time.time()
                    _note_fresh_wake(led, unread, expired=True)
                    self.refresh_send = True
                    print(f"[monitor] {self.name}: standing wake expired after "
                          f"{limit:.0f}s without drain progress "
                          f"— sent one fresh wake", flush=True)
                    return True
                print(f"[monitor] {self.name}: {self.send_label} FAILED: {reason}", flush=True)
                return False
            elif swake == "unreadable":
                print(f"[monitor] {self.name}: standing wake, unread unreadable "
                      f"(None) — DM held owed, no send this poll", flush=True)
                self.deferred_reason = (
                    "standing wake, unread unreadable — DM held owed, no send")
                return None
            else:
                print(f"[monitor] {self.name}: standing wake ({swake}) — DM held "
                      f"owed, no send this poll", flush=True)
                self.deferred_reason = (
                    f"standing wake ({swake}) — DM held owed, no send")
                return None
        if not dms:
            # Nothing recoverable to hand over (log rotated) — do NOT claim
            # a delivery; the ledger stays and the gap stays visible.
            print(f"[monitor] {self.name}: {up_to_id} observed but no body "
                  f"recoverable from inbox.log for the owed range", flush=True)
            return False
        # Module-global lookup on purpose: the sidecar regression suites patch
        # `mesh._muse_send`, and a `from`-import here would silently bypass them.
        ok, reason = self._send(self._prompt(dms))
        if ok is None:
            return self._hold_uncertain(led, reason, unread, owed_id=up_to_id)
        if ok:
            led["uncertain_count"] = 0
            led["wake_outstanding"] = True
            led["last_wake_injected_at"] = time.time()
            _note_fresh_wake(led, unread)
            return True
        print(f"[monitor] {self.name}: {self.send_label} FAILED: {reason}", flush=True)
        return False

    def _hold_uncertain(self, led: dict, reason: str, unread, *, expired=False,
                        owed_id=None):
        """A send that may have landed (card #2060, plan-review #9467 F1).

        Not delivered: the DM stays owed (None), so the cursor does not move.
        Not retried blindly: the standing wake is set as if sent, so the next
        polls hold until the cell drains (the gateway's unread count is the
        correlated proof) or the standing wake expires into ONE fresh wake.
        """
        led["wake_outstanding"] = True
        led["last_wake_injected_at"] = time.time()
        _note_fresh_wake(led, unread, expired=expired)
        self.uncertain_send = True  # a send attempt, not a deferral (V1)
        self.refresh_send = expired
        if owed_id is not None:  # count resends of the same owed body
            n = (int(led.get("uncertain_count", 0) or 0)
                 if led.get("uncertain_for_id") == owed_id else 0)
            led["uncertain_for_id"], led["uncertain_count"] = owed_id, n + 1
        print(f"[monitor] {self.name}: {self.send_label} UNCERTAIN: {reason} "
              f"— DM held owed, no resend until the cell drains or the "
              f"standing wake expires", flush=True)
        self.deferred_reason = f"{self.send_label} uncertain: {reason}"
        return None

    def pending_label(self, count: int) -> str:
        plural = "s" if count != 1 else ""
        return f"{count} DM{plural} not yet delivered to {self.name}"


_GROK_LEADER_SEND_TIMEOUT_S = 60.0
#: After writing session/prompt, wait up to this long for the leader to
#: ADMIT it: a same-session `_x.ai/queue/changed` frame listing the WHOLE
#: prompt text (which ends in an attempt-unique nonce), same-session
#: `user_message_chunk` echoes that together contain it, or a well-formed
#: result object for our own request id. The turn
#: itself survives the detach (card #2060, post 126197), so the sink never
#: waits for the turn. No admission in the window is UNCERTAIN, not success
#: (plan-review #9467 F1).
_GROK_LEADER_ADMIT_S = 15.0
#: The client can close its stdout a moment before its exit code is there. Wait
#: up to this long for the code, so that the reason names it (card #2221).
_GROK_LEADER_EXIT_WAIT_S = 2.0


def _proc_start_ticks(pid: int) -> "int | None":
    """Field 22 of /proc/<pid>/stat (start time in clock ticks), or None."""
    try:
        raw = Path(f"/proc/{int(pid)}/stat").read_bytes()
    except (OSError, ValueError):
        return None
    # comm (field 2) is raw bytes any process can set (spaces, parens, invalid
    # UTF-8); parse bytes, and fields resume after the last ')'.
    rest = raw.rsplit(b")", 1)[-1].split()
    try:
        return int(rest[19])  # rest[0] is field 3, so field 22 is rest[19]
    except (IndexError, ValueError):
        return None


def _proc_socket_inodes(pids) -> set:
    """The socket inodes held by `pids` (from /proc/<pid>/fd), as strings."""
    inodes = set()
    for pid in pids:
        try:
            fds = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                link = os.readlink(f"/proc/{pid}/fd/{fd}")
            except OSError:
                continue
            if link.startswith("socket:[") and link.endswith("]"):
                inodes.add(link[8:-1])
    return inodes


def _is_grok_leader(pid) -> bool:
    """True when /proc/<pid>/cmdline is exactly `<grok…> agent leader …`."""
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().rstrip(b"\0").split(b"\0")
    except OSError:
        return False
    return (len(argv) >= 3 and os.path.basename(argv[0]).startswith(b"grok")
            and argv[1:3] == [b"agent", b"leader"])


def _sock_servers(sock: str, inodes: set, *, _which=shutil.which, _run=subprocess.run):
    """(leader_pids, any_connection, why) for accepted connections on the
    unix path `sock` whose PEER is one of `inodes`.

    ss -xpn lists the server side of each accepted connection with the
    path, its local inode, the peer address, the PEER INODE and every
    process holding that socket. A child that inherited the descriptor is
    a second owner of the SAME socket (validate #9482 F2), so only owners
    that are `grok agent leader` count; a matched socket with no such owner
    is named. The path matches as given or fully resolved (F4: ss shows it
    as it was bound). An ss error is named (F3).
    """
    prog = _which("ss")
    if not prog:
        return (set(), False, "ss not found: cannot tell which leader a "
                              "connection reaches, so no send")
    try:
        res = _run([prog, "-xpn"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as exc:
        return (set(), False, f"ss failed: {exc}")
    if getattr(res, "returncode", 0) not in (0, None):
        return (set(), False, f"ss failed (rc={res.returncode}): "
                              f"{(getattr(res, 'stderr', '') or '').strip()[:120]}")
    paths = {sock, os.path.realpath(sock)}
    any_conn, leaders = False, set()
    for line in (res.stdout or "").splitlines():
        path = next((x for x in paths if f" {x} " in line), None)
        if path is None:
            continue
        any_conn = True
        rest = line.split(f" {path} ", 1)[1].split()
        if len(rest) >= 3 and rest[2] in inodes:
            owners = [int(m) for m in re.findall(r"pid=(\d+)", " ".join(rest[3:]))]
            mine = [o for o in owners if _is_grok_leader(o)]
            if not mine:
                return (set(), True, f"pid(s) {owners} serving {sock} are not "
                                     "`grok agent leader`")
            leaders.update(mine)
    return (leaders, any_conn, "")


def _grok_tui_leader(grok_home, tui_pid, *, _which=shutil.which,
                     _run=subprocess.run, _start_ticks=None) -> tuple:
    """((leader_pid, start_ticks), "") for the grok leader that serves the
    pinned TUI's own connection on ``<grok_home>/leader.sock``; else
    (None, reason).

    Live findings (card #2060, grok 1.0.112):
    - V4c: with no leader listening, ``grok agent --leader`` starts a NEW
      daemonized leader that runs the turn where the TUI never shows it.
    - V4d: a leader outlives its TUI, and a restarted TUI (quit or killed,
      then ``--continue``) JOINS that orphaned leader (parent 1). So the
      leader need not be the TUI's child: what counts is the connection.
    The server process must be ``<grok…> agent leader``. The returned
    identity lets the caller bind the client's own connection to this
    leader and prove the same leader served after the send (#9483, #9486).
    """
    _start_ticks = _start_ticks or _proc_start_ticks
    sock = str(Path(grok_home) / "leader.sock")
    if not os.path.isdir(f"/proc/{tui_pid}/fd"):
        return (None, f"cannot read the TUI's sockets (pid {tui_pid})")
    servers, any_conn, why = _sock_servers(sock, _proc_socket_inodes([tui_pid]),
                                           _which=_which, _run=_run)
    if why:
        return (None, why)
    if not any_conn:
        return (None, f"nothing is connected to {sock}: no leader serves it, or "
                      "the TUI is not in leader mode (a send could start a stray one)")
    if not servers:
        return (None, f"the TUI (pid {tui_pid}) is not connected to the leader "
                      f"on {sock}: a stray leader holds the socket")
    if len(servers) != 1:
        return (None, f"the TUI's connection on {sock} is served by {sorted(servers)}: "
                      "refusing to guess which is its leader")
    (pid,) = servers  # already checked to be `grok agent leader`
    ticks = _start_ticks(pid)
    if ticks is None:
        return (None, f"leader pid {pid} exited during the check")
    return ((pid, ticks), "")


def _grok_client_bound(grok_home, client_pid, leader, *, _which=shutil.which,
                       _run=subprocess.run, _start_ticks=None) -> tuple:
    """(True, "") when the ACP client's OWN connection on leader.sock is
    served by exactly `leader` (pid, start ticks); else (False, reason).

    Plan-review #9486: the TUI's link says which leader serves the TUI, not
    where a new client lands. If the path was rebound to another listener,
    the client reaches that one. So measure the client's own socket. The
    client leads its own process group (start_new_session), and every
    process in that group counts as the client.
    """
    _start_ticks = _start_ticks or _proc_start_ticks
    sock = str(Path(grok_home) / "leader.sock")
    group = [client_pid]
    try:
        for d in os.listdir("/proc"):
            if d.isdigit() and int(d) != client_pid:
                try:
                    # getpgid, not a /proc/<pid>/stat text parse: another
                    # user's process name can hold bytes that are not UTF-8.
                    if os.getpgid(int(d)) == client_pid:
                        group.append(int(d))
                except OSError:
                    continue
    except OSError:
        pass
    servers, _any, why = _sock_servers(sock, _proc_socket_inodes(group),
                                       _which=_which, _run=_run)
    if why:
        return (False, why)
    if not servers:
        return (False, f"the client (pid {client_pid}) holds no connection to a "
                       f"leader on {sock}")
    if servers != {leader[0]} or _start_ticks(leader[0]) != leader[1]:
        return (False, f"the client's connection on {sock} reaches {sorted(servers)}, "
                       f"not the TUI's leader {leader}")
    return (True, "")


def _grok_live_session(grok_home: Path, *, _start_ticks=_proc_start_ticks) -> tuple:
    e, why = _grok_live_entry(grok_home, _start_ticks=_start_ticks)
    if e is None:
        return (None, None, why)
    return (str(e["session_id"]), str(e.get("cwd") or ""), "")


def _grok_live_entry(grok_home: Path, *, _start_ticks=_proc_start_ticks) -> tuple:
    """(session_id, cwd, "") of the ONE live TUI session, else (None, None, reason).

    Pinned from grok's own ``<grok_home>/active_sessions.json``: an entry is live
    only when its pid runs AND that pid's start time equals the recorded
    ``pid_start`` (a recycled pid does not count). Never newest-by-cwd: one cwd
    held three sessions in the #2060 probe, one of them empty (#1956).
    """
    path = Path(grok_home) / "active_sessions.json"
    try:
        entries = json.loads(path.read_text())
    except FileNotFoundError:
        return (None, f"{path} missing: no grok TUI has run in this home")
    except (OSError, ValueError) as exc:
        return (None, f"{path} unreadable: {exc}")
    if not isinstance(entries, list):
        return (None, f"{path} is not a list")
    live = []
    for e in entries:
        if not isinstance(e, dict) or not e.get("session_id"):
            continue
        pid, start = e.get("pid"), e.get("pid_start")
        if isinstance(pid, int) and isinstance(start, int) and _start_ticks(pid) == start:
            live.append(e)
    if not live:
        return (None, f"no live session in {path} ({len(entries)} listed, "
                      "none with a running pid): the cell's grok TUI is down")
    if len(live) > 1:
        ids = ", ".join(str(e["session_id"]) for e in live)
        return (None, f"{len(live)} live sessions in {path} ({ids}): "
                      "refusing to guess which one is the cell")
    return (live[0], "")


def _grok_leader_send(grok_home: str, text: str, *,
                      _which=shutil.which,
                      _popen=subprocess.Popen,
                      _start_ticks=_proc_start_ticks,
                      _timeout: float = _GROK_LEADER_SEND_TIMEOUT_S,
                      _admit: float = _GROK_LEADER_ADMIT_S,
                      _check_leader=None,
                      _check_client=None,
                      ) -> tuple:
    """Inject `text` as a turn into the cell's live grok TUI, then detach.

    Speaks ACP to the TUI's shared leader (``grok agent --leader
    --leader-socket <grok_home>/leader.sock stdio``): ``initialize``, then
    ``session/load`` of the pinned live session, then ``session/prompt``,
    then waits up to `_admit` for the leader to admit the prompt (see
    `_GROK_LEADER_ADMIT_S`) and detaches; the turn runs on in the TUI and
    the cell answers through its own MCP tools. HOME is the cell's (the
    parent of `grok_home`), so the client uses the cell's grok home.

    Returns one of three outcomes, every one bounded by `_timeout` (reads
    AND writes, plan-review #9467 F2):
      (True, "")       admitted: delivery proven by a correlated frame
      (False, reason)  refused, or failed before the prompt was written:
                       nothing was injected, so a later retry is safe
      (None, reason)   UNCERTAIN: the prompt was (being) written but no
                       admission was seen. The caller must neither advance
                       the cursor nor resend blindly.
    """
    import queue as _queue
    import threading as _threading

    home = Path(grok_home)
    sock = home / "leader.sock"
    try:
        have_sock = sock.exists()
    except OSError as exc:  # validate #9466 V3: an unreadable grok home
        return (False, f"grok home {home} unreadable: {exc}")
    if not have_sock:
        return (False, f"leader socket {sock} missing: the cell's grok TUI is "
                       "not in leader mode (needs [cli] use_leader = true and "
                       "no --sandbox profile, which turns leader mode off)")
    entry, why = _grok_live_entry(home, _start_ticks=_start_ticks)
    if entry is None:
        return (False, why)
    sid, cwd, tui_pid = str(entry["session_id"]), str(entry.get("cwd") or ""), entry["pid"]
    # Module-global lookup at call time so a suite can patch the check.
    _check_leader = _check_leader or _grok_tui_leader
    leader, why = _check_leader(home, tui_pid)
    if leader is None:  # V4c/V4d: only the leader serving the TUI's own link
        return (False, why)
    prog = _which("grok")
    if not prog:
        return (False, "grok binary not found on PATH")
    if cwd and not os.path.isdir(cwd):  # validate #9466 V2: name it, not "binary"
        return (False, f"the live session's cwd {cwd} no longer exists")
    # An attempt-unique tail makes the whole prompt text a correlation key, so
    # neither another prompt nor an earlier attempt of this one can admit it.
    text = f"{text}\n\n[swarph delivery {os.urandom(8).hex()}]"
    argv = [prog, "agent", "--leader", "--leader-socket", str(sock), "stdio"]
    env = dict(os.environ, HOME=str(home.parent))
    try:
        # Own process group: cleanup reaches any helper the client starts,
        # which would otherwise hold stdout (and a pump thread) open.
        proc = _popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                      stderr=subprocess.DEVNULL, text=True, bufsize=1, env=env,
                      cwd=cwd or None, start_new_session=True)
    except OSError as exc:
        return (False, f"grok agent stdio failed to launch: {exc}")

    lines: "_queue.Queue" = _queue.Queue()

    def _pump():
        try:
            for line in proc.stdout:
                lines.put(line)
        except (OSError, ValueError):
            pass
        lines.put(None)

    _threading.Thread(target=_pump, daemon=True).start()
    deadline = time.monotonic() + _timeout
    stuck = []  # writer threads still blocked in a full pipe

    def _write(obj) -> str:
        """Write one frame within the deadline: "" or a NAMED reason."""
        data = json.dumps(obj) + "\n"
        res = []

        def _w():
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
                res.append("")
            except (OSError, ValueError):
                res.append("leader client closed its stdin")

        t = _threading.Thread(target=_w, daemon=True)
        t.start()
        t.join(max(0.0, deadline - time.monotonic()))
        if t.is_alive():
            stuck.append(t)
            return f"write timed out after {_timeout:.0f}s (leader client not reading)"
        return res[0] if res else "leader client closed its stdin"

    def _await(req_id, until, admitted=None):
        """The response to req_id, None on timeout, "eof", "admitted" when
        `admitted(frame)` matches a notification, or ("bad", why) for a
        frame that is valid JSON but not an object."""
        while True:
            left = min(until, deadline) - time.monotonic()
            if left <= 0:
                return None
            try:
                line = lines.get(timeout=left)
            except _queue.Empty:
                return None
            if line is None:
                return "eof"
            try:
                msg = json.loads(line)
            except ValueError:
                continue  # non-JSON noise on stdout
            if not isinstance(msg, dict):
                return ("bad", f"non-object frame {type(msg).__name__}: "
                               f"{line.strip()[:80]}")
            if "method" in msg and "id" in msg:
                # Agent->client request: refuse it; the TUI owns approvals.
                if msg["method"] == "session/request_permission":
                    _write({"jsonrpc": "2.0", "id": msg["id"],
                            "result": {"outcome": {"outcome": "cancelled"}}})
                else:
                    _write({"jsonrpc": "2.0", "id": msg["id"], "error": {
                        "code": -32601, "message": "swarph sink: not supported"}})
                continue
            if "method" in msg:
                if admitted is not None and admitted(msg):
                    return "admitted"
                continue
            rid = msg.get("id")
            if type(rid) is int and rid == req_id:  # bool is not an id
                bad = _bad_response(msg)
                return ("bad", bad) if bad else msg

    def _exit_code() -> "int | None":
        """The client's exit code after the end of its output, None if it has not
        ended within `_GROK_LEADER_EXIT_WAIT_S` (nor past `deadline`)."""
        left = max(0.0, deadline - time.monotonic())
        try:
            return proc.wait(timeout=min(_GROK_LEADER_EXIT_WAIT_S, left))
        except subprocess.TimeoutExpired:
            return None

    def _bad_response(msg) -> str:
        """"" for a well-formed JSON-RPC 2.0 response, else why not
        (plan-review #9476 F3: check version and shape before classifying)."""
        if msg.get("jsonrpc") != "2.0":
            return f"response id={msg.get('id')} without jsonrpc 2.0"
        if ("result" in msg) == ("error" in msg):
            return f"response id={msg.get('id')} has neither or both result and error"
        if "error" in msg:
            e = msg["error"]
            if not (isinstance(e, dict) and type(e.get("code")) is int
                    and isinstance(e.get("message"), str)):
                return f"response id={msg.get('id')} has a malformed error member"
        return ""

    def _err(msg) -> str:
        e = msg["error"]  # shape checked by _bad_response
        return f"{e['code']} {e['message'][:160]}"

    def _call(req_id, method, params, what):
        why = _write({"jsonrpc": "2.0", "id": req_id, "method": method,
                      "params": params})
        if why:
            return f"{what}: {why}"
        msg = _await(req_id, deadline)
        if msg is None:
            return f"{what} timed out after {_timeout:.0f}s"
        if msg == "eof":
            return f"{what}: leader client exited (rc={_exit_code()})"
        if isinstance(msg, tuple):
            return f"{what}: protocol error: {msg[1]}"
        if "error" in msg:
            return f"{what} refused: {_err(msg)}"
        return ""

    echoed = []  # same-session user_message_chunk texts seen after the write

    def _is_admission(msg) -> bool:
        # Correlation is on the WHOLE attempt-unique text (it ends in this
        # attempt's nonce), never a prefix: MuseSink prompts share a generic
        # header, and a resend repeats the body (plan-review #9476 F1).
        p = msg.get("params")
        if not isinstance(p, dict) or p.get("sessionId") != sid:
            return False
        if msg.get("method") == "_x.ai/queue/changed":
            ents = p.get("entries")
            texts = ([e.get("text") for e in ents if isinstance(e, dict)]
                     if isinstance(ents, list) else [])
            return text in texts or p.get("runningText") == text
        u = p.get("update")
        if msg.get("method") == "session/update" and isinstance(u, dict) \
                and u.get("sessionUpdate") == "user_message_chunk":
            c = u.get("content")
            t = c.get("text") if isinstance(c, dict) else None
            if isinstance(t, str):
                echoed.append(t)
                return text in "".join(echoed)
        return False

    ok, reason, started = False, "", False
    try:
        reason = _call(1, "initialize", {
                      "protocolVersion": 1,
                      "clientCapabilities": {"fs": {"readTextFile": False,
                                                    "writeTextFile": False},
                                             "terminal": False}}, "initialize")
        if not reason:
            # #9486: the client answered, so it is connected. Its OWN link must
            # reach the leader that serves the TUI, before any load or prompt.
            bound, why = (_check_client or _grok_client_bound)(home, getattr(proc, "pid", None), leader)
            if not bound:
                reason = f"before session/load: {why}"
        reason = reason or _call(2, "session/load", {"sessionId": sid, "cwd": cwd,
                                                     "mcpServers": []},
                                 f"session/load {sid}")
        if not reason:
            started = True
            why = _write({"jsonrpc": "2.0", "id": 3, "method": "session/prompt",
                          "params": {"sessionId": sid, "prompt": [
                              {"type": "text", "text": text}]}})
            if why:
                # The write had STARTED: a timeout or a broken pipe can come
                # after the whole frame reached the client (plan-review #9477:
                # write() consumed it, then flush() raised). Not provably
                # absent, so never the retryable REFUSED.
                ok, reason = None, f"uncertain: session/prompt {why} after the write started"
            else:
                msg = _await(3, time.monotonic() + _admit, _is_admission)
                if msg == "admitted":
                    ok = True
                elif isinstance(msg, dict) and "error" in msg:
                    reason = f"session/prompt refused: {_err(msg)}"
                elif isinstance(msg, dict) and isinstance(msg["result"], dict):
                    ok = True  # a fast turn already answered OUR request id
                elif isinstance(msg, dict):
                    ok, reason = None, ("uncertain: session/prompt result is "
                                        f"{type(msg['result']).__name__}, not an object")
                elif isinstance(msg, tuple):
                    ok, reason = None, f"uncertain: protocol error after prompt: {msg[1]}"
                elif msg == "eof":
                    ok, reason = None, (f"uncertain: leader client exited "
                                        f"(rc={_exit_code()}) before admitting the prompt")
                else:
                    ok, reason = None, (f"uncertain: no admission of the prompt "
                                        f"within {_admit:.0f}s")
    except Exception as exc:  # validate #9466 V3: every exception is an outcome
        what = f"{type(exc).__name__}: {str(exc)[:120]}"
        if started:
            ok, reason = None, f"uncertain: {what} after the prompt write started"
        else:
            ok, reason = False, f"before the prompt: {what}"
    finally:
        import signal as _signal

        def _signal_group(sig):
            # The client leads its own group (start_new_session): signal the
            # group so helpers go too; a test double without a pid gets the
            # plain call.
            try:
                os.killpg(proc.pid, sig)
            except (AttributeError, TypeError, ProcessLookupError, PermissionError):
                (proc.kill if sig == _signal.SIGKILL else proc.terminate)()

        if stuck:
            # A writer is blocked in the full pipe and holds the stream lock:
            # kill first so its write fails, then never touch stdin.
            try:
                _signal_group(_signal.SIGKILL)
            except Exception:
                pass
            for t in stuck:
                t.join(2)
        else:
            try:
                proc.stdin.close()
            except (OSError, ValueError):
                pass
            try:
                _signal_group(_signal.SIGTERM)
            except Exception:
                pass
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                _signal_group(_signal.SIGKILL)
                proc.wait(timeout=5)
            except Exception:
                pass
        try:
            # Stragglers in the group (a helper that ignored SIGTERM) go too.
            os.killpg(proc.pid, _signal.SIGKILL)
        except Exception:
            pass
    if ok:
        # The race: the TUI's leader may have died during the send and the
        # client started a stray one. Delivered only if the SAME leader
        # (pid and start time) still serves the TUI (#9483).
        after, why = _check_leader(home, tui_pid)
        if after != leader:
            ok, reason = None, ("uncertain: the leader changed during the send "
                                f"({leader} before, {after} after){': ' + why if why else ''}")
    return (True, "") if ok else (ok, reason)


class GrokLeaderSink(MuseSink):
    """Wake a live grok TUI by injecting a turn through its shared leader.

    Same standing-wake and edge-trigger rules as MuseSink (#1452); only the
    send differs (card #2060 step 2). The TUI must run in leader mode, which
    grok turns off under any ``--sandbox`` profile.
    """

    send_label = "grok-leader send"

    def __init__(self, grok_home: str):
        Sink.__init__(self, f"grok-leader:{grok_home}")
        self.session = grok_home
        self.grok_home = grok_home

    def _send(self, text: str) -> tuple:
        return _grok_leader_send(self.grok_home, text)


_CODEX_SEND_TIMEOUT_S = 120.0


def _codex_send(thread: str, text: str, *,
                _run=subprocess.run,
                _which=shutil.which,
                _timeout: float = _CODEX_SEND_TIMEOUT_S,
                ) -> tuple:
    """One `codex queue --thread <thread> --message <text>`.

    Returns (True, "") on a verified queue, else (False, NAMED reason).
    Every refusal is named — non-zero exit, missing binary, launch/timeout
    failure — so a dead wake path reads as a reason, never as silence.
    `_run`/`_which` are injectable so the result mapping is testable without
    a codex binary on PATH. Unlike `muse session-message send`, codex queue
    is a same-box queue file write: no ingress gate, no peer approval.
    """
    prog = _which("codex")
    if not prog:
        return (False, "codex binary not found on PATH")
    argv = [prog, "queue", "--thread", thread, "--message", text]
    try:
        proc = _run(argv, capture_output=True, text=True,
                    timeout=_timeout)
    except FileNotFoundError:
        return (False, "codex binary not found on PATH")
    except subprocess.TimeoutExpired:
        return (False,
                f"codex queue timed out after {_timeout:.0f}s")
    except OSError as exc:
        return (False, f"codex queue failed to launch: {exc}")
    if getattr(proc, "returncode", 1) != 0:
        out = ((getattr(proc, "stdout", None) or "")
               + "\n" + (getattr(proc, "stderr", None) or ""))
        snippet = out.strip().splitlines()
        detail = snippet[-1][:200] if snippet else "no output"
        return (False,
                f"codex queue exited "
                f"{getattr(proc, 'returncode', '?')}: {detail}")
    return (True, "")


#: Card #1914: while a Codex standing wake holds, new DM bodies still go out,
#: at most one `codex queue` message per this many seconds since the last
#: send (any send: fresh, refresh or new-DM).
CODEX_NEW_DM_MIN_INTERVAL_S = 120.0
#: ...and if the cell shows no drain progress for this long while those sends
#: go out, the existing stall alert is raised once (60 ticks x 30 s, the
#: same span as stall_alert._STALL_FIRST on the default poll).
CODEX_NEW_DM_STALL_S = 1800.0


class CodexSink(Sink):
    """Wake the live gpt-ops session with `codex queue` instead of typing.

    Edge-triggered on the drain like MuseSink, with the card #1452 expiry:
    while `wake_outstanding` stands and drain progress continues, further
    deliveries hold the DM owed (None) with NO new send; after
    STANDING_WAKE_EXPIRY_S without progress exactly one fresh wake is sent;
    the next delivery after the drain sends again. There is no
    composer to read — codex queues into the session, it does not type —
    so there is no politeness gate, only the outstanding flag plus the
    gateway drain check. A refused or failed send returns False with a NAMED
    reason printed loud; it never advances the cursor in silence.
    """

    is_push = True

    def __init__(self, thread: str):
        super().__init__(f"codex:{thread}")
        self.thread = thread

    def _prompt(self, dms: list) -> str:
        # Full bodies cross: this prompt IS the delivery, and the cell must
        # answer the message it actually received, not a 160-char preview.
        lines = [
            f"You have {len(dms)} new mesh DM(s). "
            "Read each and act per your standing instructions.",
            "",
        ]
        for dm in dms:
            lines.append(
                f"--- id={dm.get('id')} from={dm.get('from_node')} "
                f"kind={dm.get('kind')} ---"
            )
            lines.append(dm.get("content") or "")
            lines.append("")
        return "\n".join(lines)

    def deliver(self, state: "MonitorState", dms: list, up_to_id: int) -> Optional[bool]:
        led = state.ledger(self.name)
        self.deferred_reason = None
        self.refresh_send = False
        thread = self.thread
        if thread == "@pin":
            from swarph_cli.codex_pin import resolve
            try:
                thread = resolve(state.self_name)
            except (OSError, ValueError) as exc:
                print(f"[monitor] {self.name}: {exc}", flush=True)
                return False
        unread = None
        if led.get("wake_outstanding"):
            # Lazy: watchdog imports mesh module-level, so the reverse must
            # not. Card #1452: shared standing-wake verdict — a poll that
            # sends nothing holds the DM owed (None), never delivered.
            from swarph_cli.commands.watchdog import _gateway_unread_count
            unread = _gateway_unread_count(state.gateway, state.self_name,
                                           state.token)
            swake = _standing_wake_verdict(led, unread)
            if swake == "drained":
                led["wake_outstanding"] = False  # drained since — re-arm
                if not dms and up_to_id <= int(led.get("last_delivered_id", 0)):
                    # Caught-up evaluation (item 2): the engine has already
                    # advanced the ledger on this drain (item 5) — no send.
                    return None
            elif swake == "expired":
                if not dms and up_to_id > int(led.get("last_delivered_id", 0)):
                    print(f"[monitor] {self.name}: {up_to_id} observed but no body "
                          f"recoverable from inbox.log for the owed range", flush=True)
                    return False
                # Item 5: with nothing newly owed the original body is gone
                # from the owed range; the refresh names what is unread.
                text = (self._prompt(dms) if dms
                        else _standing_refresh_prompt(unread, up_to_id))
                ok, reason = _codex_send(thread, text)
                if ok:
                    if hasattr(state, "process_start"):
                        state.process_start = False
                    limit = _standing_wake_limit(led)
                    led["wake_outstanding"] = True
                    led["last_wake_injected_at"] = time.time()
                    _note_fresh_wake(led, unread, expired=True)
                    self.refresh_send = True
                    print(f"[monitor] {self.name}: standing wake expired after "
                          f"{limit:.0f}s without drain progress "
                          f"— sent one fresh wake", flush=True)
                    return True
                print(f"[monitor] {self.name}: codex send FAILED: {reason}", flush=True)
                return False
            elif dms:
                # Card #1914: NEW DM bodies are owed (the engine replays only
                # ids above last_delivered_id). codex queue appends at the
                # end of the running turn and never types into a composer,
                # so the hold that protects a human's line has nothing to
                # protect here. Send them, at most one queue message per
                # CODEX_NEW_DM_MIN_INTERVAL_S since the last send, so a long
                # turn cannot pile up messages. Refresh-only polls (no new
                # bodies) keep the #1452 hold below.
                now = time.time()
                since = now - float(led.get("last_wake_injected_at") or 0.0)
                # A new-DM send is NOT drain progress, so it leaves
                # wake_progress_at alone. If the cell has not drained for
                # CODEX_NEW_DM_STALL_S while bodies keep going out, raise the
                # existing stall alert once; the engine's drain branch clears
                # it (standing_refresh_alerted_id marks it as standing).
                anchor = float(led.get("wake_progress_at")
                               or led.get("last_wake_injected_at") or now)
                if (now - anchor >= CODEX_NEW_DM_STALL_S
                        and not int(led.get("standing_refresh_alerted_id", 0) or 0)):
                    from swarph_cli import login_alarm, stall_alert
                    # Routed: never held by this cell (its record DM would be
                    # self-addressed and pin the unread count, #1915).
                    note = login_alarm.active_stall_note(state, sink=self, now=now)
                    pending_n = unread if isinstance(unread, int) and unread > 0 else len(dms)
                    if note:
                        sent = stall_alert.send_stall_alert_routed(
                            state.gateway, state.token, state.self_name,
                            int(led.get("deferred_ticks", 0) or 0),
                            pending_n, note)
                        if sent is True:
                            login_alarm.mark_note_sent(state, self, note)
                    else:
                        sent = stall_alert.send_stall_alert_routed(
                            state.gateway, state.token, state.self_name,
                            int(led.get("deferred_ticks", 0) or 0),
                            pending_n)
                    if sent is not False:   # open, or skipped by config: once
                        led["standing_refresh_alerted_id"] = up_to_id
                    print(f"[monitor] {self.name}: no drain progress for "
                          f"{now - anchor:.0f}s while new DMs keep arriving "
                          f"— stall alert "
                          f"{ {True: 'raised', None: 'skipped (no holder but this cell)', False: 'FAILED, retried next poll'}[sent] }",
                          flush=True)
                fresh = bool(getattr(state, "process_start", False))
                if since >= CODEX_NEW_DM_MIN_INTERVAL_S or fresh:
                    ok, reason = _codex_send(thread, self._prompt(dms))
                    if ok:
                        if hasattr(state, "process_start"):
                            state.process_start = False
                        led["wake_outstanding"] = True
                        led["last_wake_injected_at"] = now
                        if isinstance(unread, int):
                            led["wake_last_unread"] = int(unread)
                        # Not proof the cell drains: like a refresh, this send
                        # must neither reset deferred_ticks nor clear a stall
                        # alert (#1452 item 6), so a never-draining cell still
                        # reaches the alert.
                        self.refresh_send = True
                        print(f"[monitor] {self.name}: standing wake ({swake}) but "
                              f"{len(dms)} new DM(s) owed — sent one queue message "
                              f"({since:.0f}s since the last send)", flush=True)
                        return True
                    print(f"[monitor] {self.name}: codex send FAILED: {reason}", flush=True)
                    return False
                wait = CODEX_NEW_DM_MIN_INTERVAL_S - since
                self.deferred_reason = (
                    f"standing wake ({swake}), new DM held owed by the "
                    f"{CODEX_NEW_DM_MIN_INTERVAL_S:.0f}s send rate limit — "
                    f"next send in {wait:.0f}s")
                print(f"[monitor] {self.name}: {self.deferred_reason}", flush=True)
                return None
            elif swake == "unreadable":
                print(f"[monitor] {self.name}: standing wake, unread unreadable "
                      f"(None) — DM held owed, no send this poll", flush=True)
                self.deferred_reason = (
                    "standing wake, unread unreadable — DM held owed, no send")
                return None
            else:
                print(f"[monitor] {self.name}: standing wake ({swake}) — DM held "
                      f"owed, no send this poll", flush=True)
                self.deferred_reason = (
                    f"standing wake ({swake}) — DM held owed, no send")
                return None
        if not dms:
            # Nothing recoverable to hand over (log rotated) — do NOT claim
            # a delivery; the ledger stays and the gap stays visible.
            print(f"[monitor] {self.name}: {up_to_id} observed but no body "
                  f"recoverable from inbox.log for the owed range", flush=True)
            return False
        # Module-global lookup on purpose: the sidecar regression suites patch
        # `mesh._codex_send`, and a `from`-import here would silently bypass them.
        ok, reason = _codex_send(thread, self._prompt(dms))
        if ok:
            if hasattr(state, "process_start"):
                state.process_start = False
            led["wake_outstanding"] = True
            led["last_wake_injected_at"] = time.time()
            _note_fresh_wake(led, unread)
            return True
        print(f"[monitor] {self.name}: codex send FAILED: {reason}", flush=True)
        return False

    def pending_label(self, count: int) -> str:
        plural = "s" if count != 1 else ""
        return f"{count} DM{plural} not yet delivered to {self.name}"


def parse_sink(spec: str) -> Sink:
    """`--deliver SINK` -> Sink. Unknown or held specs RAISE; nothing no-ops."""
    if spec == "pull":
        return PullSink()
    if spec == "none":
        return NoneSink()
    if spec == "stdout":
        return StdoutSink()
    if spec.startswith("cursor-print:"):
        target = spec[len("cursor-print:"):]
        if not target:
            raise MonitorSinkError(
                "sink 'cursor-print:' needs a cell name, e.g. cursor-print:cursor-win"
            )
        return CursorPrintSink(target)
    if spec.startswith("tmux-notify:"):
        target = spec[len("tmux-notify:"):]
        if not target:
            raise MonitorSinkError(
                "sink 'tmux-notify:' needs a target, e.g. tmux-notify:lab:0.0"
            )
        return TmuxNotifySink(target)
    if spec.startswith("tmux:"):
        target = spec[len("tmux:"):]
        if not target:
            raise MonitorSinkError("sink 'tmux:' needs a target, e.g. tmux:lab:0.0")
        return TmuxSink(target)
    if spec.startswith("muse:"):
        session = spec[len("muse:"):]
        if not session:
            raise MonitorSinkError(
                "sink 'muse:' needs a session, e.g. muse:<session-uuid>"
            )
        return MuseSink(session)
    if spec.startswith("grok-leader:"):
        home = spec[len("grok-leader:"):]
        if not home:
            raise MonitorSinkError(
                "sink 'grok-leader:' needs the cell's grok home, e.g. "
                "grok-leader:/home/ubuntu/grok-researcher/.grok-cell/.grok"
            )
        return GrokLeaderSink(home)
    if spec.startswith("codex:"):
        thread = spec[len("codex:"):]
        if not thread:
            raise MonitorSinkError(
                "sink 'codex:' needs a thread, e.g. codex:<session-uuid>"
            )
        return CodexSink(thread)
    if spec.startswith("webhook:"):
        # HELD by the commander: outward-facing egress, and a build greenlight
        # does not clear an egress gate. It must EXIT, not silently no-op — a
        # held feature that no-ops rots into a phantom capability, where someone
        # configures it, sees no error, and believes it is delivering.
        raise MonitorSinkError(
            "sink 'webhook:' is HELD pending the commander's egress gate "
            "(card #122); it is not implemented and will not be silently "
            "ignored. Use --deliver pull / tmux:<target> / stdout / none."
        )
    raise MonitorSinkError(
        f"unknown sink {spec!r}; expected pull, none, stdout, tmux:<target>, "
        "tmux-notify:<target>, cursor-print:<cell>, muse:<session>, "
        "grok-leader:<grok-home>, or codex:<thread>"
    )


def _inherit_codex_pin_cursor(self_name: str, sinks: list, ledgers: dict) -> bool:
    """Start-time Codex cursor policy lives in ``codex_gate_start``.

    MonitorState still calls this. Returning false keeps it from writing a
    second, same-session-only copy over the per-cell floor.
    """
    return False


def _usable_codex_cursor(led) -> "int | None":
    """An int cursor, or None when the ledger is missing or unusable.

    Bool is a subclass of int and is unusable. Pull is not a Codex ledger.
    """
    if not isinstance(led, dict):
        return None
    value = led.get("last_delivered_id")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _codex_floor(ledgers: dict) -> "tuple[int | None, list[str]]":
    """Max usable Codex cursor, and the names of unusable Codex ledgers.

    Every ``codex:`` ledger counts (Decision 1). ``pull`` does not.
    """
    best: "int | None" = None
    bad: list[str] = []
    for name, led in ledgers.items():
        if not str(name).startswith("codex:"):
            continue
        cur = _usable_codex_cursor(led)
        if cur is None:
            bad.append(str(name))
        elif best is None or cur > best:
            best = cur
    return best, bad


def _archive_tail_id(path: Path) -> "int | None":
    """Newest parseable DM id in inbox.log, or None when it cannot be a floor."""
    if not path.exists():
        return None
    newest: "int | None" = None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            dm = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(dm, dict):
            continue
        value = dm.get("id")
        if isinstance(value, bool) or not isinstance(value, int):
            continue
        if newest is None or value > newest:
            newest = value
    return newest


def _load_raw_ledgers(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _ledger_file_status(path: Path) -> "tuple[str, dict]":
    """Distinguish a missing ledger file from one that cannot be trusted.

    ``absent`` is a first start. ``unreadable`` is history that must not be
    treated as empty: a present file that is not a JSON object.
    """
    if not path.exists():
        return "absent", {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return "unreadable", {}
    if not isinstance(data, dict):
        return "unreadable", {}
    return "ok", data


def _codex_sinks(sinks: list) -> list:
    return [s for s in sinks if isinstance(s, CodexSink)]


def codex_gate_start(
    self_name: str,
    sinks: list,
    ledgers_path: Path,
    inbox_path: Path,
    recover: bool,
) -> "tuple[int, bool, tuple]":
    """R0 > R1 > R3 > R2 before any other start write.

    Returns ``(rc, arm_unread, accepted_unusable)``. A refusal prints its
    line and does not write. ``arm_unread`` is true when this start binds,
    rebinds, raises the per-cell floor, or recovers. ``accepted_unusable``
    names Codex ledgers this recovery deliberately left untouched. The
    running process does not hold on those names. A later start without
    the flag still refuses, and a ledger that becomes unusable afterwards
    still stops delivery.
    """
    codex = _codex_sinks(sinks)
    if not codex:
        return 0, False, ()
    if len(codex) > 1:
        names = ", ".join(s.name for s in codex)
        print(
            "swarph monitor: REFUSING to start -- one active Codex sink per "
            f"cell (configured {names}). Nothing was sent and nothing was written.",
            file=sys.stderr,
        )
        return 2, False, ()

    sink = codex[0]
    alias = sink.thread == "@pin"
    session = None
    if alias:
        from swarph_cli.codex_pin import resolve
        try:
            session = resolve(self_name)
        except (OSError, ValueError) as exc:
            print(
                f"swarph monitor: REFUSING to start -- {exc}\n"
                "  No ledger was created. A resuming `swarph spawn "
                f"{self_name}` writes the pin; then start the monitor.",
                file=sys.stderr,
            )
            return 2, False, ()

    status, raw = _ledger_file_status(ledgers_path)
    if status == "unreadable":
        if not recover:
            print(
                "swarph monitor: REFUSING to start -- ledgers.json is "
                "unusable history. Nothing was sent and no ledger was "
                "rewritten. Pass --recover-codex-pin to recover this sink.",
                file=sys.stderr,
            )
            return 2, False, ()
        rc, arm = _codex_recover(
            sink, session, {}, None, ["ledgers.json"], ledgers_path, inbox_path,
        )
        return rc, arm, ()

    floor, bad = _codex_floor(raw)
    if bad:
        if not recover:
            print(
                "swarph monitor: REFUSING to start -- codex ledger "
                + ", ".join(bad)
                + " is unusable. Nothing was sent and no ledger was rewritten. "
                "Pass --recover-codex-pin to recover this sink.",
                file=sys.stderr,
            )
            return 2, False, ()
        rc, arm = _codex_recover(
            sink, session, raw, floor, bad, ledgers_path, inbox_path,
        )
        if rc != 0:
            return rc, arm, ()
        accepted = tuple(name for name in bad if name != sink.name)
        return rc, arm, accepted

    rc, arm = _codex_bind(sink, session, raw, floor, ledgers_path)
    return rc, arm, ()


def _write_raw_ledgers(path: Path, raw: dict) -> None:
    _write_ledgers_atomic(path, raw)


def _codex_bind(sink, session, raw: dict, floor: "int | None", ledgers_path: Path) -> "tuple[int, bool]":
    """R2. Write only this sink's ledger. Never lower a usable cursor."""
    alias = sink.thread == "@pin"
    name = sink.name
    current = raw.get(name)
    have = _usable_codex_cursor(current)
    if floor is None:
        target = 0 if have is None else have
    else:
        target = floor if have is None or floor >= have else have
    old_bound = current.get("bound_session") if isinstance(current, dict) else None
    created = not isinstance(current, dict)
    raised = have is not None and target > have
    rebound = alias and old_bound != session
    if not created and not raised and not rebound:
        return 0, False
    if isinstance(current, dict):
        led = dict(current)
    else:
        led = _new_ledger()
    if have is None or target != have:
        led["last_delivered_id"] = target
    if alias:
        led["bound_session"] = session
    if alias and isinstance(old_bound, str) and old_bound != session:
        print(
            f"swarph monitor: codex:@pin rebind {old_bound} -> {session} at {target}",
            file=sys.stderr,
        )
    raw[name] = led
    _write_raw_ledgers(ledgers_path, raw)
    return 0, True


def _codex_recover(
    sink, session, raw: dict, floor: "int | None", bad: list, ledgers_path: Path, inbox_path: Path,
) -> "tuple[int, bool]":
    """Recovery writes only X. No usable floor uses the archive tail, or refuses."""
    if floor is None:
        tail = _archive_tail_id(inbox_path)
        if tail is None:
            print(
                "swarph monitor: REFUSING to start -- no trusted no-replay "
                "boundary exists. Nothing was sent and no ledger was rewritten.",
                file=sys.stderr,
            )
            return 2, False
        target = tail
        source = "archive-tail"
    else:
        target = floor
        source = "usable-floor"
    name = sink.name
    current = raw.get(name)
    have = _usable_codex_cursor(current)
    if have is not None and have > target:
        target = have
    if isinstance(current, dict):
        led = dict(current)
    else:
        led = _new_ledger()
    led["last_delivered_id"] = target
    if sink.thread == "@pin" and session is not None:
        led["bound_session"] = session
    ignored = ", ".join(bad)
    print(
        f"swarph monitor: --recover-codex-pin cursor {target} source {source}"
        + (f"; ignored unusable {ignored}" if ignored else ""),
        file=sys.stderr,
    )
    raw[name] = led
    _write_raw_ledgers(ledgers_path, raw)
    return 0, True


def _new_ledger() -> dict:
    return {
        "last_delivered_id": 0,
        "last_delivery_at": 0.0,
        "consecutive_failures": 0,
        "first_failure_at": None,
        "failure_alert_sent": False,
        "deferred_ticks": 0,
        "created_at": time.time(),
    }


def _read_ledgers(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        # Losing a ledger costs at most a duplicate delivery; refusing to start
        # costs every delivery. Say it loudly and carry on.
        print(f"[monitor] ignoring unreadable ledgers {path}: {exc}",
              file=sys.stderr, flush=True)
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for name, led in data.items():
        if not isinstance(led, dict):
            continue
        base = _new_ledger()
        base.update(led)
        out[str(name)] = base
    return out


def _write_ledgers_atomic(path: Path, ledgers: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(ledgers, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _replay_from_inbox_log(
    path: Path, after_id: int, limit: int
) -> tuple[list, int, list[str]]:
    """Owed DMs newer than `after_id`, newest `limit` kept.

    Returns ``(dms, skipped, pending_from)``.

    ``pending_from`` is the distinct-sender set over EVERY matching log entry,
    not over the capped ``dms`` list (#126). The deque bounds returned LINES;
    the sender set was taken from it by convenience and understated who was
    waiting (evicting the longest-waiting senders first).

    This is BOTH the restart-retry path and the late-attached-sink replay path.
    They are the same question — "what does this ledger still owe" — so they get
    one mechanism; two would drift.
    """
    if not path.exists():
        return [], 0, []
    keep: deque = deque(maxlen=max(0, limit))
    total = 0
    from_nodes: set[str] = set()
    try:
        with path.open("r", encoding="utf-8") as fp:
            for raw in fp:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    dm = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if int(dm.get("id", 0)) <= after_id:
                    continue
                total += 1
                keep.append(dm)
                src = dm.get("from_node")
                if src is not None and str(src):
                    from_nodes.add(str(src))
    except OSError as exc:
        print(f"[monitor] cannot replay {path}: {exc}", file=sys.stderr, flush=True)
        return [], 0, []
    return list(keep), total - len(keep), sorted(from_nodes)


class MonitorState:
    def __init__(
        self,
        *,
        self_name: str,
        state_dir: Path,
        gateway: str,
        token: str,
        sinks: list,
        poll_s: int = _DEFAULT_POLL_S,
        min_interval_s: int = _DEFAULT_WAKE_MIN_INTERVAL_S,
        log_prefix: str = "[monitor]",
        replay_limit: int = _MONITOR_REPLAY_LIMIT,
    ):
        self.self_name = self_name
        self.state_dir = Path(state_dir)
        self.gateway = gateway.rstrip("/")
        self.token = token
        self.sinks = list(sinks)
        self.poll_s = poll_s
        self.min_interval_s = min_interval_s
        self.log_prefix = log_prefix
        self.replay_limit = replay_limit
        self.cursor_path = self.state_dir / "cursor.json"
        self.ledgers_path = self.state_dir / "ledgers.json"
        self.inbox_log_path = self.state_dir / "inbox.log"
        self.inbox_blocked_path = self.state_dir / _INBOX_BLOCKED_FILE
        self._inbox_blocked_logged = self.inbox_blocked_path.exists()
        # Card #1620: a blocked episode can outlive its file -- the file is
        # removed as soon as the unread_only probe clears the block, while
        # the oversized row still caps the all-read poll. While this is set,
        # a capped poll takes the blocked fast path (#5602: at most 3 reads
        # when idle) and logs nothing new.
        self._inbox_blocked_active = self.inbox_blocked_path.exists()
        # Card #1635 (D1): size of the largest window the last blocked
        # search found under the cap. Idle blocked polls ask for this
        # many rows (not limit=1) so the pull sink sees the whole
        # delivered window. In-memory only: a restart falls back to
        # limit=1 until the next search runs.
        self._inbox_blocked_window = 1
        self.pidfile_path = self.state_dir / _MONITOR_PIDFILE
        self.heartbeat_path = self.state_dir / "drain_heartbeat.json"
        # `observed` is the real dict; `cursor` is what the engine touches. The
        # deprecated sidecar swaps `cursor` for a view (see _LegacyCursorView).
        self.observed = _read_cursor(self.cursor_path)
        self.cursor = self.observed
        self.ledgers = _read_ledgers(self.ledgers_path)
        self.preserved_ledgers = {
            str(name): led
            for name, led in _load_raw_ledgers(self.ledgers_path).items()
            if isinstance(led, dict)
        }
        self.codex_unread_arm = False
        self.codex_unread_attempts = 0
        self.codex_unread_stopped = False
        self.codex_unusable_alerted = False
        self.codex_pin_missing = False
        self.codex_accepted_unusable = set()
        if not self.ledgers_path.exists() and "pending_wake" in self.observed:
            self._migrate_pre_122_ledger()
        if _inherit_codex_pin_cursor(self.self_name, self.sinks, self.ledgers) \
                and self.ledgers_path.exists():
            _write_ledgers_atomic(self.ledgers_path, self.ledgers)
        # Ledgers are keyed by the sink STRING, so renaming a pane creates a
        # fresh ledger that replays from zero. That is a deliberate trade (no ids
        # for an operator to manage) — `status` reports `ledger_missing` so the
        # surprise replay is visible rather than mysterious.
        self.new_ledgers = {s.name for s in self.sinks
                            if s.keeps_ledger and s.name not in self.ledgers}
        self.deliveries: dict = {}
        # A new process may deliver one newly owed codex DM even when the
        # previous process sent inside the 120s window. Later polls in this
        # process keep that window (card #2028 restart).
        self.process_start = True
        self.consecutive_empty = 0
        self.disconnect_since: Optional[float] = None
        self.shutdown_requested = False
        self.iterations = 0
        self.dms_seen = 0
        # #125 option c: channel polling state
        self.channel_cursors: dict = self.observed.get("channel_cursors", {})
        self.pending_channel_posts: list = self.observed.get("pending_channel_posts", [])

    def _migrate_pre_122_ledger(self) -> None:
        """Adopt a pre-card-#122 cursor's `pending_wake` as the initial ledger.

        A `pending_wake` key in cursor.json with no ledgers.json beside it means
        this state dir was last written by the one-sink sidecar, where the ledger
        WAS that boolean. Without this, every upgraded peer's first poll would
        see `last_delivered_id=0` against a cursor in the thousands, fire a
        redundant wake and report a capped replay of mail it already delivered.

        Applied uniformly to every ledger-keeping sink -- this is the degenerate
        one-sink ledger being generalized, not a per-sink special case.
        """
        observed = int(self.observed.get("last_msg_id", 0))
        seed = 0 if self.observed.get("pending_wake") else observed
        for sink in self.sinks:
            if not sink.keeps_ledger:
                continue
            led = _new_ledger()
            led["last_delivered_id"] = seed
            raw = self.observed.get("last_wake_at")
            try:
                stamp = float(raw) if raw is not None else 0.0
            except (TypeError, ValueError):
                stamp = 0.0
            led["last_delivery_at"] = stamp
            # A positive file value is the only wake time the old cursor had.
            # 0.0 was the unread default, not a measurement — leave the key
            # absent so a later read is unknown, not "never".
            if stamp > 0:
                led["last_wake_at"] = stamp
            self.ledgers[sink.name] = led

    def ledger(self, name: str) -> dict:
        led = self.ledgers.get(name)
        if led is None:
            led = _new_ledger()
            # The first codex:@pin ledger records its pin in this same object,
            # so the atomic write that creates the alias already carries it.
            # A later start then treats the bound alias as its own cursor.
            if name == "codex:@pin":
                try:
                    from swarph_cli.codex_pin import resolve
                    led["bound_session"] = resolve(self.self_name)
                except (OSError, ValueError):
                    pass
            self.ledgers[name] = led
        return led


def _log_dm(state: MonitorState, dm: dict) -> None:
    """Append to inbox.log for EVERY observed DM, whatever the sinks do.

    This archive is the thing that makes a late-attached sink able to replay, and
    the thing that makes an owed delivery survive a restart. It is written before
    any delivery is attempted, on purpose.
    """
    state.inbox_log_path.parent.mkdir(parents=True, exist_ok=True)
    with state.inbox_log_path.open("a", encoding="utf-8") as fp:
        fp.write(json.dumps(dm) + "\n")
    print(
        f"{state.log_prefix} id={dm.get('id')} from={dm.get('from_node')} "
        f"kind={dm.get('kind')}",
        flush=True,
    )


_WAKE_PROMPT = "check mesh"
# Opencode has no push channel (#601). The wake is one line that names the
# pull tool and carries no DM body, so the turn cannot answer mail it was
# not shown. Longer than _WAKE_PROMPT, so wake-text detection strips this
# one first.
_OPENCODE_WAKE_PROMPT = "check mesh: swarph_dm_unread"
# Grok's TUI has the same shape (#715, grok 1.0.41): no push channel, so
# the wake is one line naming the pull tool and no DM body.
_GROK_WAKE_PROMPT = "check mesh: swarph_dm_unread"
# Muse 1.4.1 has no push channel either. The wake names the pull tool,
# same text the grok and opencode sinks inject.
_MUSE_WAKE_PROMPT = "check mesh: swarph_dm_unread"
_COPILOT_WAKE_PROMPT = "check mesh: swarph_dm_unread"
# A finished turn keeps its ▣ header and adds a duration.
# Short turns read `· 3.3s` (drop-on-meta-edge, 1.18.33, card #961 post
# 54557). A longer idle turn reads `· 3m 4s` (opencode pane, 2026-09-29
# 07:10Z). Long turns read h/m-only: `· 4h 59m`, `· 12m`, `· 1h` (opencode,
# card #1052 — the old regex needed trailing seconds and read these as
# live for 32h). On a wide pane the same row continues into the sidebar,
# so the duration is not the end of the line. An in-progress header has
# no duration.
_OPENCODE_DONE = re.compile(
    r"·\s*(?:(?:\d+h\s+)?(?:\d+m\s+)?\d+(?:\.\d+)?s"
    r"|\d+h(?:\s+\d+m)?"
    r"|\d+m)\b"
)
# Submit-verify bounds (#533): the settle pause lets the -l literal LAND in
# the composer before Enter can submit it (the blind gesture raced this), and
# the attempt bound keeps a never-submitting pane from being Enter-spammed
# forever — the wake stays owed instead.
_WAKE_SETTLE_S = 0.6
_WAKE_SUBMIT_ATTEMPTS = 4
# How long a wake_outstanding flag is trusted without a drain (#616). Long
# enough that a legitimately queued follow-up survives a marathon agent turn;
# short enough that a lost wake costs minutes of silence, not hours. The
# retry self-rate-limits: a successful re-injection re-anchors the clock.
_WAKE_STALE_S = STANDING_WAKE_EXPIRY_S


def _capture_pane_lines(target: str) -> Optional[list[str]]:
    """The pane's non-empty lines, or None when the pane is UNREADABLE
    (capture error / non-zero rc). Shared by the wake verifier and the
    politeness gate — None must always fail closed, never "probably fine".

    NOT a fixed tail window: cursor's TUI renders chrome BELOW the composer
    (task count, model/status bar, '~' — measured live on cursor-lin
    2026-08-24: the composer sits 4 non-empty lines from the bottom), so a
    tail-3 lands entirely in the chrome and reads every cursor pane as
    unknown. The composer is identified structurally instead — see
    _composer_line."""
    try:
        r = proc_limit.call(subprocess.run, 
            ["tmux", "capture-pane", "-p", "-t", target],
            capture_output=True,
            timeout=5,
            text=True, encoding="utf-8", errors="replace",
         role="command", site="mesh.4089")
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return [ln for ln in (r.stdout or "").splitlines() if ln.strip()]


_COMPOSER_MARKERS = (">", "›", "→")


def _composer_line(lines: list[str]) -> Optional[str]:
    """The LAST non-empty line starting with a composer marker — by TUI
    layout the composer is always the bottom-most prompt line; everything
    below it is chrome (status bars never start with a marker), and
    everything above is history. Cursor echoes submitted prompts as
    '│ ○ text │' and claude/codex as '> text' ABOVE the composer, so the
    last-marker rule is what keeps history out of the reading. Markers:
    '>' claude, '›' codex (gpt-ops live capture), '→' cursor (measured live
    on cursor-lin 2026-08-24: the composer renders '→ Add a follow-up')."""
    composer = None
    for ln in lines:
        s = ln.strip()
        if s.startswith(_COMPOSER_MARKERS):
            composer = s
    return composer


def _wake_still_pending(target: str) -> Optional[bool]:
    """Projection of the four-way composer state (gpt-ops, PR #312 round 4):

    True = the composer holds ONLY wake text (one unsubmitted wake, or the
    pre-fix stacked concatenation 'check meshcheck mesh' — both are drained
    by the retry Enter). False = anything else OBSERVED: a clear composer
    (the wake submitted) OR human text in the line — including wake text
    MERGED with human text ('> check mesh half-typed', typed during the
    settle). Merged must stop the loop WITHOUT another Enter: that Enter
    would submit the human's half-typed line (#403's shape). The wake is
    then out of our hands — the human owns the line, and the busy-deferral
    in TmuxSink.deliver keeps the wake owed until they send it. None =
    UNKNOWN (unreadable / no composer line recognized) — and unknown must
    FAIL CLOSED (gpt-ops, PR #306): an unverified retry Enter is not a
    no-op, it is a keypress into a pane whose composer may hold a human's
    half-typed line. Unknown stops the loop and owes the wake; it never
    earns another Enter."""
    state = _composer_state(target)
    if state is None:
        return None
    return state == "wake"


#: Empty composer placeholders measured in the supported interactive harnesses.
#: Treating either as human text would defer every wake forever for that harness.
_COMPOSER_PLACEHOLDERS = ("Add a follow-up", "Ask Codex to do anything")

def _is_empty_placeholder(content: str) -> bool:
    """True when the composer body is ONLY a harness's empty placeholder.

    Card #1869 (#7596): this was ``content.startswith(placeholders)``, so a
    human line beginning with the placeholder ('Ask Codex to do anything
    about the login redirect') read clear and could be typed over. Now the
    whole body must equal a placeholder after collapsing whitespace and
    case. The one allowed suffix is cursor's right-aligned run hint
    (``_CURSOR_RUN_HINT``) after its own placeholder, which it draws on the
    composer row while a turn runs.
    """
    norm = " ".join(content.split()).casefold()
    for ph in _COMPOSER_PLACEHOLDERS:
        p = " ".join(ph.split()).casefold()
        if norm == p:
            return True
        if ph == "Add a follow-up" and norm == f"{p} {_CURSOR_RUN_HINT}":
            return True
    return False


#: cursor's composer row carries a right-aligned run-state hint while a turn
#: runs ('ctrl+c to stop', measured live on cursor-lin 2026-08-24). Read on
#: the COMPOSER LINE only: scrollback can quote the string (it has appeared
#: in cursor-lin's own history), and a whole-pane search would read a
#: running agent into an idle one forever.
_CURSOR_RUN_HINT = "ctrl+c to stop"

#: A live cursor turn draws a braille spinner and then ``Thinking``,
#: ``Running``, or ``Working`` on the row directly above the Tip/composer
#: block. A quote of that row anywhere else, including a code echo, is not
#: a turn. The match is anchored: stripped text has to start with the glyph.
_CURSOR_SPINNER_ROW = re.compile(
    r"^[\u2800-\u28FF]+\s*(?:Thinking|Running|Working)\b"
)

#: How many non-empty rows at the bottom can hold the cursor composer.
#: Measured on cursor-lin 2026-09-30: the composer is the 4th non-empty row
#: from the bottom (composer, task count, model footer, tilde). A quote of
#: that row higher in the pane is scrollback, not the composer. Blank rows
#: between those chrome lines do not count: a raw tail of N lines drops the
#: composer off the window when the screen interleaves blanks.
_CURSOR_COMPOSER_TAIL = 6

#: The 1.18.33 permission dialog draws ``△ Permission required`` above a
#: stack of option rows. On the measured screen that row is the 10th
#: non-empty row from the bottom, outside the composer tail.
_OPENCODE_PERMISSION_TAIL = 12


def _nonempty_tail(lines: list[str], n: int) -> list[str]:
    """The last ``n`` rows that contain text. Blank rows are not rows."""
    filled = [ln for ln in lines if ln.strip()]
    return filled[-n:]


def _only_wake_text(content: str) -> bool:
    """True when the composer holds wake text and nothing else.

    The opencode prompt contains the cursor/claude prompt as a prefix, so
    the longer string is removed first. A stack of either prompt still
    counts as wake text (one Enter drains it). Anything left over is a
    human's line.
    """
    rest = content
    for prompt in (_MUSE_WAKE_PROMPT, _GROK_WAKE_PROMPT, _OPENCODE_WAKE_PROMPT, _WAKE_PROMPT):
        rest = rest.replace(prompt, "")
    return rest.strip() == ""


def _opencode_mode_row(line: str) -> bool:
    """The mode row under the input. ``--auto`` inserts a word, so the row
    is ``Build ·`` or ``Build auto ·`` (measured 1.18.33, both shapes).
    """
    s = line.strip()
    if not s.startswith("┃") or "·" not in s:
        return False
    body = s[1:].strip()
    return body.startswith("Build") or body.startswith("Plan")


def _opencode_permission_row(line: str) -> bool:
    """The 1.18.33 dialog, drawn inside the box.

    The row is ``┃  △ Permission required``. The mode row and the ``╹▀``
    border are gone on that screen, so this row is the whole signal.
    """
    s = line.strip()
    return s.startswith("┃") and "△" in s and "Permission required" in s


def _is_opencode_composer_row(line: str) -> bool:
    """One row of the opencode box: the mode row, the ``╹▀`` border, or the
    permission dialog. A quote of ``┃ Build ·`` above the tail is not this."""
    s = line.strip()
    return s.startswith("╹▀") or _opencode_mode_row(line) or _opencode_permission_row(line)


def _is_opencode_pane(lines: list[str]) -> bool:
    """The opencode composer box, measured on 1.18.33.

    Decided by ``_bottom_tui``: the mode row, the ``╹▀`` border, or the
    permission dialog has to be the bottom-most composer in the non-empty
    tail. A cursor pane that merely quotes ``┃ Build ·`` is not opencode.
    """
    return bool(lines) and _bottom_tui(lines) == "opencode"


def _last_box_header(lines: list[str]) -> Optional[str]:
    """The LAST ▣ header on screen. Scrollback keeps old headers (card
    #1052: a finished `4h 59m` header above the live tail); only the
    bottom-most one judges the turn."""
    for ln in reversed(lines):
        if ln.strip().startswith("▣"):
            return ln.strip()
    return None


def _opencode_running(lines: list[str]) -> bool:
    """True only while a turn is in progress.

    Only the footer judges: ``esc interrupt`` present = running; absent
    = NOT running, whatever the last ▣ header says. An ABORTED/ERRORED
    turn prints its header and never adds a duration or the interrupt
    hint (card #989, 60 deferred ticks 2026-10-09) — the old
    header-without-duration fallback read it as running forever.
    A finished turn keeps the ▣ header and adds a duration
    (``· <n>s`` or h/m-only like ``· 4h 59m``), with no interrupt hint.
    That pane is idle. The permission dialog is not a turn; it has its
    own branch.
    """
    return any("esc interrupt" in ln for ln in lines)


def _opencode_turn_finished(lines: list[str]) -> bool:
    """The last ▣ header carried a duration and the interrupt hint is gone."""
    if _opencode_running(lines):
        return False
    last = _last_box_header(lines)
    return last is not None and bool(_OPENCODE_DONE.search(last))


# Card #989 rework (gemini #1427 FAIL on the footer-alone rule): a live
# turn's FIRST frame shows the bare ▣ header before the footer renders,
# so footer-alone reads a booting turn as idle and a wake lands in it.
# Time tells boot from abort apart: a bare last header with no interrupt
# hint is MAYBE-STARTING on first sight (defer); it becomes IDLE only
# when the same pane is seen unchanged on a later poll at least this
# many seconds later (the monitor polls each minute, so about 2 polls).
_MAYBE_START_GRACE_S = 60
# Card #1222: the grace above is reset every time the footer CHANGES ("a
# progressing turn rewrites this region every poll"), which is right for a
# booting turn — but a pane whose footer churns FOREVER (a recreated session
# showing a bare header — the 2026-10-18 opencode deafness) re-arms first_seen
# on every poll and NEVER matures to idle. wake_outstanding then stands
# indefinitely: 8h of deafness, three offers never woke the cell. This ABSOLUTE
# cap is anchored to the FIRST sighting of maybe-starting and is NOT reset by
# churn, so a bare header past it reads idle and the wake can re-inject. 600 s
# matches #616's _WAKE_STALE_S bound.
_MAYBE_START_MAX_S = 600.0


def _opencode_pane_fingerprint(lines: list[str]) -> str:
    """Content fingerprint of the last ▣ header + footer region (every
    line from the last header to the end of the capture, stripped). A
    progressing turn rewrites this region every poll; an aborted one
    sits byte-identical."""
    start = 0
    for i, ln in enumerate(lines):
        if ln.strip().startswith("▣"):
            start = i
    return hashlib.sha256(
        "\n".join(ln.strip() for ln in lines[start:]).encode(
            "utf-8", "replace")).hexdigest()


def _opencode_poll_verdict(lines: list[str], now: float,
                           prior) -> tuple[str, str, Optional[dict]]:
    """One poll's liveness: (verdict, fingerprint, record).

    verdict is "running" (interrupt hint present), "idle" (finished
    header, no header at all, or an unchanged bare pane past the
    grace), or "maybe-starting" (bare last header, no hint, first
    sight or changed or grace not yet elapsed — DEFER). record is the
    {"fingerprint", "first_seen"} the caller persists when the verdict
    is maybe-starting, else None. prior is that same record from the
    previous poll (or anything else — a corrupt entry reads as first
    sight, never as idle). Pure: the caller owns persistence.
    """
    fingerprint = _opencode_pane_fingerprint(lines)
    if any("esc interrupt" in ln for ln in lines):
        return "running", fingerprint, None
    last = _last_box_header(lines)
    if last is None or _OPENCODE_DONE.search(last):
        return "idle", fingerprint, None
    first_seen = None
    capped_since = None
    if isinstance(prior, dict):
        seen = prior.get("first_seen")
        if (prior.get("fingerprint") == fingerprint
                and isinstance(seen, (int, float))
                and not isinstance(seen, bool)):
            first_seen = float(seen)
        cap = prior.get("capped_since")
        if isinstance(cap, (int, float)) and not isinstance(cap, bool):
            capped_since = float(cap)
    # Card #1222: the first sighting of maybe-starting is remembered in its own
    # field so FOOTER CHURN cannot reset the hard cap. A bare header that has
    # deferred for _MAYBE_START_MAX_S is aborting or idle, never still booting.
    if capped_since is None:
        capped_since = first_seen if first_seen is not None else now
    if now - capped_since >= _MAYBE_START_MAX_S:
        # Card #1222: past the hard cap the pane is idle, AND the record is KEPT
        # (non-None) so the caller does not drop the anchor. Dropping it would
        # make the very next poll a first sight -> maybe-starting again: the
        # deafness would sawtooth instead of ending.
        return "idle", fingerprint, {
            "fingerprint": fingerprint,
            "first_seen": first_seen if first_seen is not None else now,
            "capped_since": capped_since}
    if first_seen is None:
        return ("maybe-starting", fingerprint,
                {"fingerprint": fingerprint, "first_seen": now,
                 "capped_since": capped_since})
    if now - first_seen >= _MAYBE_START_GRACE_S:
        return "idle", fingerprint, None
    return ("maybe-starting", fingerprint,
            {"fingerprint": fingerprint, "first_seen": first_seen,
             "capped_since": capped_since})


def _opencode_in_progress(target: str, ledger=None, now=None):
    """Deferral verdict for an opencode pane: "running", "maybe-starting",
    or None (idle, or not an opencode pane at all). A deferral here keeps
    wake_outstanding.

    With a ledger (the deliver path) the two-poll grace applies: the
    {"fingerprint", "first_seen"} record lives under the ledger's
    "opencode_maybe_start" key, which persists in ledgers.json across
    polls and restarts. Without one (stateless guards) only the
    interrupt hint judges — the grace needs persisted state.
    """
    lines = _capture_pane_lines(target)
    if not lines or not _is_opencode_pane(lines):
        return None
    if ledger is None:
        return "running" if _opencode_running(lines) else None
    moment = time.time() if now is None else now
    verdict, _fingerprint, record = _opencode_poll_verdict(
        lines, moment, ledger.get("opencode_maybe_start"))
    # Card #1222: keep the record whenever the verdict returns one. maybe-starting
    # carries the grace anchor; the cap-‘idle’ carries the anchor too so the cap
    # stays anchored across polls. running / grace-idle return None and clear it.
    if record is not None:
        ledger["opencode_maybe_start"] = record
    else:
        ledger.pop("opencode_maybe_start", None)
    return verdict if verdict != "idle" else None


def _opencode_turn_finished_target(target: str) -> bool:
    lines = _capture_pane_lines(target)
    if not lines or not _is_opencode_pane(lines):
        return False
    return _opencode_turn_finished(lines)


def _opencode_row_text(line: str) -> str:
    """Text on one ``┃`` row, with a right-aligned footer cut off.

    A long cwd:branch is drawn inside the box, right-aligned, and wraps
    across as many rows as the path needs. The gap before that footer is
    a run of 4 or more spaces. Composer text is the left side of the row.
    Leading spaces stay in place for the split, then the left side is
    stripped. Skipping a fixed number of rows cannot work: the row count
    is the path length over the box width.
    """
    idx = line.find("┃")
    if idx < 0:
        return ""
    return re.split(r" {4,}", line[idx + 1:], maxsplit=1)[0].strip()


def _opencode_input(lines: list[str]) -> Optional[str]:
    """Composer text inside the box, '' when that box is empty, None if no box.

    Walk up from the mode row. Each ``┃`` row contributes only the text
    before its footer gap. The walk stops at the first line that is not a
    ``┃`` row — the top of the box — so a transcript ``┃`` row above the
    box is never composer text.
    """
    mode_at = None
    for i, ln in enumerate(lines):
        if _opencode_mode_row(ln):
            mode_at = i
    if mode_at is None:
        return None
    for ln in reversed(lines[:mode_at]):
        if not ln.strip().startswith("┃"):
            return ""
        text = _opencode_row_text(ln)
        if text:
            return text
    return ""


def _opencode_composer_state(lines: list[str]) -> Optional[str]:
    if any(_opencode_permission_row(ln) for ln in lines):
        return "busy"
    text = _opencode_input(lines)
    if text is None:
        return None
    if not text or text.startswith("Ask anything"):
        return "clear"
    if _only_wake_text(text):
        return "wake"
    return "busy"


def _is_grok_composer_row(lines: list[str], index: int) -> bool:
    """A grok composer starts at a ``│ ❯`` row. Continuation rows that also
    start with ``│`` may sit between it and the ``╰`` footer, which is how
    a wrapped draft is drawn. A cursor diff hunk (``▎``) never counts."""
    row = lines[index].strip()
    if row.startswith("▎") or not (row.startswith("│") and "❯" in row):
        return False
    j = index + 1
    while j < len(lines):
        nxt = lines[j].strip()
        if nxt.startswith("▎"):
            return False
        if nxt.startswith("╰"):
            return True
        if nxt.startswith("│"):
            j += 1
            continue
        return False
    return False


def _is_cursor_composer_row(line: str) -> bool:
    """Any cursor composer row, including a human draft. The empty one
    reads ``→ Add a follow-up``. A ``▎`` hunk never counts."""
    row = line.strip()
    return row.startswith("→") and not row.startswith("▎")


#: A named Claude Code session writes its name into the composer's UPPER rule:
#: ``──── <name> ─`` (measured on a named Windows/psmux session 2026-11-29).
#: The label is one run of text with no ``─`` in it, between a long rule run
#: and a closing ``─``.
_MUSE_LABELED_RULE = re.compile(r"^─{8,} [^─\s](?:[^─]*[^─\s])? ─+$")


def _is_muse_rule(line: str) -> bool:
    """A muse composer rule is a run of ``─``, measured on 1.4.1, or that run
    carrying a session-name label (a named Claude Code session). Without the
    labeled form, a named session's composer box is not recognised. The gate
    then falls back to the last-marker rule, which reads a ``› Message from``
    transcript row as the composer, and defers every tmux wake as busy."""
    s = line.strip()
    if len(s) >= 8 and "─" in s and set(s) <= {"─"}:
        return True
    return bool(_MUSE_LABELED_RULE.match(s))


def _is_muse_status(line: str) -> bool:
    """A status row under the lower rule.

    Measured muse-spark is ``model · effort · path · YOLO``. An echo
    provider is ``echo · ~/x · YOLO``. The anchor is two or more `` · ``
    separators, not the model name. A model switch must not blind the sink.
    """
    return line.count(" · ") >= 2


def _is_muse_composer_row(lines: list[str], index: int) -> bool:
    """The live muse composer is a ``❯`` row between two rules, with the
    model status under the lower rule. A transcript ``❯`` above that box
    has no rule on both sides, so it is history."""
    row = lines[index].strip()
    if not row.startswith("❯"):
        return False
    if index == 0 or index + 1 >= len(lines):
        return False
    if not (_is_muse_rule(lines[index - 1]) and _is_muse_rule(lines[index + 1])):
        return False
    return any(_is_muse_status(ln) for ln in lines[index + 2:index + 6])


def _bottom_tui(lines: list[str]) -> "str | None":
    """Who owns the bottom-most composer row in the non-empty tail.

    ``"cursor"``, ``"grok"``, ``"opencode"``, or ``"muse"``. A match above
    that tail is scrollback. The lower composer wins, so a quoted grok box
    or a quoted ``┃ Build ·`` row above the cursor composer does not take
    the pane.
    """
    tail = _nonempty_tail(lines, _CURSOR_COMPOSER_TAIL)
    for i in range(len(tail) - 1, -1, -1):
        if _is_cursor_composer_row(tail[i]):
            return "cursor"
        if _is_grok_composer_row(tail, i):
            return "grok"
        if _is_opencode_composer_row(tail[i]):
            return "opencode"
        if _is_muse_composer_row(tail, i):
            return "muse"
    # A permission dialog is taller than the composer tail. Look further
    # for that one row. A mode row or a cursor/grok composer in the same
    # stretch is a quote, not a reason to take the pane.
    wider = _nonempty_tail(lines, _OPENCODE_PERMISSION_TAIL)
    for i in range(len(wider) - 1, -1, -1):
        if (_is_cursor_composer_row(wider[i]) or _is_grok_composer_row(wider, i)
                or _is_muse_composer_row(wider, i)):
            return None
        if not _is_opencode_composer_row(wider[i]):
            continue
        if _opencode_permission_row(wider[i]):
            return "opencode"
        return None
    return None


def _is_cursor_composer(lines: list[str]) -> bool:
    """The cursor composer ROW, not a quote of its placeholder.

    The row is the bottom-most composer inside the non-empty tail, the
    same row ``_composer_state`` reads. Its stripped text has to start
    with ``→ Add a follow-up``. A mention of that placeholder anywhere
    else in the pane is not the composer.
    """
    return bool(lines) and _bottom_tui(lines) == "cursor"


def _is_grok_pane(lines: list[str]) -> bool:
    """The grok TUI, by the composer row at the bottom of the pane.

    Cursor's footer can read ``Grok 4.7``. That string is not the test.
    A grok composer is a ``│ ❯`` row immediately followed by ``╰``, and
    only when that pair is the bottom-most composer in the non-empty tail.
    A ``│``/``❯`` pair or a ``╰`` / ``always-approve`` pair anywhere else,
    including a cursor diff hunk that starts with ``▎``, is not a grok pane.
    A history ``❯`` without the box bar is not the composer. A usage-limit
    modal drops the box and is recognized by ``_grok_block_reason``.
    """
    return bool(lines) and _bottom_tui(lines) == "grok"


def _grok_box_text(lines: list[str], index: int) -> str:
    """The draft inside a grok box, including ``│`` continuation rows."""
    after = lines[index].split("❯", 1)[1]
    if "│" in after:
        after = after.split("│", 1)[0]
    parts = [after.strip()]
    j = index + 1
    while j < len(lines) and lines[j].strip().startswith("│"):
        body = lines[j].strip()[1:]
        if "│" in body:
            body = body.split("│", 1)[0]
        parts.append(body.strip())
        j += 1
    return " ".join(p for p in parts if p)


def _grok_input(lines: list[str]) -> Optional[str]:
    """Text in the live grok box, '' when empty, None if that box is not
    the bottom composer. Continuation rows count as part of the draft."""
    tail = _nonempty_tail(lines, _CURSOR_COMPOSER_TAIL)
    for i in range(len(tail) - 1, -1, -1):
        if _is_cursor_composer_row(tail[i]) or _is_opencode_composer_row(tail[i]):
            return None
        if _is_grok_composer_row(tail, i):
            return _grok_box_text(tail, i)
    return None


# One grok screen, measured on the live 0.2.51 pane (52 rows). Lines above
# this window are scrollback. A transcript that merely quotes the limit
# strings is not the limit screen.
_GROK_SCREEN_ROWS = 52


def _grok_block_reason(lines: list[str]) -> Optional[str]:
    """A rate or usage limit screen is not an idle composer and not a dead pane.

    Match the screen by where it is drawn, not by a quote anywhere in the
    capture. 1.0.44 draws a ``┃`` modal ``You hit your free usage limit``
    (no Grok footer). 0.2.51 draws a status line that starts ``Retry failed:``
    on the current screen, under the composer. A cursor transcript that
    quotes those sentences, and a grok scrollback that still contains them
    above an idle screen, are not that screen.
    """
    screen = lines[-_GROK_SCREEN_ROWS:]
    # Opencode draws its transcript in ┃ rows, so a quoted sentence there is
    # not the grok modal. The modal identifies itself (Upgrade to SuperGrok)
    # or the pane is already grok.
    modal = "\n".join(ln for ln in screen if "┃" in ln).lower()
    if ("you hit your free usage limit" in modal
            and (_is_grok_pane(screen) or "upgrade to supergrok" in modal)):
        return "grok-usage-limit"
    if not _is_grok_pane(screen):
        return None
    for ln in screen:
        stripped = ln.strip()
        low = stripped.lower()
        if not stripped.startswith("Retry failed:"):
            continue
        if "rate limit" in low:
            return "grok-rate-limit"
        return "grok-retry-failed"
    return None


def _grok_running(lines: list[str]) -> bool:
    """True only while the turn is in progress.

    1.0.41/1.0.44: ``Waiting for response``. 0.2.51: ``Waiting…`` at the
    start of the turn, then a tool row whose footer is ``Ctrl+c:cancel``
    for as long as the turn lasts. ``Worked for`` / ``Thought for`` stay
    on screen after the turn and must not count as running.
    """
    for ln in lines:
        if "Waiting for response" in ln or "Waiting…" in ln or "Waiting..." in ln:
            return True
        if "Ctrl+c:cancel" in ln:
            return True
    return False


def _grok_turn_finished(lines: list[str]) -> bool:
    if _grok_running(lines) or _grok_block_reason(lines):
        return False
    return any(
        "Worked for" in ln or "Thought for" in ln or "Turn cancelled" in ln
        for ln in lines
    )


def _grok_in_progress(target: str) -> bool:
    lines = _capture_pane_lines(target)
    if not lines or not _is_grok_pane(lines):
        return False
    return _grok_running(lines)


def _grok_turn_finished_target(target: str) -> bool:
    lines = _capture_pane_lines(target)
    if not lines or not _is_grok_pane(lines):
        return False
    return _grok_turn_finished(lines)


def _grok_composer_state(lines: list[str]) -> Optional[str]:
    text = _grok_input(lines)
    if text is None:
        return None
    if not text:
        return "clear"
    if _only_wake_text(text):
        return "wake"
    return "busy"


def _is_muse_pane(lines: list[str]) -> bool:
    """Muse 1.4.1: the ``❯`` row between two rules is the bottom composer."""
    return bool(lines) and _bottom_tui(lines) == "muse"


def _muse_input(lines: list[str]) -> Optional[str]:
    """Text after the live ``❯``, '' when that row is empty, None if the
    bottom composer is not muse. A transcript ``❯`` above the rules is not
    this row."""
    tail = _nonempty_tail(lines, _CURSOR_COMPOSER_TAIL)
    for i in range(len(tail) - 1, -1, -1):
        if (_is_cursor_composer_row(tail[i]) or _is_grok_composer_row(tail, i)
                or _is_opencode_composer_row(tail[i])):
            return None
        if _is_muse_composer_row(tail, i):
            return tail[i].strip()[1:].strip()
    return None


def _muse_composer_state(lines: list[str]) -> Optional[str]:
    text = _muse_input(lines)
    if text is None:
        return None
    if not text:
        return "clear"
    if _only_wake_text(text):
        return "wake"
    return "busy"


def _muse_running(lines: list[str]) -> bool:
    """A muse turn in progress. 1.4.1 draws ``esc to interrupt`` on the
    status row above the composer (``Double checking (Ns · esc to interrupt)``).
    The card also names a ``Thinking`` row; either one means a keystroke
    would land in the turn, not the idle composer. The phrase leaves the
    visible screen when the turn ends."""
    if not _is_muse_pane(lines):
        return False
    for ln in lines:
        s = ln.strip()
        if "esc to interrupt" in s or s == "Thinking" or s.startswith("Thinking "):
            return True
    return False


def _wake_prompt_for(lines: Optional[list[str]]) -> str:
    if lines and _copilot_frame(lines) is not None:
        return _COPILOT_WAKE_PROMPT
    if lines and _is_grok_pane(lines):
        return _GROK_WAKE_PROMPT
    if lines and _is_opencode_pane(lines):
        return _OPENCODE_WAKE_PROMPT
    if lines and _is_muse_pane(lines):
        return _MUSE_WAKE_PROMPT
    return _WAKE_PROMPT


def _sink_failure_detail(target: str) -> str:
    """Why a delivery returned False.

    A captured pane with no known composer is an unrecognised TUI. A missing
    pane stays the old 'probably gone' line. Callers print this phrase as
    the failure line.
    """
    lines = _capture_pane_lines(target)
    if lines and _bottom_tui(lines) is None and _composer_line(lines) is None:
        return "unrecognised TUI"
    return "the sink is probably gone (session restart / renamed target)"


def _copilot_frame(
    lines: list[str],
) -> Optional[tuple[Optional[str], Optional[bool]]]:
    """Read Copilot's bottom input block, not transcript quotes (#386).

    Both measured 1.0.94 layouts put the AIC summary immediately above
    the input: ``--no-color`` uses rules and ``❯``; color uses a ``┃``
    box. An identified but incomplete block stays unknown.
    """
    tail = _nonempty_tail(lines, 12)
    summary = next(
        (i for i in range(len(tail) - 1, -1, -1)
         if re.search(r"Plan: .* · Session: .* AIC\b", tail[i])),
        None,
    )
    if summary is None:
        return None
    block = [ln.strip() for ln in tail[summary + 1:]]
    if not block:
        return (None, None)
    text = None
    running = None
    if block[0].startswith("╻▄"):
        bottom = next(
            (i for i, ln in enumerate(block) if ln.startswith("╹▀")), None,
        )
        if bottom is not None and bottom + 1 < len(block) - 1:
            return None  # This block is history above another composer.
        if bottom is not None and bottom + 1 == len(block) - 1:
            footer = block[-1]
            rows = block[1:bottom]
            if rows and all(ln.startswith("┃") for ln in rows):
                text = "\n".join(ln[1:].strip() for ln in rows).strip()
                if "esc interrupt" in footer:
                    running = True
                elif "Interactive ·" in footer or "· autopilot ·" in footer:
                    running = False
    elif _is_muse_rule(block[0]):
        bottom = next(
            (i for i in range(1, len(block))
             if _is_muse_rule(block[i])), None,
        )
        if bottom is not None and bottom + 1 < len(block) - 1:
            return None
        if bottom is not None and bottom + 1 == len(block) - 1:
            rows = block[1:bottom]
            if rows and rows[0].startswith("❯"):
                text = "\n".join([rows[0][1:].strip(), *rows[1:]]).strip()
                footer = block[-1]
                if "esc interrupt" in footer:
                    running = True
                elif "Interactive ·" in footer or "· autopilot ·" in footer:
                    running = False
    else:
        return None
    if text is None or running is None:
        return (None, None)
    composer = "clear" if not text else "wake" if _only_wake_text(text) else "busy"
    return (composer, running)


def _agent_running(target: str) -> Optional[bool]:
    """True while a keystroke would miss the idle composer.

    Cursor: the composer row carries 'ctrl+c to stop' (measured live on
    cursor-lin 2026-08-24). A keystroke into that TUI lands in the
    follow-up queue, and the queue is input-gated (measured live
    2026-08-26, twice: queued wakes fired only when the human next typed).
    Opencode: ``esc interrupt`` alone. A finished ``· <n>s`` header is
    idle, and so is a duration-less header with no interrupt hint
    (card #989: aborted turns never grow either). None =
    pane or composer unreadable; callers treat unknown as NOT-running
    (the composer state was already established by then — this guard
    only vets the timing).
    """
    lines = _capture_pane_lines(target)
    if lines is None:
        return None
    copilot = _copilot_frame(lines)
    if copilot is not None:
        return copilot[1]
    if _is_opencode_pane(lines):
        return _opencode_running(lines)
    if _is_grok_pane(lines):
        return _grok_running(lines)
    if _is_muse_pane(lines):
        return _muse_running(lines)
    tail = _nonempty_tail(lines, _CURSOR_COMPOSER_TAIL)
    composer = _composer_line(tail)
    if composer is None or not composer.startswith("→"):
        return None
    if _CURSOR_RUN_HINT in composer:
        return True
    # The spinner is the non-empty row directly above the Tip/composer
    # block: the Tip row when it is present, otherwise the composer.
    # No other row in the tail can make the pane read as running.
    idx = None
    for i in range(len(tail) - 1, -1, -1):
        if _is_cursor_composer_row(tail[i]):
            idx = i
            break
    if idx is None or idx == 0:
        return False
    anchor = idx - 1
    if tail[anchor].strip().startswith("Tip:"):
        if anchor == 0:
            return False
        anchor -= 1
    return bool(_CURSOR_SPINNER_ROW.match(tail[anchor].strip()))


def _composer_state(target: str) -> Optional[str]:
    """What the pane's composer LINE holds, four-way (the politeness gate):

      "clear" — a composer prompt observed EMPTY (bare marker, or cursor's
                placeholder). Safe to inject.
      "wake"  — the composer holds ONLY wake text (one wake, or the pre-fix
                stacked concatenation 'check meshcheck mesh'). Safe to
                nudge with ONE Enter; injecting more text would stack.
      "busy"  — the composer holds anything else: a human mid-write, or
                human text merged into our wake. Neither inject nor Enter.
      None    — pane unreadable or no composer line recognized. UNKNOWN,
                and unknown fails closed: we never type blind into a pane.

    The composer line comes from _composer_line (last marker line in the
    capture — cursor renders chrome BELOW the composer, so no fixed tail
    window can find it).
    """
    lines = _capture_pane_lines(target)
    if lines is None:
        return None
    copilot = _copilot_frame(lines)
    if copilot is not None:
        return copilot[0]
    if _is_opencode_pane(lines):
        return _opencode_composer_state(lines)
    if _is_grok_pane(lines):
        return _grok_composer_state(lines)
    if _is_muse_pane(lines):
        return _muse_composer_state(lines)
    composer = _composer_line(lines)
    if composer is not None and composer.startswith("→"):
        # A cursor marker above the bottom tail is a quoted row. The
        # composer itself is off-screen, so this pane is not readable.
        composer = _composer_line(_nonempty_tail(lines, _CURSOR_COMPOSER_TAIL))
        if composer is None or not composer.startswith("→"):
            return None
    if composer is None:
        return None
    content = composer[1:].strip()
    # cursor right-aligns run-state hints ('ctrl+c to stop') on the composer
    # ROW while the agent runs; _is_empty_placeholder allows exactly that
    # suffix. Any other text after a placeholder is a human's line (#1869).
    if not content or _is_empty_placeholder(content):
        return "clear"
    # A human who types exactly 'check mesh' by hand is indistinguishable
    # from our own unsubmitted wake — and submitting it runs the same
    # command, so the collision is harmless in that direction only.
    if _only_wake_text(content):
        return "wake"
    return "busy"


def _pane_in_mode(target: str) -> bool:
    """True if the pane is in a tmux MODE (copy-mode / view-mode), card #1034.

    In copy-mode the TUI receives nothing: a keystroke is a copy-mode command,
    the captured screen still reads idle (it shows the scrolled view), and the
    monitor would mark the DM delivered while the cell never woke -- "delivered
    is not submitted" with a new cause. Ask tmux, not the screen:
    #{pane_in_mode} is 1 in a mode. Unknown (tmux cannot answer) reads as NOT in
    mode, matching the pre-fix behaviour; the composer gate already fails closed
    on an unreadable pane.
    """
    try:
        r = proc_limit.call(subprocess.run, 
            ["tmux", "display-message", "-p", "-t", target, "#{pane_in_mode}"],
            capture_output=True, timeout=5,
            text=True, encoding="utf-8", errors="replace",
         role="command", site="mesh.4958")
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and (r.stdout or "").strip() == "1"


def _tmux_session_created(target: str) -> Optional[float]:
    """Epoch seconds the target's tmux SESSION was created, or None.

    The re-anchor anchor (#611): `wake_outstanding` persists in the ledger,
    but the wake it describes lives in a PANE. A respawned session inherits
    the flag and presents a clear composer that reads exactly like "wake
    submitted, awaiting drain" — so the flag must be re-anchored to the
    session it was injected into before it can suppress a re-injection.
    None = unknown, and unknown keeps the current behaviour (no re-inject):
    the composer was observed clear, so the only risk of re-injecting blind
    here is a stacked wake, but a tmux that cannot answer display-message
    while answering capture-pane is a state we decline to act on, not one
    we improvise around.
    """
    try:
        r = proc_limit.call(subprocess.run, 
            ["tmux", "display-message", "-p", "-t", target, "#{session_created}"],
            capture_output=True, timeout=5,
            text=True, encoding="utf-8", errors="replace",
         role="command", site="mesh.4983")
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    try:
        return float((r.stdout or "").strip())
    except ValueError:
        return None


def _tmux_enter(target: str) -> bool:
    """One bare Enter — the drain-edge gate's nudge for a wake that is
    OBSERVED still sitting in the composer. Never text, never blind."""
    try:
        proc_limit.call(subprocess.run, 
            ["tmux", "send-keys", "-t", target, "Enter"],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
         timeout=proc_limit.COMMAND_S, role="command", site="mesh.5002")
        return True
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False


def _tmux_wake(target: str, *, opencode_only: bool = False) -> Optional[bool]:
    """Inject the wake prompt and confirm it SUBMITTED (#533).

    Was: Codex's blind double-Enter, on the assumption that a second Enter in
    a single-submit composer is a no-op. FALSIFIED on cursor's Linux TUI —
    the Enters race the composer, the prompt never submits, and the next wake
    CONCATENATES onto it: 'check meshcheck meshcheck mesh' arrived as ONE
    prompt on cursor-lin, 2026-08-24, three times in a row.

    Now: inject, settle, then Enter-and-verify in a bounded loop — re-Enter
    only while the composer is OBSERVED holding wake text alone. Codex's
    second Enter falls out naturally (it fires only when the first did not
    submit). Three outcomes: True on an observed-clear composer (submitted);
    None when the human ADOPTED the composer mid-settle (wake text merged
    with their typing — another Enter would submit their line, so the loop
    stops, and the sink DEFERS: the cursor must not advance on a wake that
    never submitted as ours — gpt-ops, #312 round 5); False when the pane
    could not be verified (the wake stays owed). An UNREADABLE pane (capture
    failure) fails closed — no unverified retries, no claimed success; the
    wake stays owed and the ledger retries the whole wake later.
    """
    try:
        seen = _capture_pane_lines(target)
        inject = True
        if opencode_only:
            if not seen or not _is_opencode_pane(seen) or _opencode_running(seen):
                return None
            composer = _opencode_composer_state(seen)
            if composer not in ("clear", "wake"):
                return None
            inject = composer == "clear"
            prompt = _OPENCODE_WAKE_PROMPT
        else:
            prompt = _wake_prompt_for(seen)
        # Opencode keeps the short bound the settle loop was written around.
        # Every other pane gets the command bound.
        limit = 5 if opencode_only else proc_limit.COMMAND_S
        if inject:
            proc_limit.call(subprocess.run, 
                ["tmux", "send-keys", "-t", target, "-l", prompt],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace",
             timeout=limit, role="command", site="mesh.send-keys")
        time.sleep(_WAKE_SETTLE_S)
        for _ in range(_WAKE_SUBMIT_ATTEMPTS):
            proc_limit.call(subprocess.run, 
                ["tmux", "send-keys", "-t", target, "Enter"],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace",
             timeout=limit, role="command", site="mesh.send-enter")
            time.sleep(_WAKE_SETTLE_S)
            state = _composer_state(target)
            if state is None:
                print(
                    "[monitor] tmux wake unverifiable (capture failed); "
                    "failing closed — wake stays owed",
                    file=sys.stderr,
                    flush=True,
                )
                return False
            if state == "clear":
                return True
            if state == "busy":
                # The human typed into the wake mid-settle (gpt-ops, #312
                # round 5): the wake text never submitted as ours, so this
                # must NOT acknowledge delivery — return None and let the
                # sink DEFER, keeping the cursor back so a later poll
                # retries the wake when the composer clears.
                return None
            # "wake" while a turn is already on screen: another Enter stacks
            # a follow-up. Defer; the sink does not advance.
            if _agent_running(target):
                return None
            # "wake": still sitting unsubmitted — loop another Enter.
        print(
            f"[monitor] tmux wake still unsubmitted after "
            f"{_WAKE_SUBMIT_ATTEMPTS} Enters; wake stays owed",
            file=sys.stderr,
            flush=True,
        )
        return False
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        print(
            f"[monitor] tmux wake failed; pane may hold an unsubmitted wake: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return False


def _tmux_notify(target: str, dm_count: int) -> bool:
    """Show a transient tmux notice without sending any pane keystrokes."""
    plural = "s" if dm_count != 1 else ""
    try:
        proc_limit.call(subprocess.run, 
            ["tmux", "display-message", "-t", target,
             f"mesh: {dm_count} new DM{plural}; inbox pending"],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
         timeout=proc_limit.COMMAND_S, role="command", site="mesh.5110")
        return True
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        print(f"[monitor] tmux notification failed: {exc}", file=sys.stderr, flush=True)
        return False


def _select_next_poll_seconds(state: MonitorState) -> int:
    if state.disconnect_since is not None:
        if time.time() - state.disconnect_since > _BACKOFF_5XX_THRESHOLD_SECONDS:
            return _BACKOFF_5XX_SECONDS
    if state.consecutive_empty >= _BACKOFF_EMPTY_THRESHOLD:
        return _BACKOFF_EMPTY_SECONDS
    return state.poll_s


def _wake_policy_admits(policy, msg: dict, self_name: str) -> bool:
    """#194 — does THIS cell's own wake_policy admit this channel post?

    `muted` is handled by the caller (it skips the fetch entirely). Here:
      · mentions_only -> only posts that name this cell
      · severity_only -> only a row whose stored `priority` is `high` (#777 / #80)
      · all / anything else / None -> admit

    Severity is ONE stored value, written by the gateway `_fan_out` and
    echoed by GET /messages. This reader does not re-infer from content
    or from a request-only `severity` tag — those two producers disagreed
    by construction on a tag-only-severe post.

    >>> FAIL OPEN, DELIBERATELY (unknown policy). <<< An unknown policy
    value, or a gateway that does not send one at all, admits the post.
    Failing CLOSED would drop channel posts silently — which is card
    #125's ORIGINAL DEFECT, not a safe default. `severity_only` is a
    named filter: missing/`normal` priority is not high, so it does not
    admit. The two inert cases are announced by the caller
    (`_poll_channel_subscriptions_inner`) so they cannot pass for
    enforcement: wake_policy absent from GET /channels, and
    severity_only against a GET /messages that sends no `priority` key
    (gateway predates #173).
    """
    if policy == "severity_only":
        return (msg.get("priority") or "").strip().lower() == "high"
    if policy != "mentions_only":
        return True
    raw = msg.get("mentions")
    # The gateway stores mentions as a JSON STRING ('[]'), not a list. Parse
    # defensively: a malformed value must not decide "not mentioned" and swallow
    # the post — on any doubt, admit it and let the reader judge.
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return True
    if not isinstance(raw, (list, tuple)):
        return True
    return self_name in raw


def _poll_channel_subscriptions(state: MonitorState) -> None:
    """#125 option c: discover this peer's channel memberships and poll each
    for new posts, using the existing member-gated GET /messages?channel=.
    Additive only -- any failure here must never affect the DM poll above.

    >>> THAT LAST SENTENCE IS A GUARANTEE, SO IT IS ENFORCED HERE RATHER THAN
    ASSUMED. <<< The non-200 branches below cover the HTTP failures this code
    anticipated; they do not cover the ones it did not. A raised exception --
    a channel record with no "name", a non-numeric message id, a disk error in
    _write_cursor_atomic, a socket fault inside _http_get_json -- propagates
    out of the caller's tick, and the caller invokes this on EVERY poll right
    after _monitor_deliver. So a single persistently-malformed channel record
    would not merely skip channels once: it would kill DM delivery on every
    subsequent tick, silently and forever. Channels are a convenience; DM
    delivery is the product's promise, and the convenience must never be able
    to take the promise down with it.
    """
    try:
        _poll_channel_subscriptions_inner(state)
    except Exception as e:  # noqa: BLE001 -- deliberately broad, see docstring
        # Loud but non-fatal: a swallowed failure that nobody can see is how a
        # feature ends up "working" for weeks while delivering nothing (#125's
        # own defect). The DM poll continues; the operator learns.
        print(f"{state.log_prefix} channel poll failed (DM delivery unaffected): "
              f"{type(e).__name__}: {e}", file=sys.stderr, flush=True)


def _poll_channel_subscriptions_inner(state: MonitorState) -> None:
    """The channel poll proper. Never call directly -- go through
    _poll_channel_subscriptions, which owns the never-break-DMs guarantee."""
    # Track existing message IDs to avoid duplicates if this is called multiple times
    existing_ids = {int(m.get("id", 0)) for m in state.pending_channel_posts}

    url = f"{state.gateway}/channels?{urllib.parse.urlencode({'peer': state.self_name})}"
    status, body = _http_get_json(url, state.token)
    if status != 200:
        return  # fail silent for channels specifically -- DM delivery is the guarantee
    members = [c for c in body.get("channels", []) if c.get("is_member")]
    subscribed = [c["name"] for c in members]
    # #194: the caller's OWN wake_policy per channel. C1 added this to
    # GET /channels?peer=; a gateway that predates it omits the key entirely.
    policies = {c["name"]: c.get("wake_policy") for c in members}
    if subscribed and all(policies[n] is None for n in subscribed):
        # >>> AN UNENFORCEABLE POLICY MUST NOT LOOK ENFORCED (#184c). <<< If the
        # gateway never sends wake_policy, this filter is INERT — every post
        # surfaces regardless of what the cell asked for. That is precisely the
        # shape that convinced 17 cells they had subscribed to something, so it
        # is stated out loud rather than left to look like filtering.
        print(f"{state.log_prefix} wake_policy absent from GET /channels — "
              f"channel filtering INERT, surfacing all posts (gateway predates #125 C1)",
              file=sys.stderr, flush=True)

    priority_inert_announced = False
    for channel in subscribed:
        policy = policies.get(channel)
        if policy == "muted":
            continue  # asked for silence; honour it before spending a fetch
        last_id = int(state.channel_cursors.get(channel, 0))
        params = {"channel": channel, "limit": "50"}
        curl = f"{state.gateway}/messages?{urllib.parse.urlencode(params)}"
        cstatus, cbody = _http_get_json(curl, state.token)
        if cstatus != 200:
            continue
        fetched = cbody.get("messages", [])
        # Mixed-version: a live gateway predating #173 accepts no
        # severity_only join, but a rollback / partial deploy can leave
        # a holder against a GET that sends no `priority` key. Then
        # every post is silently dropped. Announce once per poll so
        # that silence cannot pass for enforcement (#777 / #80).
        if (policy == "severity_only" and fetched
                and not any("priority" in m for m in fetched)
                and not priority_inert_announced):
            print(f"{state.log_prefix} priority absent from GET /messages — "
                  f"severity_only filter INERT (gateway predates #173)",
                  file=sys.stderr, flush=True)
            priority_inert_announced = True
        new_posts = [
            m for m in fetched
            if int(m.get("id", 0)) > last_id and m.get("from_node") != state.self_name
            and int(m.get("id", 0)) not in existing_ids
            and _wake_policy_admits(policy, m, state.self_name)
        ]
        if new_posts:
            new_posts.sort(key=lambda m: int(m["id"]))
            state.channel_cursors[channel] = int(new_posts[-1]["id"])
            state.pending_channel_posts.extend(new_posts)
            existing_ids.update(int(m.get("id", 0)) for m in new_posts)

    if subscribed:
        # Persist channel polling state to disk so separate `monitor status` can read it
        state.cursor["pending_channel_posts"] = state.pending_channel_posts
        _write_cursor_atomic(state.cursor_path, dict(state.cursor))


_DELIVERY_FAILURE_ALERT_S = 15 * 60.0


def _delivery_failure_alert_target(self_name: str) -> Optional[str]:
    """Resolve who receives a 15-minute DELIVERY FAILED streak DM."""
    from swarph_cli import escalation

    target = escalation.target()
    if target is None:
        escalation.say_none("swarph-monitor", "delivery-failure alert target")
        return None
    if self_name == target:
        alt = escalation.alternate()
        if alt is None:
            escalation.say_none(
                "swarph-monitor",
                "delivery-failure alert alternate",
                escalation.ENV_ALTERNATE,
                escalation.KEY_ALTERNATE,
            )
            return None
        return alt
    return target


def _send_delivery_failure_alert(
    state: MonitorState,
    sink: Sink,
    failures: int,
    first_failure_at: float,
    detail: str,
) -> bool:
    """Send ONE DM reporting a >=15m consecutive DELIVERY FAILED streak."""
    gateway = getattr(state, "gateway", None)
    token = getattr(state, "token", None)
    self_name = getattr(state, "self_name", None)
    if not gateway or not token or not self_name:
        return False
    to_peer = _delivery_failure_alert_target(self_name)
    if to_peer is None:
        return False
    first_iso = datetime.fromtimestamp(first_failure_at, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    content = (
        f"DELIVERY FAILED streak (>=15m): cell={self_name} sink={sink.name} "
        f"failures={failures} first_failure_at={first_iso} ({detail})"
    )
    log_prefix = getattr(state, "log_prefix", "[monitor]")
    try:
        status, _body = _post_json(
            f"{gateway.rstrip('/')}/messages",
            {"from_node": self_name, "to_node": to_peer, "kind": "fyi", "content": content},
            token,
        )
    except (GatewayNotConfigured, OSError, ValueError, RuntimeError) as exc:
        print(
            f"{log_prefix} delivery-failure alert failed for {sink.name}: {exc}",
            file=sys.stderr, flush=True,
        )
        return False
    if 200 <= status < 300:
        print(
            f"{log_prefix} delivery-failure alert sent to {to_peer} for {sink.name} "
            f"({failures} consecutive since {first_iso})",
            flush=True,
        )
        return True
    print(
        f"{log_prefix} delivery-failure alert failed (status={status}) for {sink.name}",
        file=sys.stderr, flush=True,
    )
    return False


def _alert_channel_deaf(state: MonitorState) -> None:
    """Alert from the monitor that already polls as this cell, even off-host."""
    from swarph_cli.channel import channel_reason, read_channel_heartbeat
    from swarph_cli import escalation

    health = read_channel_heartbeat(state.state_dir)
    if not health or not health.get("status"):
        return  # A missing, stale or torn heartbeat isn't recovery.
    path = state.state_dir / "channel_deaf_alert.json"
    if health["status"] != "DEAF":
        path.unlink(missing_ok=True)
        return
    target = escalation.target()
    if not target:
        escalation.say_none("swarph-monitor", "channel DEAF alert target")
        return
    if target == state.self_name:
        target = escalation.alternate()
        if not target or target == state.self_name:
            escalation.say_none("swarph-monitor", "channel DEAF alert alternate",
                                escalation.ENV_ALTERNATE, escalation.KEY_ALTERNATE)
            return
    reason = channel_reason(health.get("reason"), "channel rejected")
    try:
        alerts = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        alerts = {}
    if not isinstance(alerts, dict):
        raise ValueError("invalid channel DEAF alert state")
    if reason in alerts:
        return
    # Reserve before POST: a lost response must not send a second DM.
    alerts[reason] = True
    _write_cursor_atomic(path, alerts)
    try:
        status, _ = _post_json(f"{state.gateway}/messages", {
            "from_node": state.self_name, "to_node": target, "kind": "fyi",
            "content": f"channel DEAF on {state.self_name}: {reason}",
        }, state.token)
    except (OSError, ValueError, RuntimeError):
        status = 0
    if 200 <= status < 300:
        return
    if status in (400, 401, 403, 404, 413, 422, 429):
        alerts.pop(reason)
        _write_cursor_atomic(path, alerts)
        action = "rejected; will retry"
    else:
        action = "delivery uncertain; will not retry a possibly delivered alert"
    print(f"{state.log_prefix} channel DEAF alert {action} (HTTP {status})", file=sys.stderr)


def _record_delivery_success(led: dict, now: float) -> None:
    led["last_delivery_at"] = now
    led["consecutive_failures"] = 0
    led["first_failure_at"] = None
    led["failure_alert_sent"] = False


def _record_delivery_failure(
    state: MonitorState,
    sink: Sink,
    led: dict,
    now: float,
    observed: int,
    detail: str,
) -> None:
    failures = int(led.get("consecutive_failures", 0) or 0) + 1
    led["consecutive_failures"] = failures
    first = led.get("first_failure_at")
    if not isinstance(first, (int, float)) or isinstance(first, bool) or first < 0:
        first = float(now)
        led["first_failure_at"] = first
    print(
        f"{state.log_prefix} DELIVERY FAILED to {sink.name} "
        f"({led['consecutive_failures']} consecutive) -- DMs up to "
        f"id {observed} were still observed and archived; {detail}",
        file=sys.stderr, flush=True,
    )
    if not led.get("failure_alert_sent") and (now - float(first)) >= _DELIVERY_FAILURE_ALERT_S:
        if _send_delivery_failure_alert(state, sink, failures, float(first), detail):
            led["failure_alert_sent"] = True


def _persist_monitor_ledgers(state: "MonitorState") -> None:
    """Write live sinks from memory. Every other ledger stays as it was read."""
    live = {s.name for s in state.sinks}
    disk = {}
    preserved = getattr(state, "preserved_ledgers", {}) or {}
    for name, led in state.ledgers.items():
        if name not in live and name in preserved:
            disk[name] = preserved[name]
        else:
            disk[name] = led
    for name, led in preserved.items():
        disk.setdefault(name, led)
    _write_ledgers_atomic(state.ledgers_path, disk)
    if live:
        for name in live:
            if name in state.ledgers and isinstance(state.ledgers[name], dict):
                preserved[name] = state.ledgers[name]


def _codex_before_deliver(state: "MonitorState") -> None:
    """While running: rebind a new pin, or hold an unusable Codex cursor."""
    codex = _codex_sinks(state.sinks)
    if len(codex) != 1:
        return
    sink = codex[0]
    state.codex_hold_unusable = None
    state.codex_pin_missing = False
    accepted = set(getattr(state, "codex_accepted_unusable", ()) or ())
    _, bad = _codex_floor(state.ledgers)
    bad = [name for name in bad if name not in accepted]
    if bad:
        state.codex_hold_unusable = bad
        return
    if sink.thread != "@pin":
        return
    from swarph_cli.codex_pin import resolve
    try:
        session = resolve(state.self_name)
    except (OSError, ValueError) as exc:
        state.codex_pin_missing = True
        state.codex_pin_missing_detail = str(exc)
        return
    # A valid pin ends the outage. The next outage must alert again.
    state.codex_pin_failures = 0
    state.codex_pin_first_failure_at = None
    state.codex_pin_alerted = False
    led = state.ledgers.get(sink.name)
    if not isinstance(led, dict):
        return
    if led.get("bound_session") == session:
        return
    old = led.get("bound_session")
    floor, _ = _codex_floor(state.ledgers)
    have = _usable_codex_cursor(led)
    target = 0 if have is None else have
    if floor is not None and floor > target:
        target = floor
    if have is not None and target < have:
        target = have
    led["bound_session"] = session
    if have is None or target != have:
        led["last_delivered_id"] = target
    print(
        f"swarph monitor: codex:@pin rebind {old} -> {session} at {target}",
        file=sys.stderr,
    )
    state.codex_unread_arm = True
    state.codex_unread_stopped = False
    state.codex_unread_attempts = 0
    _persist_monitor_ledgers(state)


def _codex_unread_check(state: "MonitorState") -> None:
    """One summary-only unread check. It never writes a cursor."""
    if getattr(state, "codex_hold_unusable", None):
        return
    if not getattr(state, "codex_unread_arm", False):
        return
    if getattr(state, "codex_unread_stopped", False):
        return
    codex = _codex_sinks(state.sinks)
    if len(codex) != 1:
        return
    sink = codex[0]
    from swarph_cli.commands.watchdog import _gateway_unread_count
    try:
        count = _gateway_unread_count(state.gateway, state.self_name, state.token)
    except (OSError, ValueError):
        count = None
    if count is None or (isinstance(count, int) and count > 0):
        if count is not None and count > 0:
            thread = sink.thread
            if thread == "@pin":
                from swarph_cli.codex_pin import resolve
                try:
                    thread = resolve(state.self_name)
                except (OSError, ValueError):
                    count = None
            if isinstance(count, int) and count > 0:
                text = (
                    f"You have {count} unread mesh DM(s). "
                    "Read each and act per your standing instructions."
                )
                ok, _reason = _codex_send(thread, text)
                if ok:
                    state.codex_unread_arm = False
                    return
                count = None
        if count is None:
            state.codex_unread_attempts = int(getattr(state, "codex_unread_attempts", 0)) + 1
            if state.codex_unread_attempts >= 3:
                print(
                    "swarph monitor: codex unread check stopped after 3 attempts",
                    file=sys.stderr,
                )
                state.codex_unread_arm = False
                state.codex_unread_stopped = True
            return
    state.codex_unread_arm = False


def _monitor_deliver(state: MonitorState) -> None:
    """Best-effort delivery to every PUSH sink whose ledger lags the cursor.

    NEVER touches the observation cursor. A failed delivery (dead pane) and a
    deferred one (idle guard) both leave the ledger where it was, so the next
    iteration retries — re-selection is not the retry mechanism, the ledger is.
    That distinction is load-bearing: the gateway only returns the last 50
    messages, so a long-throttled delivery whose message rolled out of the window
    would otherwise be lost outright.
    """
    observed = int(state.observed.get("last_msg_id", 0))
    now = time.time()
    changed = False
    live_unread = None
    drained_cleared = False
    _codex_before_deliver(state)

    for sink in state.sinks:
        if not sink.keeps_ledger:
            continue
        held = getattr(state, "codex_hold_unusable", None)
        if held and isinstance(sink, CodexSink):
            if not getattr(state, "codex_unusable_alerted", False):
                print(
                    "swarph monitor: codex delivery stopped; unusable ledger "
                    + ", ".join(held),
                    file=sys.stderr,
                )
                state.codex_unusable_alerted = True
            continue
        if getattr(state, "codex_pin_missing", False) and isinstance(sink, CodexSink):
            # R1 while running: alert from state-local accounting. Do not
            # read or write this sink's ledger, and do not clear a standing wake.
            scratch = {
                "consecutive_failures": int(getattr(state, "codex_pin_failures", 0)),
                "first_failure_at": getattr(state, "codex_pin_first_failure_at", None),
                "failure_alert_sent": bool(getattr(state, "codex_pin_alerted", False)),
            }
            detail = getattr(state, "codex_pin_missing_detail", None) or "no codex pin"
            _record_delivery_failure(state, sink, scratch, now, observed, detail)
            state.codex_pin_failures = scratch.get("consecutive_failures", 0)
            state.codex_pin_first_failure_at = scratch.get("first_failure_at")
            state.codex_pin_alerted = bool(scratch.get("failure_alert_sent"))
            continue
        led = state.ledger(sink.name)
        if sink.is_push:
            # #620: observe the drain WHEN IT HAPPENS, not on the next owed
            # delivery. The in-deliver() re-arm only runs when a new DM
            # exists — and by then the inbox has re-filled, so unread == 0
            # is never seen and the fired wake's flag stands as a zombie
            # (measured live 2026-08-26 10:18-10:26Z: wake fired 10:18,
            # inbox drained 10:18:30, DM 29193 arrived 10:22 to unread >= 1
            # -> standing-wake path -> delivered with ZERO keystrokes).
            # Per-poll, the drain is caught within one interval and the next
            # DM earns a wake of its own. unread == None (gateway error)
            # reads as NOT-drained — never re-arm on an unreadable signal.
            # Card #1452 rework 3 (note 89855 route B): this branch used to
            # read the count only while wake_outstanding stood. A running
            # plain-tmux turn clears that flag (#620), so a drain inside the
            # turn was invisible and the stall row stayed open until the
            # turn ended — and the turn's end then woke on mail already
            # read. Read while a wake stands OR while an alert stands
            # (caught-up marker set, or deferred ticks at or above
            # _STALL_FIRST). No read otherwise.
            unread = None
            from swarph_cli import stall_alert
            ticks = int(led.get("deferred_ticks", 0) or 0)
            alert_stands = (
                int(led.get("standing_refresh_alerted_id", 0) or 0) != 0
                or ticks >= stall_alert._STALL_FIRST)
            if led.get("wake_outstanding") or alert_stands:
                from swarph_cli.commands.watchdog import _gateway_unread_count
                unread = _gateway_unread_count(state.gateway, state.self_name,
                                               state.token)
                live_unread = unread
                if unread == 0:
                    led["wake_outstanding"] = False
                    # Card #1452 rework 1 (item 5): an observed drain to 0
                    # ADVANCES the ledger to the observed cursor with NO
                    # send — a healthy drain costs no spurious wake. Only a
                    # real send moves delivery evidence otherwise. The
                    # backoff and the caught-up refresh count reset here.
                    have = led.get("last_delivered_id")
                    # Never lower. A standing-wake drain used to assign the
                    # observed id even when it was below the committed cursor.
                    # A removed pin is not a healthy drain either: moving the
                    # cursor here would skip the DM without a delivery.
                    pin_missing = (
                        getattr(state, "codex_pin_missing", False)
                        and isinstance(sink, CodexSink)
                    )
                    if (not pin_missing and not isinstance(have, bool)
                            and isinstance(have, int) and have < observed):
                        led["last_delivered_id"] = observed
                    # Card #1452 rework 2 (note 89818 item 2): a drain closes
                    # the stall row. The bound alert leaves deferred_ticks at
                    # 0, and the tick alert leaves them high, so neither the
                    # next delivery nor this branch used to close it. When
                    # either alert stands, zero the ticks and close the row.
                    led["wake_backoff_k"] = 0
                    led["standing_refresh_count"] = 0
                    led["standing_refresh_alerted_id"] = 0
                    if alert_stands:
                        led["deferred_ticks"] = 0
                        if stall_alert.clear_stall_alert(
                            state.gateway, state.token, state.self_name):
                            drained_cleared = True
                    changed = True
            delivered = int(led["last_delivered_id"])
            if delivered >= observed:
                # Card #1452 rework 1 (item 2): a standing wake is evaluated
                # on EVERY poll, also when nothing is newly owed — the
                # lost-wake case (one unread DM, no later DM) otherwise
                # never refreshed, and its drain progress was discarded.
                # The engine runs the shared verdict itself (recording any
                # nonzero drain progress in the ledger) and calls deliver()
                # only when a refresh send is actually due, so a hold poll
                # costs no sink read (e.g. no tmux pane capture).
                if not led.get("wake_outstanding"):
                    continue      # this sink owes nothing, no wake stands
                if unread is None:
                    continue      # unreadable: the flag stands, no send
                verdict = _standing_wake_verdict(led, unread)
                if verdict == "progress":
                    changed = True  # persist the re-anchored progress clock
                    continue
                if verdict != "expired":
                    continue      # hold: nothing material changed
                refresh_for = int(led.get("standing_refresh_for_id", -1))
                refresh_count = (int(led.get("standing_refresh_count", 0))
                                 if refresh_for == delivered else 0)
                if refresh_count >= STANDING_WAKE_MAX_CAUGHTUP_REFRESHES:
                    # Item 3: at most STANDING_WAKE_MAX_CAUGHTUP_REFRESHES
                    # refreshes for the same delivered id, then stop and
                    # raise the existing stall alert ONCE. A new DM (the
                    # owed path below) resets the count.
                    if int(led.get("standing_refresh_alerted_id", 0)) != delivered:
                        led["standing_refresh_alerted_id"] = delivered
                        from swarph_cli import login_alarm, stall_alert
                        note = login_alarm.active_stall_note(state, sink=sink, now=now)
                        pending_n = unread if isinstance(unread, int) and unread > 0 else 1
                        if note:
                            if stall_alert.send_stall_alert_routed(
                                    state.gateway, state.token, state.self_name,
                                    refresh_count, pending_n, note) is True:
                                login_alarm.mark_note_sent(state, sink, note)
                        else:
                            stall_alert.send_stall_alert(
                                state.gateway, state.token, state.self_name,
                                refresh_count, pending_n)
                        print(f"{state.log_prefix} standing wake for {sink.name} "
                              f"hit the caught-up refresh bound "
                              f"({STANDING_WAKE_MAX_CAUGHTUP_REFRESHES} for id "
                              f"{delivered}) — no further refresh; stall alert raised",
                              flush=True)
                        changed = True
                    continue
                outcome = sink.deliver(state, [], observed)
                if outcome is None and getattr(sink, "uncertain_send", False):
                    # Card #2060 (validate #9466 V1): an UNCERTAIN refresh was a
                    # send attempt (a prompt may have landed), not a deferral.
                    # Count it like a sent one so the bound and the single
                    # stall alert still come; the sink already restarted the
                    # clock and set the flag.
                    led["standing_refresh_count"] = refresh_count + 1
                    led["standing_refresh_for_id"] = delivered
                    print(f"{state.log_prefix} standing wake refresh for {sink.name} "
                          f"UNCERTAIN (refresh {refresh_count + 1}/"
                          f"{STANDING_WAKE_MAX_CAUGHTUP_REFRESHES} for id {delivered})",
                          flush=True)
                    changed = True
                    continue
                if outcome is None:
                    # Card #1452 rework 2 (note 89818 item 1): plain tmux
                    # clears wake_outstanding when a turn is running (#620)
                    # and returns None. Nothing is newly owed, so a cleared
                    # flag would never re-enter this sink and the lost wake
                    # would stay lost. Keep the flag while unread remains.
                    # A deferral is not a refresh: the clock and the count
                    # stay, so the refresh still happens once the turn ends.
                    if isinstance(unread, int) and unread > 0:
                        led["wake_outstanding"] = True
                    changed = True
                    continue
                # True and False both consume one caught-up refresh (note
                # 89818 item 3). A refused send used to leave the clock and
                # the count unmoved, so a dead sink retried every poll and
                # never reached the stall alert. Count it like a sent one.
                # The sink restarts the clock only on success; do it here on
                # failure. The owed path below is unchanged: a failed send
                # there raises no new alert (carded separately).
                if not outcome:
                    _note_fresh_wake(
                        led, unread if isinstance(unread, int) else None,
                        expired=True)
                    # Note 89855 item 3: plain tmux clears the flag on the
                    # running read (#620) and the idle read can then refuse
                    # the send, so the flag is down unless this puts it
                    # back. Without it the refused refresh is the last
                    # attempt and the stall alert never comes.
                    if isinstance(unread, int) and unread > 0:
                        led["wake_outstanding"] = True
                led["standing_refresh_count"] = refresh_count + 1
                led["standing_refresh_for_id"] = delivered
                if outcome:
                    _record_delivery_success(led, now)
                    state.deliveries[sink.name] = state.deliveries.get(sink.name, 0) + 1
                    print(f"{state.log_prefix} standing wake refreshed for "
                          f"{sink.name} (refresh "
                          f"{refresh_count + 1}/{STANDING_WAKE_MAX_CAUGHTUP_REFRESHES} "
                          f"for id {delivered}; nothing newly owed)",
                          flush=True)
                else:
                    detail = getattr(sink, "failure_reason", None) or (
                        "the sink is probably gone (session restart / renamed target)"
                    )
                    _record_delivery_failure(state, sink, led, now, observed, detail)
                changed = True
                continue
            # Something is newly owed: a new DM resets the caught-up
            # refresh count (item 3) so the new id can refresh. Card #1452
            # rework 3 (note 89855 route A): do NOT zero
            # standing_refresh_alerted_id here. Zeroing it dropped the
            # stall row's identity, the drain then found nothing to close,
            # and that open row absorbed the next stall. The drain branch
            # still zeroes the marker when it closes the row.
            if int(led.get("standing_refresh_count", 0) or 0):
                led["standing_refresh_count"] = 0
                changed = True
            if now - float(led["last_delivery_at"]) < state.min_interval_s:
                print(f"{state.log_prefix} wake suppressed by idle guard for "
                      f"{sink.name} (cursor advanced; delivery still pending)",
                      flush=True)
                continue
            dms, skipped, _pending_from = _replay_from_inbox_log(
                state.inbox_log_path, delivered, state.replay_limit
            )
            if skipped:
                # A silent cap reads as "delivered everything" when it did not.
                print(f"{state.log_prefix} REPLAY CAPPED for {sink.name}: "
                      f"skipped {skipped} older DM(s) above id {delivered}; "
                      f"delivering the newest {len(dms)} (limit "
                      f"{state.replay_limit}) -- see {state.inbox_log_path}",
                      file=sys.stderr, flush=True)
            outcome = sink.deliver(state, dms, observed)
            if outcome is None:
                # DEFERRED (e.g. TmuxSink's politeness gate): the wake stays
                # owed — the cursor does NOT advance — but a deferral is not
                # a failure. Its durable count alarms across restarts; the
                # delivery cursor still does not move. Retried on the next
                # poll like any owed delivery.
                ticks = int(led.get("deferred_ticks", 0)) + 1
                led["deferred_ticks"] = ticks
                from swarph_cli import login_alarm, stall_alert
                if stall_alert.is_alert_tick(ticks):
                    note = login_alarm.active_stall_note(state, sink=sink, now=now)
                    pending_n = stall_alert.pending_count(dms, state.self_name)
                    if note:
                        if stall_alert.send_stall_alert_routed(
                                state.gateway, state.token, state.self_name, ticks,
                                pending_n, note) is True:
                            login_alarm.mark_note_sent(state, sink, note)
                    else:
                        stall_alert.send_stall_alert(
                            state.gateway, state.token, state.self_name, ticks,
                            pending_n)
                changed = True
                # #1010: name the deferral's real cause — a hardcoded
                # "composer holds human text" is a lie on the standing-wake
                # hold, which defers with a CLEAR composer.
                detail = getattr(sink, "deferred_reason", None) \
                    or "composer holds human text"
                print(f"{state.log_prefix} delivery DEFERRED for {sink.name} "
                      f"({detail}); wake stays owed, "
                      f"no failure counted",
                      flush=True)
                continue
            was_stalled = bool(led.get("deferred_ticks"))
            # Card #1452 rework 1 (item 6): a standing-wake REFRESH send must
            # not hide a cell that never drains — it neither resets the
            # deferred-tick count nor clears the stall alert. Only a
            # non-refresh delivery (or a drain) resolves a stall.
            is_refresh = bool(getattr(sink, "refresh_send", False))
            if was_stalled and not is_refresh:
                led["deferred_ticks"] = 0
            if outcome:
                led["last_delivered_id"] = observed
                _record_delivery_success(led, now)
                state.deliveries[sink.name] = state.deliveries.get(sink.name, 0) + 1
                print(f"{state.log_prefix} delivered to {sink.name} up to id {observed}",
                      flush=True)
                if was_stalled and not is_refresh:
                    from swarph_cli import stall_alert
                    if stall_alert.clear_stall_alert(
                        state.gateway, state.token, state.self_name):
                        drained_cleared = True
            else:
                # A dead sink is VISIBLE instead of silently freezing anything.
                detail = getattr(sink, "failure_reason", None) or (
                    "the sink is probably gone (session restart / renamed target)"
                )
                _record_delivery_failure(state, sink, led, now, observed, detail)
            changed = True

    from swarph_cli import login_alarm
    def _lazy_unread():
        nonlocal live_unread
        if live_unread is None:
            try:
                from swarph_cli.commands.watchdog import _gateway_unread_count
                live_unread = _gateway_unread_count(
                    state.gateway, state.self_name, state.token)
            except (OSError, ValueError):
                live_unread = None
        return live_unread
    login_alarm.check_monitor_alarms(
        state, now=now, unread=live_unread, get_unread=_lazy_unread,
        already_cleared=drained_cleared)

    if changed:
        _persist_monitor_ledgers(state)


def _type_slash_clear(target: str) -> bool:
    """Type ``/clear`` and submit it. One command, not a wake."""
    for argv in (
        ["tmux", "send-keys", "-t", target, "-l", "/clear"],
        ["tmux", "send-keys", "-t", target, "Enter"],
    ):
        try:
            r = proc_limit.call(subprocess.run, 
                argv, capture_output=True, timeout=5,
                text=True, encoding="utf-8", errors="replace",
             role="command", site="mesh.5845")
        except (OSError, subprocess.TimeoutExpired):
            return False
        if r.returncode != 0:
            return False
    return True


def _maybe_rowclear(state: MonitorState) -> str:
    """Card #432. Off and non-opted-in cells return before any pane read."""
    from swarph_cli.rowclear import maybe_rowclear
    return maybe_rowclear(
        state,
        agent_running=_agent_running,
        http_get=_http_get_json,
        type_clear=_type_slash_clear,
    )


def _stranded_older_ids(state: MonitorState) -> list:
    """Card #1620: observed-but-undelivered DM ids, oldest first.

    These are the rows already archived in inbox.log that no ledger sink
    has caught up to. When an oversized newest row blocks every read that
    could carry them, they are the deliverable the block is stranding.
    """
    delivered = []
    for sink in state.sinks:
        if not sink.keeps_ledger:
            continue
        led = state.ledgers.get(sink.name)
        delivered.append(int(led["last_delivered_id"]) if led else 0)
    floor = min(delivered) if delivered else 0
    ids = set()
    try:
        lines = state.inbox_log_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            row_id = int(json.loads(line)["id"])
        except Exception:
            continue
        if row_id > floor:
            ids.add(row_id)
    return sorted(ids)


def _monitor_iteration(state: MonitorState, *, poll_channels: bool = True) -> None:
    state.iterations += 1
    last_id = int(state.observed.get("last_msg_id", 0))
    # NO unread_only: novelty is the `id > last_msg_id` cursor below, not the read
    # flag. Since `mesh inbox` now marks read (INCIDENT 2026-07-10), a DM read before
    # the next poll would vanish from an unread-filtered query and the cell would
    # never be woken. The two mechanisms must stay orthogonal.
    def _poll(limit, unread_only=False):
        # The all-read poll must NOT be unread-filtered (see above); the
        # unread_only probe below is a separate, card-#1620 question asked
        # only once the typed proxy cap has already fired.
        params = {"to": state.self_name, "limit": str(limit)}
        if unread_only:
            params["unread_only"] = "true"
        url = f"{state.gateway}/messages?{urllib.parse.urlencode(params)}"
        return _http_get_json(url, state.token)

    def _capped(result):
        return isinstance(result[1], dict) and result[1].get("proxy_cap_exceeded")

    def _unread_probe():
        """Card #1620 item 1: if the oversized row has been marked read, an
        unread-filtered window no longer carries it and fits under the cap.
        Returns the probe result, or None when it is also capped."""
        probe = _poll(50, unread_only=True)
        return None if _capped(probe) else probe

    def _declare_blocked():
        # Write/rewrite the blocked file and log once per episode. The
        # _inbox_blocked_logged flag is reset when a poll succeeds, so a
        # second oversized DM after a mark-read clear is a new episode.
        if state.disconnect_since is None:
            state.disconnect_since = time.time()
        stranded = _stranded_older_ids(state)
        _write_cursor_atomic(state.inbox_blocked_path, {
            "state": _INBOX_BLOCKED_STATE, "blocked": True, "limit": 1,
            "detail": "newest inbox row exceeds the proxy 1 MiB cap even "
                      "at limit=1; DMs behind it cannot be polled until "
                      "it leaves the newest window",
            "stranded_older_count": len(stranded),
            "stranded_older_ids": stranded,
            "last_msg_id": last_id, "iterations": state.iterations,
            "ts": time.time()})
        state._inbox_blocked_active = True
        if not state._inbox_blocked_logged:
            print(f"{state.log_prefix} {_INBOX_BLOCKED_STATE}: newest "
                  f"inbox row exceeds the proxy cap at limit=1; "
                  f"{len(stranded)} older undelivered DM(s) stranded "
                  f"behind it (ids {stranded}); see "
                  f"{state.inbox_blocked_path}", file=sys.stderr)
            state._inbox_blocked_logged = True

    def _window_search(seed=None):
        """Binary-search the largest all-read window under the cap.
        Returns (best, error_result); exactly one is not None when the
        search probed, except best may be the seed when nothing larger fits."""
        best = seed
        lo, hi = 1, 49
        while lo <= hi:
            mid = (lo + hi) // 2
            print(f"{state.log_prefix} proxy cap: inbox poll limit=50 refused "
                  f"(upstream_error, status 200); retrying limit={mid}",
                  file=sys.stderr)
            probe = _poll(mid)
            if _capped(probe):
                hi = mid - 1
            elif probe[0] >= 400 or probe[0] == 0:
                return None, probe
            else:
                best = probe
                lo = mid + 1
        if best is not None and isinstance(best[1], dict):
            found = len(best[1].get("messages", []) or [])
            if found:
                state._inbox_blocked_window = found
        return best, None

    status, body = _poll(50)
    via_unread_probe = False
    via_blocked_search = False
    # Card #1635 (D2): True when every blocked read was capped, so no
    # window exists this poll. The tail still runs (delivery step +
    # drain heartbeat) but the pull sink is not fed an empty window --
    # PullSink.observe([]) would jump its ledger to the cursor -- and
    # the blocked file/episode is left untouched.
    blocked_no_window = False
    if _capped((status, body)) and (
            state._inbox_blocked_active or state.inbox_blocked_path.exists()):
        # Obligation #5602: while blocked, ask limit=1 first (read 2).
        # If it fits, the newest row changed, so run the normal window
        # search; else do the unread-only read (read 3). An idle blocked
        # poll therefore costs at most 3 reads (amends #5535 item 2's
        # 2-read budget) and logs nothing new.
        one = _poll(1)
        if _capped(one):
            probe = _unread_probe()
            if probe is None:
                if not state.inbox_blocked_path.exists():
                    _declare_blocked()
                # Card #1635 (D2): the oversized DM is the newest row
                # and unread. Do not return: a wake deferred by the
                # idle guard just before the block must be sent on the
                # first idle poll after the guard expires. Fall
                # through to the tail with no window.
                status, body = 200, {"messages": []}
                blocked_no_window = True
                via_blocked_search = True
            elif probe[0] >= 400 or probe[0] == 0:
                status, body = probe
            else:
                status, body = probe
                via_unread_probe = True
        elif one[0] >= 400 or one[0] == 0:
            status, body = one  # real gateway error: normal error path
        else:
            rows = one[1].get("messages", []) if isinstance(one[1], dict) else []
            newest_id = int(rows[0].get("id", 0)) if rows else None
            if rows and newest_id is not None and newest_id <= last_id:
                # Newest already observed; no search needed.
                if state._inbox_blocked_window > 1:
                    # Card #1635 (D1): ask for the whole delivered
                    # window the last search found, not only the
                    # newest row, so the pull sink sees every delivered
                    # DM's read_at and out-of-order ACKs move its
                    # ledger exactly as a full window does. This is
                    # read 3, so the idle poll stays within budget.
                    wide = _poll(state._inbox_blocked_window)
                    if _capped(wide):
                        status, body = one
                        via_blocked_search = True
                    elif wide[0] >= 400 or wide[0] == 0:
                        status, body = wide
                    else:
                        status, body = wide
                        via_blocked_search = True
                else:
                    # The unread probe may still deliver older unread
                    # rows (e.g. after the oversized row was marked
                    # read).
                    probe = _unread_probe()
                    if probe is None:
                        # #5613: unread probe capped (oversized row
                        # still unread) but newest already observed --
                        # carry on with the limit-1 result as the
                        # window and keep the episode active, so the
                        # normal tail still runs: _monitor_deliver,
                        # ledger persistence and the drain heartbeat.
                        # Returning here starved a deferred wake until
                        # the next DM arrived.
                        status, body = one
                        via_blocked_search = True
                    elif probe[0] >= 400 or probe[0] == 0:
                        status, body = probe
                    else:
                        status, body = probe
                        via_unread_probe = True
            elif not rows:
                status, body = one
            else:
                best, err_result = _window_search(seed=one)
                if err_result is not None:
                    status, body = err_result
                elif best is not None:
                    status, body = best
                    via_blocked_search = True
                else:
                    status, body = one
                    via_blocked_search = True
    elif _capped((status, body)):
        # Window bytes grow monotonically with limit, so binary-search the
        # largest window the proxy accepts; that delivers every DM newer
        # than the oversized row instead of stranding them behind the cursor.
        best, err_result = _window_search()
        search_failed = err_result is not None
        if err_result is not None:
            # Card #1620 item 4: a real gateway error mid-search is not
            # a cap. It follows the normal error path below and never
            # writes the blocked state.
            status, body = err_result
        if best is not None:
            status, body = best
        elif not search_failed:
            # Still capped at limit=1. Card #1620 item 1: before declaring
            # the block, ask the unread-filtered question -- a marked-read
            # oversized row clears the block with no newer DM needed.
            probe = _unread_probe()
            if probe is not None and probe[0] < 400 and probe[0] != 0:
                status, body = probe
                via_unread_probe = True
                state._inbox_blocked_active = True
            elif probe is not None:
                status, body = probe  # real gateway error: normal path
            else:
                _declare_blocked()
                # Card #1635 (D2): same fall-through as the blocked
                # fast path -- run the delivery step and heartbeat
                # on the declaring poll too, with no window.
                status, body = 200, {"messages": []}
                blocked_no_window = True
                via_blocked_search = True
    if status < 400 and not blocked_no_window and \
            state.inbox_blocked_path.exists():
        state.inbox_blocked_path.unlink(missing_ok=True)
        state._inbox_blocked_logged = False
    if status < 400 and not via_unread_probe and not via_blocked_search:
        # A successful all-read poll is the only full clear: the oversized
        # row has left the window. A clear through the unread probe or a
        # shrunk window from the blocked fast path keeps the episode
        # active (the all-read poll is still capped), so the next poll
        # stays on the blocked fast path above.
        state._inbox_blocked_active = False
    if status == 0:
        if state.disconnect_since is None:
            state.disconnect_since = time.time()
        return
    if status >= 500:
        if state.disconnect_since is None:
            state.disconnect_since = time.time()
        print(f"{state.log_prefix} gateway {status}: {body.get('detail', '?')}",
              file=sys.stderr)
        return
    if status >= 400:
        print(f"{state.log_prefix} gateway {status}: {body.get('detail', '?')}",
              file=sys.stderr)
        return

    state.disconnect_since = None
    # Card #1635 (D2): no window this poll -- never feed [] to the
    # pull sink (its all-read branch jumps the ledger to the cursor).
    window = None if blocked_no_window else body.get("messages", [])
    window_at = time.time()
    messages = [
        m
        for m in (window or [])
        if int(m.get("id", 0)) > last_id and m.get("from_node") != state.self_name
    ]

    if messages:
        messages.sort(key=lambda m: int(m["id"]))
        state.consecutive_empty = 0
        new_last_id = last_id
        for dm in messages:
            _log_dm(state, dm)
            state.dms_seen += 1
            new_last_id = max(new_last_id, int(dm["id"]))

        # ── BOOKKEEPING: advance the cursor because the DMs were OBSERVED ──
        # Unconditional, and BEFORE any sink is touched. This previously happened
        # inside `if _tmux_wake(...)`, so a gone pane froze it forever; that is
        # the same shape as the 2026-07-10 grok-researcher incident (read-marking
        # tied to listing; one request answered 67 times, ~410k tokens).
        # Delivery is delivery; the cursor is bookkeeping.
        state.observed["last_msg_id"] = new_last_id
        _write_cursor_atomic(state.cursor_path, dict(state.cursor))
    else:
        state.consecutive_empty += 1

    # Pull-shaped sinks read the raw window (ACKs live in `read_at`).
    acked = False
    for sink in state.sinks:
        if window is not None and sink.keeps_ledger and \
                sink.observe(state, state.ledger(sink.name), window):
            acked = True
    if acked:
        _persist_monitor_ledgers(state)

    # A delivery deferred by the idle guard (or failed against a dead sink) must
    # still land even though no NEW mail arrived, so this runs on every poll.
    _monitor_deliver(state)
    # Card #432: after delivery, so an owed DM (cursor still behind) blocks
    # the clear. off / not-opted-in return before any pane or board read.
    _maybe_rowclear(state)
    # The observation cursor is written BEFORE delivery, while last_wake_at is
    # still unknown. A wake that landed this poll has to be written again or
    # cursor.json keeps the 0.0 default after a real keystroke (#405).
    _persist_wake_stamp(state)

    # MATERIALIZE new ledgers even if nothing moved them. Found by driving the
    # real CLI: a pure `--deliver pull` monitor never writes ledgers.json until
    # somebody ACKs, so `status` reported "no ledger on disk" -- the
    # late-attached-sink warning -- forever, on the DEFAULT path. A warning that
    # fires when nothing is wrong is a warning nobody reads when something is.
    if state.ledgers and not state.ledgers_path.exists():
        _persist_monitor_ledgers(state)
        state.new_ledgers = set()
    _codex_unread_check(state)

    # Poll channel subscriptions (independent of DM delivery, additive only).
    # >>> NOT ON THE SIDECAR PATH. <<< _sidecar_iteration aliases this function, so
    # without the flag every sidecar tick would also fetch /channels and each
    # subscribed channel's messages. That is redundant AND costly there: since C1
    # fans a channel post out as a real claude_messages row addressed to each
    # member, the sidecar already sees channel traffic through its own DM poll. The
    # only thing this poll adds is `pending_channel_posts`, which exists for
    # `monitor status` — a surface the sidecar does not serve. So the sidecar would
    # pay extra latency and an extra HTTP call per tick, on the wake path, to
    # collect data nothing in it reads.
    if poll_channels:
        _poll_channel_subscriptions(state)

    # #544 Proposal A drain heartbeat: "I completed a drain iteration
    # successfully at T" -- unconditional, whether or not new DMs existed.
    # Every early `return` above (status==0, >=500, >=400) skips this on
    # purpose: those are failed iterations, not successful ones. A silent
    # hang inside _http_get_json also never reaches here, which is the
    # point -- staleness of this file is the signal, not its content.
    # `pid` is LOAD-BEARING, not diagnostic garnish: it is the only thing that
    # separates "the writer hung" from "the writer never had this feature".
    # Both present as a frozen file, and during any rollout the second is the
    # COMMON case -- see _classify_drain_failure's `writer_lacks_heartbeat`.
    own_dms = [m for m in (window or []) if m.get("to_node") == state.self_name
               and not m.get("channel") and type(m.get("id")) is int]
    _write_cursor_atomic(state.heartbeat_path, {
        "ts": time.time(), "iterations": state.iterations, "pid": os.getpid(),
        # Exact receipts from this cell's bounded window; a high-water cursor
        # or a row missing from the window is not evidence of read.
        "read_dm_ids": [m["id"] for m in own_dms if m.get("read_at")],
        # A capped/unread-only window cannot prove a pushed DM left the normal window.
        **({"dm_window_ids": [m["id"] for m in own_dms], "dm_window_at": window_at}
           if status == 200 and isinstance(body.get("messages"), list)
           and not (blocked_no_window or via_unread_probe or via_blocked_search) else {}),
    })
    try:
        _alert_channel_deaf(state)
    except (OSError, ValueError) as exc:
        print(f"{state.log_prefix} channel DEAF alert state unavailable: {type(exc).__name__}",
              file=sys.stderr)

    # Card #513: detect a SECOND live session under this identity and raise ONE
    # alarm row. Per-cell, IN the monitor (not the send path). It NEVER kills
    # anything and never raises out of the loop. Throttled inside.
    _maybe_duplicate_check(state)


def _maybe_duplicate_check(state: MonitorState) -> None:
    """Card #513. Enumerate at most once every duplicate_session.CHECK_EVERY ticks
    (the check spawns `ps`), and never on the first tick so an ordinary monitor
    test drives one clean iteration. duplicate_session.check swallows its own
    errors, so this can never break delivery. It NEVER kills anything."""
    from swarph_cli import duplicate_session
    if state.iterations % duplicate_session.CHECK_EVERY != 0:
        return
    duplicate_session.check(state)


def _install_stop_signals(state: MonitorState) -> dict:
    """SIGINT and SIGTERM ask the loop to leave. The caller confirms the exit
    on the way out and then restores whatever handlers were already installed."""
    import signal

    previous = {
        signal.SIGINT: signal.getsignal(signal.SIGINT),
        signal.SIGTERM: signal.getsignal(signal.SIGTERM),
    }

    def _handler(signum, frame):  # noqa: ARG001
        state.shutdown_requested = True
        state.exit_signal = signum

    signal.signal(signal.SIGINT, _handler)
    signal.signal(signal.SIGTERM, _handler)
    return previous


def _restore_stop_signals(previous: dict) -> None:
    import signal
    for signum, handler in previous.items():
        signal.signal(signum, handler)


def _monitor_loop(state: MonitorState) -> int:
    print(
        f"{state.log_prefix} starting self={state.self_name} "
        f"sinks={','.join(s.name for s in state.sinks)} "
        f"gateway={state.gateway} state={state.state_dir}",
        flush=True,
    )
    # Card #1331. Two clocks. The inbox poll keeps the deadline from
    # --poll-seconds or the outage backoff. The claim wakes on a slice of at
    # most 90s, including while that deadline is still in the future. A stop
    # (SIGINT, SIGTERM, `monitor stop`) confirms the exit before we leave.
    # Raising afterwards is deliberate: a normal return makes _run_pinned
    # delete monitor.pid, and the watchdog then cannot name the supervisor.
    from swarph_cli import duplicate_session
    previous = _install_stop_signals(state)
    exit_signal = None
    interrupted = False
    try:
        next_poll_at = time.monotonic()
        while not state.shutdown_requested:
            if time.monotonic() >= next_poll_at:
                try:
                    _monitor_iteration(state)
                except KeyboardInterrupt:
                    # Re-raised below, after confirm_exit. A normal return would
                    # let _run_pinned delete monitor.pid.
                    state.shutdown_requested = True
                    interrupted = True
                except Exception as exc:
                    print(f"{state.log_prefix} iteration error: {type(exc).__name__}: {exc}",
                          file=sys.stderr)
                if state.shutdown_requested:
                    break
                delay = _select_next_poll_seconds(state)
                try:
                    delay = int(delay)
                except (TypeError, ValueError):
                    delay = state.poll_s
                if delay < 1:
                    delay = 1
                next_poll_at = time.monotonic() + delay
            if state.shutdown_requested:
                break
            duplicate_session.claim_if_due(state)
            if state.shutdown_requested:
                break
            remaining = next_poll_at - time.monotonic()
            # At most 90s before the next claim, but in 1s steps so SIGINT /
            # SIGTERM (which only set a flag; PEP 475 finishes the current
            # sleep) are noticed before the process leaves.
            slice_s = duplicate_session.wake_seconds(
                remaining if remaining > 0 else duplicate_session.CLAIM_INTERVAL)
            slept = 0.0
            while slept < slice_s and not state.shutdown_requested:
                step = min(1.0, slice_s - slept)
                time.sleep(step)
                slept += step
    finally:
        duplicate_session.confirm_exit(
            state.gateway, state.token, duplicate_session.instance_id())
        exit_signal = getattr(state, "exit_signal", None)
        _restore_stop_signals(previous)
    if interrupted:
        raise KeyboardInterrupt
    if exit_signal:
        raise SystemExit(128 + int(exit_signal))
    return 0


# ── pidfile: `start` must be safe to call unconditionally from a hook ────────

def _proc_cmdline(pid: int) -> Optional[str]:
    """The process's argv, space-joined. None when it cannot be determined."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fp:
            raw = fp.read()
    except OSError:
        return None            # not Linux, or the process is gone
    return raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip() or None


# Liveness is TRI-STATE. "I could not determine" is not "dead" — see _process_liveness.
LIVENESS_ALIVE = "alive"
LIVENESS_DEAD = "dead"
LIVENESS_UNKNOWN = "unknown"


def _windows_liveness(pid: int) -> str:
    """Ask Windows directly, via OpenProcess — never via os.kill.

    PROCESS_QUERY_LIMITED_INFORMATION (0x1000) is the minimum right that answers
    "does this pid exist", and it is grantable across sessions where the rights
    os.kill needs are not. ERROR_ACCESS_DENIED means the process EXISTS and we may
    not inspect it — that is ALIVE, not dead. ERROR_INVALID_PARAMETER means no such
    pid. Anything else is UNKNOWN, never dead.
    """
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:                                  # noqa: BLE001
        return LIVENESS_UNKNOWN
    ERROR_ACCESS_DENIED, ERROR_INVALID_PARAMETER, STILL_ACTIVE = 5, 87, 259
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = k32.OpenProcess(0x1000, False, pid)
        if not handle:
            err = ctypes.get_last_error()
            if err == ERROR_ACCESS_DENIED:
                return LIVENESS_ALIVE                  # exists; we just cannot look
            if err == ERROR_INVALID_PARAMETER:
                return LIVENESS_DEAD                   # no such pid
            return LIVENESS_UNKNOWN
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return LIVENESS_UNKNOWN
            return LIVENESS_ALIVE if code.value == STILL_ACTIVE else LIVENESS_DEAD
        finally:
            k32.CloseHandle(handle)
    except Exception:                                  # noqa: BLE001
        return LIVENESS_UNKNOWN


_CREATED_AFTER_TOLERANCE_S = 2.0   # started_at is stamped after creation; this covers clock granularity
_CREATED_MATCH_TOLERANCE_S = 0.001   # the same FILETIME read twice; 100 ns ticks, so any slack is generous
_FILETIME_EPOCH_OFFSET = 116444736000000000   # 100 ns ticks from 1601-01-01 to 1970-01-01


def _filetime_to_epoch(high: int, low: int) -> float:
    """A Windows FILETIME (100 ns ticks since 1601-01-01 UTC) as Unix epoch seconds."""
    return (((high << 32) | low) - _FILETIME_EPOCH_OFFSET) / 1e7


def _windows_created_at(pid: int) -> tuple[str, Optional[float]]:
    """('ok', epoch) | ('denied', None) | ('unknown', None), via GetProcessTimes.

    PROCESS_QUERY_LIMITED_INFORMATION is enough for GetProcessTimes. 'denied' is
    reported separately but pidfile_status treats it like 'unknown' (card #2063)."""
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:                                  # noqa: BLE001
        return "unknown", None
    ERROR_ACCESS_DENIED = 5
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = k32.OpenProcess(0x1000, False, pid)
        if not handle:
            return ("denied", None) if ctypes.get_last_error() == ERROR_ACCESS_DENIED else ("unknown", None)
        try:
            created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
            if not k32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                       ctypes.byref(kernel), ctypes.byref(user)):
                return "unknown", None
            return "ok", _filetime_to_epoch(created.dwHighDateTime, created.dwLowDateTime)
        finally:
            k32.CloseHandle(handle)
    except Exception:                                  # noqa: BLE001
        return "unknown", None


# SYSTEM_PROCESS_INFORMATION on 64-bit Windows: the fields read here and their offsets.
_SPI_NEXT_OFFSET, _SPI_CREATE_TIME, _SPI_UNIQUE_PID = 0, 32, 80
_STATUS_INFO_LENGTH_MISMATCH = 0xC0000004


def _spi_create_time(buf: bytes, pid: int) -> Optional[int]:
    """CreateTime (FILETIME ticks) of pid in a SystemProcessInformation buffer, or None.
    Pure, so the walk is tested off Windows with a synthetic buffer."""
    off = 0
    while off + _SPI_UNIQUE_PID + 8 <= len(buf):
        next_off = int.from_bytes(buf[off + _SPI_NEXT_OFFSET:off + _SPI_NEXT_OFFSET + 4], "little")
        if int.from_bytes(buf[off + _SPI_UNIQUE_PID:off + _SPI_UNIQUE_PID + 8], "little") == pid:
            return int.from_bytes(buf[off + _SPI_CREATE_TIME:off + _SPI_CREATE_TIME + 8], "little")
        if next_off == 0:
            return None
        off += next_off
    return None


def _windows_created_at_no_handle(pid: int) -> tuple[str, Optional[float]]:
    """Creation time from NtQuerySystemInformation(SystemProcessInformation), which opens no
    process handle, so it answers for processes a normal session may not open (a SYSTEM
    service holding a recycled pid). Measured by workstation-lc on 2026-12-15: same value
    as GetProcessTimes, from a non-elevated process (card #2063)."""
    try:
        import ctypes
        if ctypes.sizeof(ctypes.c_void_p) != 8:
            return "unknown", None             # the offsets above are the 64-bit layout
        ntdll = ctypes.WinDLL("ntdll")
        size = 1 << 20
        for _ in range(6):
            buf = ctypes.create_string_buffer(size)
            needed = ctypes.c_ulong(0)
            status = ntdll.NtQuerySystemInformation(5, buf, size, ctypes.byref(needed)) & 0xFFFFFFFF
            if status == _STATUS_INFO_LENGTH_MISMATCH:
                size = max(size * 2, needed.value + (1 << 16))
                continue
            if status != 0:
                return "unknown", None
            ticks = _spi_create_time(buf.raw[:needed.value or size], pid)
            if ticks is None:
                return "unknown", None
            return "ok", _filetime_to_epoch(ticks >> 32, ticks & 0xFFFFFFFF)
    except Exception:                                  # noqa: BLE001
        pass
    return "unknown", None


def _process_created_at(pid: int) -> tuple[str, Optional[float]]:
    """Creation time of the process holding pid, where the platform can say. Only the
    no-cmdline branch of pidfile_status asks, and that branch is Windows in practice.
    OpenProcess first; when it is denied, the handle-free system query (card #2063)."""
    if sys.platform == "win32":
        state, at = _windows_created_at(pid)
        if state == "denied":
            fallback = _windows_created_at_no_handle(pid)
            if fallback[0] == "ok":
                return fallback
        return state, at
    return "unknown", None


def _process_liveness(pid: int) -> str:
    """'alive' | 'dead' | 'unknown'.

    >>> CARD #195 — `os.kill(pid, 0)` IS NOT A LIVENESS PROBE ON WINDOWS, AND ITS
    FAILURE WAS BEING SWALLOWED INTO "DEAD". <<< Measured by workstation-lc against
    a monitor that was demonstrably draining:

        pid 6120 alive per Windows ................. True
        os.kill(6120, 0) from another process ...... OSError [WinError 87]
                                                     -> `except OSError: return False`
        pid 6120 after the probe ................... STILL ALIVE

    The error appears when probing a process the caller did NOT spawn — the worker
    is a grandchild of a detached cmd.exe, a different session/handle-rights context.
    His first throwaway test passed because he probed his own CHILD: a child-process
    control cannot surface this, which is why it read safe.

    ONE LINE PRODUCED BOTH SYMPTOMS: `monitor status` reported "not running" about
    every healthy monitor, AND the single-instance guard believed nothing was
    running, so it never blocked a second start. False negative and duplicate
    spawning from the same swallow.

    >>> THE RULE: "COULD NOT DETERMINE" MUST NEVER BE REPORTED AS "DEAD" BY A GUARD
    WHOSE JOB IS TO PREVENT A SECOND START. <<< A blocked start is visible and
    recoverable; a duplicate is silent and produces two writers over one cursor.
    So callers treat UNKNOWN as occupied, and `status` says so rather than claiming
    the process is running.
    """
    if sys.platform == "win32":
        return _windows_liveness(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return LIVENESS_DEAD
    except PermissionError:
        return LIVENESS_ALIVE       # exists, owned by another user
    except OSError:
        return LIVENESS_UNKNOWN     # NOT dead — we simply could not tell
    return LIVENESS_ALIVE


def _process_alive(pid: int) -> bool:
    """Back-compat bool. UNKNOWN counts as alive — see _process_liveness for why
    treating an undetermined answer as "dead" is the failure mode, not the safe one."""
    return _process_liveness(pid) in (LIVENESS_ALIVE, LIVENESS_UNKNOWN)


def _terminate(pid: int) -> None:
    """SIGTERM, isolated in its own function so `stop`'s one dangerous call is a
    single named seam -- easy to see in review, easy to pin in a test."""
    import signal

    os.kill(pid, signal.SIGTERM)


def read_pidfile(path: Path) -> Optional[dict]:
    if not path.exists():
        return None
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return rec if isinstance(rec, dict) and isinstance(rec.get("pid"), int) else None


def pidfile_status(path: Path) -> tuple[str, Optional[dict]]:
    """One of 'absent' | 'live_ours' | 'stale' | 'foreign', plus the record.

    'foreign' exists because adopting a live PID we cannot PROVE is ours is how
    `stop` ends up killing something unrelated. When ownership cannot be decided
    we return 'foreign', which means: reclaim the FILE, never signal the PROCESS.
    """
    rec = read_pidfile(path)
    if rec is None:
        return "absent", None
    pid = int(rec["pid"])
    if not _process_alive(pid):
        return "stale", rec
    recorded = rec.get("cmdline")
    current = _proc_cmdline(pid)
    if not recorded:
        # Written on a platform with no /proc. Fall back to the identity we did
        # record; this is weaker than a cmdline match and deliberately last.
        if current is not None:
            return "foreign", rec
        # Card #2063: Windows hands a dead monitor's pid to an unrelated process
        # after a reboot, and "some process has this pid" then read as ours.
        # pid + creation time is the process identity on Windows. A writer that
        # recorded its own creation time is matched on it (one kernel field read
        # twice, so a wall-clock step cannot move it). An older record falls back
        # to "created after the pidfile was written cannot be the writer". When
        # the creation time cannot be read by either route (OpenProcess, then the
        # handle-free system query), keep the old answer: starting a second writer
        # on one cursor is worse than a missed restart (plan-review #9340).
        state, created_at = _process_created_at(pid)
        if state == "ok":
            recorded_created = rec.get("created_at")
            if isinstance(recorded_created, (int, float)):
                if abs(created_at - float(recorded_created)) > _CREATED_MATCH_TOLERANCE_S:
                    return "foreign", rec
            else:
                started_at = rec.get("started_at")
                if (isinstance(started_at, (int, float))
                        and created_at > float(started_at) + _CREATED_AFTER_TOLERANCE_S):
                    return "foreign", rec
        return "live_ours", rec
    if current is not None and current == recorded:
        return "live_ours", rec
    return "foreign", rec


def write_pidfile(path: Path, *, self_name: str, sinks: list, poll_s: int,
                  supervisor: "str | None" = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "pid": os.getpid(),
        "self": self_name,
        "sinks": [s.name if isinstance(s, Sink) else str(s) for s in sinks],
        "poll_s": poll_s,
        "started_at": time.time(),
        "cmdline": _proc_cmdline(os.getpid()),
        # DECLARED CAPABILITY, written by the writer itself at start (lab-ovh,
        # DM 25744): "capability has to be established from something OTHER than
        # the signal itself -- asking the artifact whether the artifact is
        # supported is circular." Inferring heartbeat support from the heartbeat
        # file is exactly that circle. A build without this key predates the
        # feature and CANNOT emit one, which is a different fact from a writer
        # that can and has stopped -- and the two must never share a cause.
        "emits_heartbeat": True,
    }
    created_state, created_at = _process_created_at(os.getpid())
    if created_state == "ok":
        # Card #2063: our own creation time, so a later check matches pid AND
        # creation time (Windows reuses pids; the clock can step).
        rec["created_at"] = created_at
    if supervisor:
        # WHO SUPERVISES THIS PROCESS (#644). Windows has no pid->task reverse
        # map, so ownership is a CONVENTION: the supervisor names itself here
        # and `monitor status` reads it back. Absent => hand-started or
        # predates the feature — an ORPHAN, which is a fact, not an error.
        rec["supervisor"] = supervisor
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(rec, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


# ── the deprecated `swarph mesh sidecar` surface ─────────────────────────────

class _LegacyCursorView(MutableMapping):
    """`mesh sidecar`'s flat cursor dict, COMPUTED over the card-#122 split.

    Its callers (and three regression suites) read `cursor["last_msg_id"]`,
    `cursor["pending_wake"]` and `cursor["last_wake_at"]`. Under the split those
    are two different questions living in two files: `last_msg_id` is the
    OBSERVATION cursor, the other two are the tmux sink's LEDGER.

    They are computed here rather than mirrored, because keeping a second copy in
    sync is precisely the "one variable, two questions" trap the card removes.
    """

    _KEYS = ("last_msg_id", "last_wake_at", "pending_wake")

    def __init__(self, state: "MeshSidecarState", observed: dict, sink_name: str):
        self._state = state
        self._observed = observed
        self._sink = sink_name

    def _led(self) -> dict:
        return self._state.ledger(self._sink)

    def _observed_id(self) -> int:
        return int(self._observed.get("last_msg_id", 0))

    def __getitem__(self, key):
        if key == "last_msg_id":
            return self._observed.get("last_msg_id", 0)
        if key == "last_wake_at":
            raw = self._led().get("last_wake_at")
            if raw is None:
                return None
            try:
                stamp = float(raw)
            except (TypeError, ValueError):
                return None
            return stamp if stamp > 0 else None
        if key == "pending_wake":
            return int(self._led()["last_delivered_id"]) < self._observed_id()
        raise KeyError(key)

    def __setitem__(self, key, value):
        if key == "last_msg_id":
            was_pending = self["pending_wake"]
            self._observed["last_msg_id"] = value
            if not was_pending:
                # Legacy semantics: in the flat dict, assigning `last_msg_id`
                # never CREATED an owed wake -- `pending_wake` was a separate
                # field that stayed False. Keep the ledger in step so an outside
                # caller seeding the cursor does not conjure a phantom delivery.
                # (The engine writes `state.observed` directly and never lands
                # here, so a genuinely new observation still owes.)
                self._led()["last_delivered_id"] = int(value)
            return
        if key == "last_wake_at":
            stamp = float(value)
            self._led()["last_wake_at"] = stamp
            # The idle guard reads last_delivery_at. Legacy callers suppress
            # it by assigning this key; keep that clock in step.
            self._led()["last_delivery_at"] = stamp
            return
        if key == "pending_wake":
            self._led()["last_delivered_id"] = 0 if value else self._observed_id()
            return
        raise KeyError(key)

    def __delitem__(self, key):
        raise KeyError(key)

    def __iter__(self):
        return iter(self._KEYS)

    def __len__(self):
        return len(self._KEYS)


class MeshSidecarState(MonitorState):
    """DEPRECATED compat facade: a monitor with exactly one `tmux:` sink.

    Kept because droplet and gpu-wsl are running `swarph mesh sidecar` right now;
    breaking their command to rename a verb is not a trade worth making.
    """

    def __init__(
        self,
        *,
        self_name: str,
        state_dir: Path,
        gateway: str,
        token: str,
        tmux_target: str,
        poll_s: int,
        wake_min_interval_s: int,
    ):
        sink = TmuxSink(tmux_target)
        super().__init__(
            self_name=self_name,
            state_dir=Path(state_dir),
            gateway=gateway,
            token=token,
            sinks=[sink],
            poll_s=poll_s,
            min_interval_s=wake_min_interval_s,
            log_prefix="[mesh-sidecar]",
        )
        self.tmux_target = tmux_target
        self.wake_min_interval_s = wake_min_interval_s
        self._sink_name = sink.name
        self.cursor = _LegacyCursorView(self, self.observed, sink.name)

    @property
    def wakes_sent(self) -> int:
        return self.deliveries.get(self._sink_name, 0)

    @property
    def consecutive_wake_failures(self) -> int:
        return int(self.ledger(self._sink_name)["consecutive_failures"])


# Legacy aliases. One engine underneath, so the deprecated verb cannot drift.
# >>> THE SIDECAR IS NOT A BARE ALIAS ANY MORE, AND THE DIFFERENCE IS DELIBERATE. <<<
# It was `_sidecar_iteration = _monitor_iteration`, which meant a change aimed at the
# monitor landed on the wake path invisibly — #125's channel poll did exactly that and
# broke test_sidecar_wakes_on_new_mail_and_advances_cursor. Sharing the engine is still
# right (the verbs must not drift); what the alias hid was that they have DIFFERENT JOBS.
# The sidecar wakes a cell on mail; the monitor also maintains status state.
def _sidecar_iteration(state: MonitorState) -> None:
    """The wake path: same engine, no channel polling. See _monitor_iteration."""
    _monitor_iteration(state, poll_channels=False)
_sidecar_deliver_wake = _monitor_deliver


def _run_sidecar(args: argparse.Namespace) -> int:
    """DEPRECATED alias for `swarph monitor start --deliver tmux:<target>` (#122)."""
    state_dir_arg = Path(args.state_dir).expanduser() if args.state_dir else None
    self_name = _resolve_self_name(args.self_name, state_dir=state_dir_arg)
    state_dir = state_dir_arg or _default_sidecar_state_dir(self_name)
    tmux_target = args.tmux_target or os.environ.get("SWARPH_TMUX_TARGET")
    if not tmux_target:
        print(
            "swarph mesh sidecar: pass --tmux-target or set SWARPH_TMUX_TARGET",
            file=sys.stderr,
        )
        return 2
    # STDERR, never stdout -- stdout is a sink now.
    print(
        "swarph mesh sidecar: DEPRECATED (card #122). Use:  swarph monitor start "
        f"--deliver tmux:{tmux_target}   (or --deliver pull for a silent "
        "'you have DMs' check that survives a dead pane)",
        file=sys.stderr,
    )
    token = _resolve_token(self_name, args.token_file)
    state = MeshSidecarState(
        self_name=self_name,
        state_dir=state_dir,
        gateway=args.gateway,
        token=token,
        tmux_target=tmux_target,
        poll_s=args.poll_seconds,
        wake_min_interval_s=args.wake_min_interval,
    )
    if args.once:
        # Module-global call: `--once` is the seam the sidecar suites patch.
        _sidecar_iteration(state)
        return 0
    write_pidfile(
        state.pidfile_path,
        self_name=self_name,
        sinks=state.sinks,
        poll_s=args.poll_seconds,
    )
    try:
        return _monitor_loop(state)
    finally:
        if pidfile_status(state.pidfile_path)[0] == "live_ours":
            state.pidfile_path.unlink(missing_ok=True)


def _rearm_line(cell: str) -> str:
    return f"swarph mesh wait --once --as {cell}"


def _wait_pending(text: str, cell: str, last_id: int) -> list[dict]:
    from swarph_cli.dm_frame import rows
    from swarph_cli.scripts.dm_notify_filter import is_real_dm

    pending = []
    for row in rows(text):
        if row.get("to_node") != cell or not is_real_dm(row):
            continue
        try:
            rid = int(row["id"])
        except (TypeError, ValueError):
            continue
        if rid <= last_id:
            continue
        pending.append(row)
    pending.sort(key=lambda row: int(row["id"]))
    return pending


def _emit_wait(cell: str, pending: list[dict]) -> int | None:
    """Print frames, then the re-arm line. Return the last id printed, or None."""
    from swarph_cli.dm_frame import frame_text

    shown = pending[:20]
    for row in shown:
        print(frame_text(row), flush=True)
    if len(pending) > 20:
        print(f"{len(pending) - 20} more, read the inbox", flush=True)
    print(_rearm_line(cell), flush=True)
    if not shown:
        return None
    return int(shown[-1]["id"])


def _run_wait(args: argparse.Namespace) -> int:
    from swarph_cli.channel import sidecar_of

    cell = args.self_name
    if not cell:
        print("swarph mesh wait: --as is required", file=sys.stderr)
        return 2
    side = sidecar_of(cell)
    inbox = side / "inbox.log"
    if not inbox.is_file():
        print(f"swarph mesh wait: inbox.log is missing: {inbox}", file=sys.stderr)
        return 2
    age = time.time() - inbox.stat().st_mtime
    if age > 300 and pidfile_status(side / "monitor.pid")[0] not in ("live_ours", "foreign"):
        print(
            f"swarph mesh wait: inbox.log is {int(age)}s old and the sidecar is not running: {inbox}",
            file=sys.stderr,
        )
        return 2
    cursor_path = side / "wait_cursor.json"
    last_id = -1
    if cursor_path.is_file():
        try:
            saved = json.loads(cursor_path.read_text(encoding="utf-8"))
            last_id = int(saved.get("last_delivered_id", -1))
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            last_id = -1
    else:
        # First start: do not seek past rows that just arrived. A row is kept
        # when --since puts it above the anchor, or when created_at is inside
        # the grace window of this process. Older rows set the cursor.
        from swarph_cli.dm_frame import FIRST_START_GRACE_S, created_within, rows

        started = time.time()
        since = getattr(args, "since", None)
        stale_ids = []
        for row in rows(inbox.read_text(encoding="utf-8", errors="replace")):
            try:
                rid = int(row["id"])
            except (KeyError, TypeError, ValueError):
                continue
            if since is not None and rid > since:
                continue
            if created_within(row, started, FIRST_START_GRACE_S):
                continue
            stale_ids.append(rid)
        if stale_ids:
            last_id = max(stale_ids)
            cursor_path.write_text(
                json.dumps({"last_delivered_id": last_id}) + "\n",
                encoding="utf-8",
            )
    deadline = time.monotonic() + float(args.max_wait_s)
    last_stat = None
    while True:
        try:
            st = inbox.stat()
            cur_stat = (st.st_ino, st.st_size, st.st_mtime_ns)
        except OSError:
            cur_stat = None
        if cur_stat is not None and last_stat == cur_stat:
            pending = []
        else:
            if cur_stat is not None:
                last_stat = cur_stat
            pending = _wait_pending(inbox.read_text(encoding="utf-8", errors="replace"), cell, last_id)
        if pending:
            delivered = _emit_wait(cell, pending)
            if delivered is not None:
                cursor_path.write_text(
                    json.dumps({"last_delivered_id": delivered}) + "\n",
                    encoding="utf-8",
                )
            return 0
        if time.monotonic() >= deadline:
            waited = args.max_wait_s
            shown = int(waited) if float(waited) == int(waited) else waited
            print(f"no DM in {shown}s; re-arm: {_rearm_line(cell)}", flush=True)
            print(_rearm_line(cell), flush=True)
            return 0
        time.sleep(0.1)


def run_mesh(argv: list[str]) -> int:
    if argv and argv[0] in _credential_args.VERBS:
        from .peer_rotate import run
        return run(argv)
    try:
        args = _credential_args.parse_for_dispatch(_build_parser, argv)
        if args is None:
            return 2
        if args.command == "send":
            return _run_send(args)
        if args.command == "reply":
            return _run_reply(args)
        if args.command == "ack":
            return _run_ack(args)
        if args.command == "inbox":
            return _run_inbox(args)
        if args.command == "threads":
            return _run_threads(args)
        if args.command == "register":
            return _run_register(args)
        if args.command == "mint":
            return _run_mint(args)
        if args.command == "approve":
            from .join import approve_join
            return approve_join(args)
        if args.command == "peers":
            return _run_peers(args)
        if args.command == "sidecar":
            return _run_sidecar(args)
        if args.command == "wait":
            return _run_wait(args)
        if args.command in _credential_args.VERBS:
            return _credential_args.refuse()
        _build_parser().error(f"unknown command: {args.command}")
    except RuntimeError as exc:
        print(f"swarph mesh: {exc}", file=sys.stderr)
        return 2
    return 2
