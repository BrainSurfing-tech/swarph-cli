"""Device-code onboarding without a human-mediated token handoff (card #1582)."""
import argparse
import contextlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import signal
import socket
import stat
import sys
import threading
import time
from urllib.parse import urlsplit

from ._display import sanitize_terminal
from swarph_cli.session_header import session_headers

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
# Gateway server.PEER_NAME_RE; legacy witness names are validated separately.
_NEW_PEER = re.compile(r"[a-z][a-z0-9-]{0,62}[a-z0-9]")
_CODE = re.compile(r"[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}")
_SECRET = re.compile(r"[A-Za-z0-9_-]{43}")
# RFC6598 shared address space, not a configured gateway host/default.
_TAILNET_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_QUESTIONS = (
    "How will you handle routine AI-to-AI peer DMs, and stop at privilege boundaries?",
    "How will you keep your canonical name and flag a DM addressed to the wrong identity?",
    "How will you disclose mistakes and assumptions to the peers affected?",
    "What counts as a mesh secret, and how will you keep it out of mesh messages?",
)


class JoinError(Exception):
    def __init__(self, message="", code="join_failed"):
        super().__init__(message)
        self.code = code


class _Refused(JoinError):
    """Nobody listens there: the request never left, so it can be sent again."""


class _Terminated(BaseException):
    pass


def _stdin_is_tty():
    if sys.stdin is None:
        return False
    try:
        return bool(sys.stdin.isatty())
    except (AttributeError, OSError, ValueError):
        return False


@contextlib.contextmanager
def _block_termination_signals():
    if not hasattr(signal, "pthread_sigmask"):
        yield
        return
    sigs = {s for s in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGINT", None)) if s is not None}
    if not sigs:
        yield
        return
    old = signal.pthread_sigmask(signal.SIG_BLOCK, sigs)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


def _emit_json(payload):
    print(json.dumps(payload, separators=(",", ":")), flush=True)


def _is_literal_loopback(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return (
        ip.is_loopback
        and getattr(ip, "ipv4_mapped", None) is None
        and getattr(ip, "scope_id", None) is None
    )


def _resolve_loopback_ips(host: str, port: int | None) -> list[str] | None:
    try:
        infos = socket.getaddrinfo(host, port or 80, type=socket.SOCK_STREAM)
    except OSError:
        return None
    if not infos:
        return None
    ips: list[str] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            return None
        addr = sockaddr[0]
        if not isinstance(addr, str) or not _is_literal_loopback(addr):
            return None
        if addr not in seen:
            seen.add(addr)
            ips.append(addr)
    return ips or None


def _gateway(value, allow_unsafe=False):
    try:
        if any(ord(ch) <= 32 for ch in value):
            raise ValueError
        url = urlsplit(value)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username
                or url.password or url.query or url.fragment or url.path not in {"", "/"}):
            raise ValueError
        port = url.port
        raw_host = url.hostname.lower()
        host = raw_host.rstrip(".")
        tailnet = host.endswith(".ts.net")
        loopback = False
        try:
            ip = ipaddress.ip_address(raw_host)
        except ValueError:
            pass
        else:
            tailnet = tailnet or ip in _TAILNET_CGNAT
            loopback = (
                ip.is_loopback
                and getattr(ip, "ipv4_mapped", None) is None
                and getattr(ip, "scope_id", None) is None
            )
        if not tailnet and not loopback and raw_host == "localhost":
            if _resolve_loopback_ips("localhost", port):
                loopback = True
        if url.scheme == "http" and not tailnet and not loopback and not allow_unsafe:
            raise JoinError("non-tailnet, non-loopback HTTP requires --allow-unsafe-http; HTTPS is preferred", code="unsafe_http")
        if url.scheme == "https":
            transport = "https"
        elif tailnet:
            transport = "tailnet_http"
        elif loopback:
            transport = "loopback_http"
        else:
            transport = "unsafe_http"
        return url, transport
    except (ValueError, TypeError):
        raise JoinError("invalid gateway URL", code="invalid_gateway_url") from None


_REQUEST_FAILED = ("gateway request failed; check the URL and tailnet connectivity; "
                   "do not blindly retry a token pickup")


def _read_json_response(response):
    if 300 <= response.status < 400:
        raise JoinError("gateway redirect refused", code="gateway_error")
    raw = response.read(16385)
    if len(raw) > 16384:
        raise JoinError("gateway response too large", code="gateway_error")
    retry = response.getheader("Retry-After", "5")
    retry = max(5, min(int(retry), 900)) if retry.isdecimal() else 5
    if response.status == 404:
        try:
            payload = json.loads(raw)
        except ValueError:
            return 404, {}, retry
        if type(payload) is not dict:
            return 404, {}, retry
        return 404, payload, retry
    payload = json.loads(raw)
    if type(payload) is not dict:
        raise JoinError("invalid gateway response", code="gateway_error")
    return response.status, payload, retry


def _request(url, method, path, body=None, token=None, timeout=15, *, transport=None):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
        if method == "POST":
            headers.update(session_headers())
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"

    if url.scheme == "http" and (url.hostname or "").lower() == "localhost" and transport == "loopback_http":
        ips = _resolve_loopback_ips("localhost", url.port)
        if not ips:
            raise JoinError("non-tailnet, non-loopback HTTP requires --allow-unsafe-http; HTTPS is preferred", code="unsafe_http")
        headers["Host"] = url.netloc
        connection = None
        last_err = None
        nobody = False
        try:
            for ip in ips:
                candidate = http.client.HTTPConnection(ip, url.port, timeout=timeout)
                try:
                    candidate.connect()
                except OSError as exc:
                    candidate.close()
                    last_err = exc
                    nobody = nobody or isinstance(exc, ConnectionRefusedError)
                    continue
                connection = candidate
                break
            if connection is None and nobody:
                raise _Refused(_REQUEST_FAILED, code="gateway_error")
            if connection is None:
                raise last_err if last_err is not None else OSError("connection failed")
            connection.request(method, path, data, headers)
            response = connection.getresponse()
            return _read_json_response(response)
        except (OSError, ValueError, http.client.HTTPException):
            raise JoinError(_REQUEST_FAILED, code="gateway_error") from None
        finally:
            if connection is not None:
                connection.close()

    connection = (http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection)(
        url.hostname, url.port, timeout=timeout)
    try:
        try:
            connection.connect()
        except ConnectionRefusedError:
            raise _Refused(_REQUEST_FAILED, code="gateway_error") from None
        connection.request(method, path, data, headers)
        response = connection.getresponse()
        return _read_json_response(response)
    except (OSError, ValueError, http.client.HTTPException):
        raise JoinError(_REQUEST_FAILED, code="gateway_error") from None
    finally:
        connection.close()


def _exclusive(path):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    info = os.fstat(fd)
    try:
        os.fchmod(fd, 0o600)
        return fd, os.fstat(fd)
    except BaseException:
        os.close(fd)
        _remove_ours(path, info)
        raise


def _write(fd, value):
    with os.fdopen(fd, "w", encoding="utf-8", closefd=False) as stream:
        stream.write(value)
        stream.flush()
        os.fsync(fd)


def _remove_ours(path, info):
    try:
        current = path.lstat()
        if (current.st_dev, current.st_ino) == (info.st_dev, info.st_ino):
            path.unlink()
    except FileNotFoundError:
        pass


def _onboard_command(name, gateway, token_path):
    return (
        f"swarph onboard {shlex.quote(name)}"
        f" --gateway {shlex.quote(gateway.rstrip('/'))}"
        f" --token-file {shlex.quote(str(token_path))}"
    )


def _print_onboard_next(name, gateway, token_path):
    print("Next, on this machine:", flush=True)
    print(_onboard_command(name, gateway, token_path), flush=True)


def run_join(argv):
    parser = argparse.ArgumentParser(
        prog="swarph join",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(__doc__ or "").rstrip() + " On a new machine, run swarph join first, then swarph onboard.",
        epilog=(
            "What you will see:\n"
            "  - The approval Code: line is flushed immediately so piped callers see it before polling finishes.\n"
            "  - On approval, ~/.config/swarph/<name>.peer_token and <name>.join.json are saved with mode 0600 (dir 0700).\n"
            "  - If the requested peer name is already taken, join reports HTTP 409 name_unavailable.\n"
            "  - On any failure after the token is saved, the output states 'credential kept' and names the token file; saved tokens are never deleted.\n"
            "  - Closed stdin skips interactive prompts cleanly; SIGTERM before save cleans up empty reservation files.\n"
            "  - With --json, stdout emits compact single-line NDJSON events (code, approved, failed) with no prose or prompts.\n"
        ))
    parser.add_argument("gateway")
    parser.add_argument("--name", required=True)
    parser.add_argument("--allow-unsafe-http", action="store_true", help="UNSAFE: permit non-tailnet, non-loopback cleartext HTTP")
    parser.add_argument("--json", action="store_true", help="emit compact single-line JSON events to stdout with no prose or prompts")
    args = parser.parse_args(argv)
    reservations = []
    token_saved = config_saved = existing_token = onboard_printed = False
    token = device = None
    token_path = config_path = None
    prior_sigterm = None
    sigterm_installed = False
    try:
        if hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():
            def _on_sigterm(_signum, _frame):
                raise _Terminated()
            prior_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)
            sigterm_installed = True
        if os.name == "nt":
            raise JoinError("native Windows credential storage is unsupported; use Linux or WSL", code="unsupported_platform")
        if not _NEW_PEER.fullmatch(args.name):
            raise JoinError("invalid peer name", code="invalid_peer_name")
        # Onboard maps these names onto another peer. Read the live table so a
        # key added after import is refused, with no hand-kept list.
        import swarph_shared.peer_registry as peer_registry
        mapped = peer_registry.KNOWN_ALIASES.get(args.name)
        if isinstance(mapped, str) and mapped != args.name:
            raise JoinError(args.name + " is an onboard alias for " + mapped
                            + "; choose another name", code="onboard_alias")
        url, transport = _gateway(args.gateway, args.allow_unsafe_http)
        if not args.json:
            if transport == "tailnet_http":
                print("Transport: the tailnet's encrypted tunnel, not TLS.", flush=True)
            elif transport == "loopback_http":
                print("Transport: local loopback HTTP (this machine only).", flush=True)
        folder = Path.home() / ".config" / "swarph"
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in str(folder)):
            raise JoinError("invalid credential storage path", code="storage_error")
        for parent in (Path.home(), folder.parent, folder):
            if parent.is_symlink():
                raise JoinError("symlinked credential directory refused", code="storage_error")
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        if folder.stat().st_uid != os.geteuid():
            raise JoinError("credential directory must belong to this user", code="storage_error")
        folder.chmod(0o700)
        token_path = folder / f"{args.name}.peer_token"
        config_path = folder / f"{args.name}.join.json"
        with _block_termination_signals():
            try:
                fd, info = _exclusive(token_path)
            except FileExistsError:
                st = token_path.lstat()
                if stat.S_ISLNK(st.st_mode):
                    raise JoinError("symlinked credential file refused", code="storage_error") from None
                if stat.S_ISREG(st.st_mode):
                    existing_token = True
                    raise JoinError(
                        f"credential file already exists at {token_path}; continue onboarding with that saved credential instead of joining again",
                        code="credential_exists",
                    ) from None
                raise JoinError(
                    f"credential path {token_path} already exists and is not a regular file",
                    code="storage_error",
                ) from None
            reservations.append((token_path, fd, info))
        with _block_termination_signals():
            fd, info = _exclusive(config_path)
            reservations.append((config_path, fd, info))
        status, created, retry = _request(url, "POST", "/join/requests", {"name": args.name}, transport=transport)
        if status != 201:
            if status == 404:
                gw = shlex.quote(args.gateway.rstrip("/"))
                peer = shlex.quote(args.name)
                raise JoinError(
                    f"this server does not support device join (HTTP 404 on /join/requests; "
                    f"older servers lack this route). "
                    f"Ask the server operator to create your token with "
                    f"`swarph onboard {peer} --gateway {gw} --token-file <operator-token-file>` "
                    f"(which writes `~/.config/swarph/{args.name}.peer_token` on a fresh server), "
                    f"hand that file over, and save it in your home as "
                    f"`~/.config/swarph/{args.name}.peer_token` with mode 600",
                    code="join_unsupported",
                )
            err_val = created.get("error") if isinstance(created.get("error"), str) else created.get("detail")
            if status == 409 and err_val == "name_unavailable":
                raise JoinError(
                    f"peer name {args.name!r} is already taken (name_unavailable); choose another name",
                    code="name_unavailable",
                )
            wait = f"; too many join requests, try again in {-(-retry // 60)} min" if status == 429 else ""
            raise JoinError(f"join request refused (HTTP {status}){wait}", code="request_refused")
        device = created.get("device_code")
        code = created.get("user_code")
        if (not isinstance(device, str) or not _SECRET.fullmatch(device)
                or not isinstance(code, str) or not _CODE.fullmatch(code)
                or type(created.get("expires_in")) is not int or created["expires_in"] != 900
                or type(created.get("interval")) is not int or created["interval"] != 5):
            raise JoinError("invalid join response", code="invalid_join_response")
        if args.json:
            _emit_json({
                "event": "code",
                "name": args.name,
                "gateway": args.gateway.rstrip("/"),
                "user_code": code,
                "expires_in": 900,
                "interval": 5,
                "transport": transport,
                "approve_command": f"swarph mesh approve {code} --gateway {shlex.quote(args.gateway)} --witness <peer>",
            })
        else:
            print(f"Code: {code} (expires in 15 minutes). Ask the operator to run: swarph mesh approve {code} --gateway {shlex.quote(args.gateway)} --witness <peer>", flush=True)
        deadline = time.monotonic() + 900
        refused = None
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise refused or JoinError("join request expired", code="expired")
            try:
                status, picked, retry = _request(url, "POST", "/join/token", {"device_code": device}, timeout=min(15, left), transport=transport)
                refused = None
            except _Refused as exc:  # the server restarts; our request waits in its database
                refused = exc
                time.sleep(min(5, max(0, deadline - time.monotonic())))
                continue
            if status == 200:
                break
            if ((status == 400 and picked.get("error") == "authorization_pending")
                    or (status == 429 and picked.get("error") == "slow_down")):
                time.sleep(min(retry, max(0, deadline - time.monotonic())))
                continue
            error = picked.get("error")
            if error not in {"access_denied", "expired_token", "already_redeemed", "name_unavailable"}:
                error = "pickup_failed"
            raise JoinError(error, code=error)
        token, witness = picked.get("peer_token"), picked.get("witness")
        if (not isinstance(token, str) or not _SECRET.fullmatch(token)
                or picked.get("name") != args.name or picked.get("registered_unratified") is not True
                or not isinstance(witness, str) or not _NAME.fullmatch(witness)):
            raise JoinError("invalid token pickup response; operator recovery may be needed", code="invalid_token_response")
        with _block_termination_signals():
            _write(reservations[0][1], token + "\n")
            token_saved = True
        status, identity, _ = _request(url, "GET", "/whoami", token=token, transport=transport)
        if status != 200 or identity.get("peer") != args.name:
            raise JoinError("authenticated identity check failed; the private credential file is retained", code="identity_check_failed")
        with _block_termination_signals():
            _write(reservations[1][1], json.dumps({"name": args.name, "gateway": args.gateway.rstrip("/"),
                                                  "token_file": str(token_path)}) + "\n")
            config_saved = True
        if args.json:
            _emit_json({
                "event": "approved",
                "name": args.name,
                "gateway": args.gateway.rstrip("/"),
                "witness": witness,
                "registered_unratified": True,
                "credential_kept": True,
                "token_file": str(token_path),
                "config_file": str(config_path),
                "handshake_sent": False,
                "questions": list(_QUESTIONS),
                "next_command": _onboard_command(args.name, args.gateway, token_path),
            })
            return 0
        print("Credential saved privately. Ratification is still pending; answer in your own words:", flush=True)
        for question in _QUESTIONS:
            print(question, flush=True)
        if not args.json and _stdin_is_tty():
            try:
                answers = [input(f"Answer {i + 1}: ").strip() for i in range(4)]
            except EOFError:
                raise JoinError("handshake incomplete; no answers sent, credential remains saved", code="handshake_incomplete") from None
            if not all(answers):
                raise JoinError("handshake incomplete; no answers sent", code="handshake_incomplete")
            from swarph_cli.redact import redact_text
            content = "Handshake for " + args.name + "\n" + "\n".join(
                question + "\n" + answer for question, answer in zip(_QUESTIONS, answers))
            content = redact_text(content.replace(token, "<REDACTED>").replace(device, "<REDACTED>"))
            try:
                status, _, _ = _request(url, "POST", "/messages", {
                    "from_node": args.name, "to_node": witness, "kind": "status", "content": content}, token, transport=transport)
            except JoinError:
                if not args.json:
                    _print_onboard_next(args.name, args.gateway, token_path)
                    onboard_printed = True
                raise
            if not 200 <= status < 300:
                if not args.json:
                    _print_onboard_next(args.name, args.gateway, token_path)
                    onboard_printed = True
                raise JoinError("handshake send failed; credential remains saved, ratification pending", code="handshake_failed")
            print("Own-words handshake sent to " + witness + "; the witness must ratify separately.", flush=True)
        else:
            print("No interactive answers were supplied; no handshake was sent. Send your own answers to " + witness + ".", flush=True)
        print(f"Use explicit identity: swarph mesh peers --as {args.name} --gateway {shlex.quote(args.gateway.rstrip('/'))} --token-file {shlex.quote(str(token_path))}", flush=True)
        # Card #1700: name the gateway and token file, so the copied line ignores ambient MESH_GATEWAY_URL/TOKEN.
        _print_onboard_next(args.name, args.gateway, token_path)
        return 0
    except (JoinError, OSError, ValueError, KeyboardInterrupt, _Terminated) as exc:
        if isinstance(exc, JoinError):
            err_code = exc.code
            msg = str(exc)
        elif isinstance(exc, (KeyboardInterrupt, _Terminated)):
            err_code = "cancelled"
            msg = "local storage failure or cancellation; do not retry blindly; ask the operator to check any in-flight pickup"
        else:
            err_code = "storage_error"
            msg = "local storage failure or cancellation; do not retry blindly; ask the operator to check any in-flight pickup"
        kept = token_saved or existing_token
        if token_saved and token_path is not None and str(token_path) not in msg:
            msg += f"; credential kept at {token_path}"
        next_cmd = (
            _onboard_command(args.name, args.gateway, token_path)
            if kept and token_path is not None and args.gateway
            else None
        )
        if token:
            msg = msg.replace(token, "<REDACTED>")
            if next_cmd is not None:
                next_cmd = next_cmd.replace(token, "<REDACTED>")
        if device:
            msg = msg.replace(device, "<REDACTED>")
            if next_cmd is not None:
                next_cmd = next_cmd.replace(device, "<REDACTED>")
        if args.json:
            _emit_json({
                "event": "failed",
                "name": args.name,
                "gateway": args.gateway.rstrip("/") if args.gateway else "",
                "error": err_code,
                "message": msg,
                "credential_kept": kept,
                "token_file": str(token_path) if kept else None,
                "config_file": str(config_path) if config_saved else None,
                "next_command": next_cmd,
            })
        else:
            print("swarph join: " + msg, file=sys.stderr, flush=True)
            if next_cmd is not None and not onboard_printed:
                print("Next, on this machine:", file=sys.stderr, flush=True)
                print(next_cmd, file=sys.stderr, flush=True)
        return 1
    finally:
        try:
            for index, (path, fd, info) in enumerate(reservations):
                os.close(fd)
                if not (token_saved if index == 0 else config_saved):
                    _remove_ours(path, info)
        finally:
            if sigterm_installed:
                signal.signal(signal.SIGTERM, prior_sigterm)


def approve_join(args):
    from swarph_cli import tokens
    try:
        code = args.code.upper()
        if not _CODE.fullmatch(code) or (args.witness and not _NAME.fullmatch(args.witness)):
            raise JoinError("invalid approval code or witness")
        url, transport = _gateway(args.gateway or "", args.allow_unsafe_http)
        if transport == "tailnet_http":
            print("Transport: the tailnet's encrypted tunnel, not TLS.")
        elif transport == "loopback_http":
            print("Transport: local loopback HTTP (this machine only).")
        resolved = tokens.resolve_token(None, args.token_file, env_keys=("MESH_GATEWAY_TOKEN",),
                                        identity_is_explicit=False, allow_peer_token=False, secrets_path=None)
        if resolved is None or not resolved.token:
            raise JoinError("operator credential required; use --token-file")
        status, preview, _ = _request(url, "POST", "/join/requests/preview", {"user_code": code}, resolved.token, transport=transport)
        if status == 404 and preview.get("error") != "request_not_found":
            raise JoinError(
                "this server has no device join (HTTP 404 on /join/requests/preview); create the newcomer's token with `swarph onboard` instead",
                code="join_unsupported",
            )
        if status != 200 or preview.get("state") != "pending":
            raise JoinError("approval preview refused or request is no longer pending")
        if (not isinstance(preview.get("name"), str) or not _NEW_PEER.fullmatch(preview["name"])
                or not isinstance(preview.get("source"), str) or not 1 <= len(preview["source"]) <= 256
                or type(preview.get("expires_at")) not in (int, float)
                or not 0 < preview["expires_at"] < 1e12):
            raise JoinError("invalid approval preview; nothing changed")
        for field in ("name", "source", "expires_at"):
            print(field + ": " + sanitize_terminal(str(preview.get(field, "unknown"))).replace("\n", " ").replace("\r", " "))
        decision = "refuse" if args.refuse else "approve"
        if input("Confirm this code came from the intended client; type yes to " + decision + ": ").strip() != "yes":
            raise JoinError("decision cancelled; nothing changed")
        body = {"user_code": code, "decision": decision}
        if not args.refuse:
            body["witness"] = args.witness
        status, result, _ = _request(url, "POST", "/join/requests/decision", body, resolved.token, transport=transport)
        expected = "refused" if args.refuse else "approved"
        if status == 404 and result.get("error") != "request_not_found":
            raise JoinError(
                "this server has no device join (HTTP 404 on /join/requests/decision); create the newcomer's token with `swarph onboard` instead",
                code="join_unsupported",
            )
        if status != 200 or result.get("state") != expected:
            raise JoinError("decision refused; re-read the request before retrying")
        print("Request " + expected + ". No newcomer credential was received by this operator.")
        return 0
    except (JoinError, OSError, ValueError, EOFError, KeyboardInterrupt) as exc:
        print("swarph mesh approve: " + (str(exc) if isinstance(exc, JoinError) else "credential read failed or confirmation cancelled"), file=sys.stderr)
        return 1
