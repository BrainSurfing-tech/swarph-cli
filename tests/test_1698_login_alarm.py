"""Card #1698 Part 1: login-refusal and silent-session alarms (rework round 1)."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
import types
import urllib.error
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from swarph_cli import escalation, login_alarm, stall_alert
from swarph_cli.commands import mesh, monitor, watchdog

T0 = 1_760_000_000.0  # 2025-10-09T08:53:20Z


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _hhmmz(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%H:%MZ")


class _StubGateway:
    """In-memory stub gateway implementing only the endpoints used by tests."""

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.asks: list[dict] = []
        self.closes: list[dict] = []
        self.posts: list[tuple[str, dict]] = []
        self._next_id = 1
        gw = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, payload: dict, code: int = 200) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if "obligations?" in self.path:
                    want = "fallback_fired" if "status=fallback_fired" in self.path else "open"
                    self._reply({"obligations": [r for r in gw.rows if r["status"] == want]})
                    return
                if self.path.startswith("/peers"):
                    self._reply({"peers": [{"name": "cell-a"}, {"name": "peer-target"}, {"name": "peer-alt"}]})
                    return
                if self.path.startswith("/messages"):
                    self._reply({"messages": [], "unread": 0})
                    return
                self._reply({})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                gw.posts.append((self.path, body))
                if self.path.endswith("/ask"):
                    row = {
                        "id": gw._next_id,
                        "status": "open",
                        "holder": body.get("holder"),
                        "created_by": body.get("created_by"),
                        "accept": body.get("accept", ""),
                        "fallback_target": body.get("fallback_target"),
                    }
                    gw._next_id += 1
                    gw.rows.append(row)
                    gw.asks.append(body)
                    self._reply({"id": row["id"]})
                    return
                if self.path.endswith("/close"):
                    oid = int(self.path.rstrip("/").split("/")[-2])
                    for row in gw.rows:
                        if row["id"] == oid:
                            row["status"] = "closed"
                    gw.closes.append(body)
                    self._reply({})
                    return
                self._reply({})

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        self.url = f"http://127.0.0.1:{self._srv.server_port}"

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state_home"))
    for key in (
        escalation.ENV_TARGET,
        escalation.ENV_ALTERNATE,
        "CODEX_THREAD_ID",
        "GROK_SESSION_ID",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_SESSION_ID",
    ):
        monkeypatch.delenv(key, raising=False)
    escalation._SAID.clear()
    return home


@pytest.fixture
def gw(isolated):
    server = _StubGateway()
    yield server
    server.close()


def _write_jsonl(path: Path, records: list[dict | str], *, trailing_newline: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for i, rec in enumerate(records):
            line = rec if isinstance(rec, str) else json.dumps(rec)
            end = "\n" if (trailing_newline or i < len(records) - 1) else ""
            fh.write(line + end)
    return path


def _claude_refusal(ts: float, text: str = "Login expired · Run /login") -> dict:
    return {
        "type": "assistant",
        "isApiErrorMessage": True,
        "timestamp": _iso(ts),
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
    }


def _claude_good(ts: float, text: str = "ok") -> dict:
    return {
        "type": "assistant",
        "timestamp": _iso(ts),
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
    }


def _codex_complete(ts: float, err_msg: str | None = None) -> dict:
    payload: dict = {"type": "task_complete"}
    if err_msg is not None:
        payload["error"] = {"message": err_msg}
    return {"type": "event_msg", "timestamp": _iso(ts), "payload": payload}


def _grok_failure(ts: float, reason: str = "RefreshTokenRejected") -> dict:
    return {"ts": _iso(ts), "msg": "auth.permanent_failure.set", "ctx": {"reason": reason}}


def _grok_done(ts: float) -> dict:
    return {"ts": _iso(ts), "msg": "shell.handle_prompt.done", "ctx": {}}


def _write_claude_cell(name: str, sid: str, cwd: Path) -> None:
    cells = Path(os.environ["XDG_CONFIG_HOME"]) / "swarph" / "cells"
    cells.mkdir(parents=True, exist_ok=True)
    (cells / f"{name}.yaml").write_text(
        f"schema_version: v1\nname: {name}\nrole: {name}\nprovider: claude\ncwd: {cwd}\n",
        encoding="utf-8",
    )
    sidecar_dir = Path(os.environ["XDG_STATE_HOME"]) / "swarph" / "sessions"
    sidecar_dir.mkdir(parents=True, exist_ok=True)
    (sidecar_dir / f"{name}.session-id").write_text(sid + "\n", encoding="utf-8")


def _monitor_args(tmp_path: Path, self_name: str = "cell-a", **extra) -> argparse.Namespace:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    defaults = {
        "command": "status",
        "self_name": self_name,
        "state_dir": str(state_dir),
        "gateway": "http://127.0.0.1:1",
        "token_file": None,
        "deliver": ["pull"],
        "poll_s": 30,
        "wake_min_interval_s": 60,
        "replay_limit": 20,
        "foreground": False,
        "supervisor": None,
        "once": True,
        "recover_codex_pin": False,
        "json": False,
        "brief": False,
    }
    defaults.update(extra)
    return argparse.Namespace(**defaults)


# ── Point 1: escalation-gap warning (incl. fresh-subprocess gpt-ops #6) ──────

def test_point1_missing_target_warns_in_start_status_and_json(isolated, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(monitor, "_verify_self_is_registered", lambda *a, **k: (True, "registered"))
    monkeypatch.setattr(mesh, "_resolve_token", lambda *a, **k: "tok")
    monkeypatch.setattr(mesh, "_monitor_iteration", lambda state: None)

    expected = "warning: no other cell would be told on alert; set escalation_target in ~/.config/swarph/operator.json"
    monitor._cmd_status(_monitor_args(tmp_path, self_name="cell-a", json=False))
    assert expected in capsys.readouterr().out

    rc = monitor._cmd_start(_monitor_args(tmp_path, self_name="cell-a"))
    assert rc == 0
    err = capsys.readouterr().err
    assert expected in err
    assert "cell-a's" not in err and "owned by" not in err

    monitor._cmd_status(_monitor_args(tmp_path, self_name="cell-a", json=False))
    out = capsys.readouterr().out
    assert expected in out and "cell-a's" not in out

    monitor._cmd_status(_monitor_args(tmp_path, self_name="cell-a", json=True))
    assert json.loads(capsys.readouterr().out)["escalation_warning"] == expected


def test_point1_subprocess_single_warning_line(isolated, gw, tmp_path):
    """gpt-ops #6: fresh subprocess prints EXACTLY 1 warning line without target, 0 with target."""
    tok_file = tmp_path / "tok"
    tok_file.write_text("dummy-tok", encoding="utf-8")
    state_dir = tmp_path / "sub_state"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    env["HOME"] = str(isolated)
    env["XDG_CONFIG_HOME"] = os.environ["XDG_CONFIG_HOME"]
    env["XDG_STATE_HOME"] = os.environ["XDG_STATE_HOME"]
    env.pop(escalation.ENV_TARGET, None)
    env.pop(escalation.ENV_ALTERNATE, None)

    expected = "warning: no other cell would be told on alert; set escalation_target in ~/.config/swarph/operator.json"

    for args, expected_rc in (
        ([sys.executable, "-m", "swarph_cli", "monitor", "start", "--once", "--as", "cell-a",
          "--state-dir", str(state_dir), "--gateway", gw.url, "--token-file", str(tok_file), "--deliver", "pull"], 0),
        ([sys.executable, "-m", "swarph_cli", "monitor", "status", "--as", "cell-a", "--state-dir", str(state_dir)], 2),
    ):
        proc = subprocess.run(args, env=env, capture_output=True, text=True, timeout=20)
        assert proc.returncode == expected_rc, proc.stderr
        warn_lines = [ln for ln in (proc.stdout + "\n" + proc.stderr).splitlines() if "warning: no other cell" in ln or ("no " in ln and "routes nowhere" in ln)]
        assert warn_lines == [expected], f"got {warn_lines!r} for {args}"
        assert "cell-a" not in warn_lines[0]

    env[escalation.ENV_TARGET] = "peer-target"
    for args, expected_rc in (
        ([sys.executable, "-m", "swarph_cli", "monitor", "start", "--once", "--as", "cell-a",
          "--state-dir", str(state_dir), "--gateway", gw.url, "--token-file", str(tok_file), "--deliver", "pull"], 0),
        ([sys.executable, "-m", "swarph_cli", "monitor", "status", "--as", "cell-a", "--state-dir", str(state_dir)], 2),
    ):
        proc = subprocess.run(args, env=env, capture_output=True, text=True, timeout=20)
        assert proc.returncode == expected_rc, proc.stderr
        warn_lines = [ln for ln in (proc.stdout + "\n" + proc.stderr).splitlines() if "warning: no other cell" in ln]
        assert warn_lines == []


def test_point1_missing_alternate_when_self_is_target(isolated, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv(escalation.ENV_TARGET, "cell-a")
    warn = login_alarm.escalation_gap_warning("cell-a")
    assert warn == (
        "warning: no other cell would be told on alert; set escalation_alternate in ~/.config/swarph/operator.json"
    )
    assert "\n" not in warn and "cell-a" not in warn
    monkeypatch.setenv(escalation.ENV_ALTERNATE, "peer-alt")
    assert login_alarm.escalation_gap_warning("cell-a") is None
    monkeypatch.setattr(mesh, "pidfile_status", lambda p: ("live_ours", {"pid": os.getpid(), "sinks": ["pull"]}))
    monitor._cmd_status(_monitor_args(tmp_path, self_name="cell-a", json=True))
    assert json.loads(capsys.readouterr().out)["escalation_warning"] is None


def test_point1_live_ours_start_stays_completely_quiet(isolated, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(mesh, "pidfile_status", lambda p: ("live_ours", {"pid": os.getpid()}))
    rc = monitor._cmd_start(_monitor_args(tmp_path, self_name="cell-a"))
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


# ── Strict file boundaries, symlinks & no env-var guessing (gpt-ops #1) ──────

def test_safe_id_rejects_traversal_wildcards_and_whitespace():
    for bad in ("", "../x", "a/b", "a\\b", "a..b", "a*b", "a?b", "a[0]", "a b", " a", "a\n", "x" * 129, "-lead", None):
        assert login_alarm._is_safe_id(bad) is False, f"should reject {bad!r}"
    assert login_alarm._is_safe_id("11111111-2222-3333-4444-555555555555") is True
    assert login_alarm._is_safe_id("muse_sess.1") is True


def test_file_boundaries_and_symlinks_rejected(isolated, tmp_path):
    outside = tmp_path / "outside.jsonl"
    _write_jsonl(outside, [_claude_refusal(T0), _claude_refusal(T0 + 60)])

    # Codex: strict YYYY/MM/DD/rollout-*-<id>.jsonl, reject prefix collision / non-dated / symlinks
    tid = "11111111-2222-3333-4444-555555555555"
    codex_root = isolated / ".codex" / "sessions"
    non_dated = codex_root / f"rollout-2026-{tid}.jsonl"
    _write_jsonl(non_dated, [_codex_complete(T0, "Your access token could not be refreshed")])
    prefix_collide = codex_root / "2026" / "12" / "09" / f"rollout-2026-x{tid}.jsonl"
    _write_jsonl(prefix_collide, [_codex_complete(T0, "Your access token could not be refreshed")])
    assert login_alarm.codex_session_path(tid, home=isolated) is None

    if hasattr(os, "symlink"):
        sym_file = codex_root / "2026" / "12" / "09" / f"rollout-2026-{tid}.jsonl"
        os.symlink(outside, sym_file)
        assert login_alarm.codex_session_path(tid, home=isolated) is None
        sym_file.unlink()

        sym_day = codex_root / "2026" / "12" / "10"
        real_day = tmp_path / "real_day"
        _write_jsonl(real_day / f"rollout-2026-{tid}.jsonl", [])
        os.symlink(real_day, sym_day)
        assert login_alarm.codex_session_path(tid, home=isolated) is None

    good_codex = codex_root / "2026" / "12" / "09" / f"rollout-2026-{tid}.jsonl"
    _write_jsonl(good_codex, [_codex_complete(T0, "Your access token could not be refreshed")])
    assert login_alarm.codex_session_path(tid, home=isolated) == good_codex

    # Claude: reject symlinked file & symlinked project dir
    csid = "claude-s1"
    claude_root = isolated / ".claude" / "projects"
    if hasattr(os, "symlink"):
        proj = claude_root / "proj"
        proj.mkdir(parents=True)
        os.symlink(outside, proj / f"{csid}.jsonl")
        assert login_alarm.claude_session_path(csid, home=isolated) is None
        (proj / f"{csid}.jsonl").unlink()
        real_proj = tmp_path / "real_proj"
        _write_jsonl(real_proj / f"{csid}.jsonl", [_claude_refusal(T0)])
        os.symlink(real_proj, claude_root / "sym_proj")
        assert login_alarm.claude_session_path(csid, home=isolated) is None

    # Grok: reject symlinked file / logs dir / grok_home
    if hasattr(os, "symlink"):
        grok_home = tmp_path / "grok_test"
        logs_dir = grok_home / "logs"
        logs_dir.mkdir(parents=True)
        os.symlink(outside, logs_dir / "unified.jsonl")
        assert login_alarm.scan_grok_log(logs_dir / "unified.jsonl", root=grok_home).readable is False
        (logs_dir / "unified.jsonl").unlink()
        logs_dir.rmdir()
        real_logs = tmp_path / "real_logs"
        _write_jsonl(real_logs / "unified.jsonl", [_grok_failure(T0)])
        os.symlink(real_logs, logs_dir)
        assert login_alarm.scan_grok_log(logs_dir / "unified.jsonl", root=grok_home).readable is False
        sym_home = tmp_path / "sym_grok_home"
        os.symlink(grok_home, sym_home)
        assert login_alarm.scan_grok_log(sym_home / "logs" / "unified.jsonl", root=sym_home).readable is False

    # Muse: exact YYYY/MM/DD/<sid>/session.jsonl only, reject non-dated & symlinks
    msid = "muse-sess-1"
    muse_root = isolated / ".local" / "share" / "muse" / "sessions"
    _write_jsonl(muse_root / "a" / "b" / "c" / msid / "session.jsonl", ["x"])
    assert login_alarm.muse_session_path(msid, home=isolated) is None
    if hasattr(os, "symlink"):
        dd = muse_root / "2026" / "12" / "09" / msid
        dd.mkdir(parents=True)
        os.symlink(outside, dd / "session.jsonl")
        assert login_alarm.muse_session_path(msid, home=isolated) is None
        (dd / "session.jsonl").unlink()
    good_muse = muse_root / "2026" / "12" / "09" / msid / "session.jsonl"
    _write_jsonl(good_muse, ["ok"])
    assert login_alarm.muse_session_path(msid, home=isolated) == good_muse


def test_ambient_env_vars_ignored_without_sink_or_cell_yaml(isolated, monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_THREAD_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "claude-env")
    monkeypatch.setenv("GROK_SESSION_ID", "grok-env")
    _write_jsonl(
        isolated / ".codex" / "sessions" / "2026" / "12" / "09" / "rollout-2026-11111111-2222-3333-4444-555555555555.jsonl",
        [_codex_complete(T0, "Your access token could not be refreshed")],
    )
    _write_jsonl(isolated / ".claude" / "projects" / "proj" / "claude-env.jsonl", [_claude_refusal(T0)])
    _write_jsonl(isolated / ".grok" / "logs" / "unified.jsonl", [_grok_failure(T0)])

    state = mesh.MonitorState(
        self_name="no-yaml-cell", state_dir=tmp_path / "st", gateway="http://127.0.0.1:1",
        token="tok", sinks=[mesh.PullSink()], poll_s=30, min_interval_s=0,
    )
    assert login_alarm.resolve_point2_source(state) is None


# ── Point 2: Claude Code (routed per L1) ─────────────────────────────────────

def test_claude_two_refusals_alert_and_good_answer_closes(isolated, gw, monkeypatch, tmp_path):
    monkeypatch.setenv(escalation.ENV_TARGET, "peer-target")
    monkeypatch.setattr(watchdog, "_gateway_unread_count", lambda *a, **k: 2)
    sid = "claude-s1"
    _write_claude_cell("cell-a", sid, tmp_path)
    sess = isolated / ".claude" / "projects" / "proj" / f"{sid}.jsonl"
    _write_jsonl(sess, [
        _claude_refusal(T0, "Login expired"),
        _claude_refusal(T0 + 60, "Anthropic profile login expired: run login"),
    ])

    state = mesh.MonitorState(
        self_name="cell-a", state_dir=tmp_path / "state", gateway=gw.url,
        token="tok", sinks=[mesh.PullSink()], poll_s=30, min_interval_s=0,
    )
    mesh._monitor_deliver(state)
    mesh._monitor_deliver(state)

    assert len(gw.asks) == 1
    assert gw.asks[0]["holder"] == "peer-target"  # L1: always routed
    assert f"the login is refused since {_hhmmz(T0)}" in gw.asks[0]["what"]
    assert "Anthropic profile login expired" not in gw.asks[0]["what"]

    with open(sess, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_claude_good(T0 + 120)) + "\n")
    mesh._monitor_deliver(state)
    assert len(gw.closes) == 1
    assert all(r["status"] == "closed" for r in gw.rows)


def test_claude_non_error_text_and_invalid_request_do_not_alert(tmp_path):
    sess = _write_jsonl(tmp_path / "c.jsonl", [
        {"type": "user", "timestamp": _iso(T0), "message": {"content": "Login expired"}},
        _claude_good(T0 + 10, "Login expired is what users see"),
        {"type": "assistant", "timestamp": _iso(T0 + 20), "error": "invalid_request",
         "message": {"content": [{"type": "text", "text": "Login expired"}]}},
        {"type": "assistant", "isApiErrorMessage": True, "error": "invalid_request",
         "timestamp": _iso(T0 + 30),
         "message": {"content": [{"type": "text", "text": "bad parameter"}]}},
        {"type": "assistant", "isApiErrorMessage": True, "error": "invalid_request",
         "timestamp": _iso(T0 + 32),
         "message": {"content": [{"type": "text", "text": "  Login expired · Run /login"}]}},
        {"type": "assistant", "isApiErrorMessage": True, "error": "invalid_request",
         "timestamp": _iso(T0 + 34),
         "message": {"content": [{"type": "text", "text": "\tAnthropic profile login expired · Run /login"}]}},
    ])
    res = login_alarm.scan_claude_session(sess)
    assert res.refusal_count == 0 and res.consecutive_refusals == 0 and res.active is False


def test_claude_synthetic_model_neither_good_nor_refusal(tmp_path):
    """B5: Claude message.model=='<synthetic>' never clears refusals, nor creates fake refusals."""
    sess = _write_jsonl(tmp_path / "syn.jsonl", [
        {
            "type": "assistant", "isApiErrorMessage": True, "error": "invalid_request",
            "timestamp": _iso(T0),
            "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "Login expired · Run /login"}]},
        },
        {
            "type": "assistant", "isApiErrorMessage": True, "error": "invalid_request",
            "timestamp": _iso(T0 + 20),
            "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "Login expired · Run /login"}]},
        },
        {
            "type": "assistant", "timestamp": _iso(T0 + 40),
            "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "No response requested."}]},
        },
        {
            "type": "assistant", "timestamp": _iso(T0 + 50),
            "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "Login expired"}]},
        },
    ])
    res = login_alarm.scan_claude_session(sess)
    assert res.refusal_count == 2 and res.consecutive_refusals == 2 and res.active is True
    assert res.last_event_kind == "refusal"

    with open(sess, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_claude_good(T0 + 60, "real assistant answer")) + "\n")
    res2 = login_alarm.scan_claude_session(sess)
    assert res2.consecutive_refusals == 0 and res2.active is False and res2.last_event_kind == "good"


def test_claude_refusal_good_refusal_does_not_alert(tmp_path):
    sess = _write_jsonl(tmp_path / "c.jsonl", [_claude_refusal(T0), _claude_good(T0 + 30), _claude_refusal(T0 + 60)])
    res = login_alarm.scan_claude_session(sess)
    assert res.refusal_count == 2 and res.consecutive_refusals == 1 and res.active is False


# ── Point 2: Codex prefix (140039, gpt-ops #4) ───────────────────────────────

def test_codex_22_refusals_one_crossing_and_good_turn_resets(isolated, gw, monkeypatch, tmp_path):
    monkeypatch.setenv(escalation.ENV_TARGET, "peer-target")
    thread_id = "11111111-2222-3333-4444-555555555555"
    sess = isolated / ".codex" / "sessions" / "2026" / "12" / "09" / f"rollout-2026-{thread_id}.jsonl"
    _write_jsonl(sess, [_codex_complete(T0 + i * 10, "Your access token could not be refreshed. Please log in again.") for i in range(22)])

    res = login_alarm.scan_codex_session(sess)
    assert res.refusal_count == 22 and res.consecutive_refusals == 22 and res.threshold_crossings == 1 and res.active is True

    monkeypatch.setattr(watchdog, "_gateway_unread_count", lambda *a, **k: 1)
    sink = mesh.CodexSink(thread_id)
    state = mesh.MonitorState(
        self_name="cell-a", state_dir=tmp_path / "state", gateway=gw.url,
        token="tok", sinks=[sink], poll_s=30, min_interval_s=0,
    )
    mesh._monitor_deliver(state)
    mesh._monitor_deliver(state)
    assert len(gw.asks) == 1
    assert gw.asks[0]["holder"] == "peer-target"
    assert f"the login is refused since {_hhmmz(T0)}" in gw.asks[0]["what"]
    assert "access token" not in gw.asks[0]["what"].lower()

    with open(sess, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_codex_complete(T0 + 300, None)) + "\n")
    mesh._monitor_deliver(state)
    assert len(gw.closes) == 1


def test_codex_prefix_only_and_overflow_timestamp(tmp_path):
    sentences = [
        "Your access token could not be refreshed because your refresh token was expired.",
        "Your access token could not be refreshed because your refresh token was already used.",
        "Your access token could not be refreshed because your refresh token was revoked.",
        "Your access token could not be refreshed. Please log out and sign in again.",
        "Your access token could not be refreshed because the token endpoint returned 401.",
    ]
    sess = _write_jsonl(tmp_path / "prefix.jsonl", [_codex_complete(T0 + i * 10, s) for i, s in enumerate(sentences)])
    res = login_alarm.scan_codex_session(sess)
    assert res.refusal_count == 5 and res.consecutive_refusals == 5 and res.active is True

    neg = _write_jsonl(tmp_path / "neg.jsonl", [
        _codex_complete(T0, "No authentication required for this request"),
        _codex_complete(T0 + 10, "Wrapper: Your access token could not be refreshed"),
        _codex_complete(T0 + 12, "  Your access token could not be refreshed because your refresh token was revoked."),
        _codex_complete(T0 + 15, "\tYour access token could not be refreshed because your refresh token was revoked."),
        _codex_complete(T0 + 20, "429 rate limit exceeded"),
        _codex_complete(T0 + 30, "invalid_grant"),
        {"type": "event_msg", "timestamp": 10**30, "payload": {"type": "task_complete", "error": {"message": sentences[0]}}},
    ])
    res_neg = login_alarm.scan_codex_session(neg)
    assert res_neg.refusal_count == 1
    assert res_neg.last_event_ts is None
    assert login_alarm._parse_ts(10**30) is None
    assert login_alarm._parse_ts(-1) is None
    assert login_alarm._parse_ts(True) is None
    assert login_alarm._parse_ts(float("inf")) is None
    assert login_alarm._fmt_hhmmz(10**30) == "unknown"


# ── Point 2: Grok threshold=1, good answer closes, oidc never parsed ─────────

def test_grok_single_refusal_alerts_routed_skips_oidc_and_done_closes(
    isolated, gw, monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv(escalation.ENV_TARGET, "peer-target")
    monkeypatch.setattr(watchdog, "_gateway_unread_count", lambda *a, **k: 1)

    canary_cid = "".join(("cid", "_", "1698", "_", "canary"))
    canary_part = "".join(("rt", "_", "prefix", "_", "9999"))
    rtok_key = "_".join(("refresh", "token"))
    grok_home = isolated / ".grok"
    log_path = grok_home / "logs" / "unified.jsonl"
    _write_jsonl(log_path, [
        {"ts": _iso(T0 - 1), "msg": "oidc try_refresh_pure terminal error",
         "ctx": {"client_id": canary_cid, rtok_key: canary_part}},
        _grok_failure(T0),
        {"ts": _iso(T0 + 70), "msg": "user.message", "ctx": {"text": "RefreshTokenRejected"}},
    ])

    parsed_lines: list[str] = []
    real_loads = json.loads

    def spy_loads(s, *args, **kwargs):
        parsed_lines.append(str(s))
        return real_loads(s, *args, **kwargs)

    monkeypatch.setattr(login_alarm.json, "loads", spy_loads)
    res = login_alarm.scan_grok_log(log_path, root=grok_home)
    assert res.refusal_count == 1 and res.threshold == 1 and res.active is True
    assert all("oidc try_refresh_pure" not in ln for ln in parsed_lines)
    assert all(canary_cid not in ln and canary_part not in ln for ln in parsed_lines)
    monkeypatch.setattr(login_alarm.json, "loads", real_loads)

    state_dir = tmp_path / "state"
    sink = mesh.GrokLeaderSink(str(grok_home))
    state = mesh.MonitorState(
        self_name="cell-a", state_dir=state_dir, gateway=gw.url,
        token="tok", sinks=[sink], poll_s=30, min_interval_s=0,
    )
    login_alarm.check_monitor_alarms(state, now=T0 + 5, unread=1)
    assert len(gw.asks) == 1
    assert gw.asks[0]["holder"] == "peer-target"  # L1: routed
    assert f"the login is refused since {_hhmmz(T0)}" in gw.asks[0]["what"]

    # Drain (unread == 0) does NOT close a login alert while refusal stands
    login_alarm.check_monitor_alarms(state, now=T0 + 35, unread=0)
    assert len(gw.closes) == 0

    # shell.handle_prompt.done closes the row
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_grok_done(T0 + 60)) + "\n")
    login_alarm.check_monitor_alarms(state, now=T0 + 65, unread=1)
    assert len(gw.closes) == 1

    captured = capsys.readouterr()
    ledgers_text = (state_dir / "ledgers.json").read_text(encoding="utf-8") if (state_dir / "ledgers.json").exists() else ""
    blob = json.dumps(gw.asks) + captured.out + captured.err + ledgers_text
    assert canary_cid not in blob and canary_part not in blob


def test_unreadable_or_empty_tail_is_noop_when_alert_open(isolated, gw, monkeypatch, tmp_path):
    """gpt-ops #3 / 140041: unreadable/incomplete/empty tail never closes or double-opens."""
    monkeypatch.setenv(escalation.ENV_TARGET, "peer-target")
    sid = "claude-u1"
    _write_claude_cell("cell-a", sid, tmp_path)
    sess = isolated / ".claude" / "projects" / "proj" / f"{sid}.jsonl"
    sess.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(_claude_refusal(T0)) + "\n" + json.dumps(_claude_refusal(T0 + 30)) + "\n"
    sess.write_text(content, encoding="utf-8")

    state = mesh.MonitorState(
        self_name="cell-a", state_dir=tmp_path / "state", gateway=gw.url,
        token="tok", sinks=[mesh.PullSink()], poll_s=30, min_interval_s=0,
    )
    login_alarm.check_monitor_alarms(state, now=T0 + 40, unread=1)
    assert len(gw.asks) == 1 and len(gw.closes) == 0

    if sys.platform != "win32" and hasattr(os, "geteuid") and os.geteuid() != 0:
        sess.chmod(0o000)
        try:
            login_alarm.check_monitor_alarms(state, now=T0 + 70, unread=1)
        finally:
            sess.chmod(0o600)
        assert len(gw.asks) == 1 and len(gw.closes) == 0

    # Empty tail & incomplete line
    sess.write_text("", encoding="utf-8")
    login_alarm.check_monitor_alarms(state, now=T0 + 100, unread=1)
    sess.write_text(json.dumps(_claude_good(T0 + 110)), encoding="utf-8")  # no trailing newline
    login_alarm.check_monitor_alarms(state, now=T0 + 120, unread=1)
    assert len(gw.asks) == 1 and len(gw.closes) == 0

    # Restore original refusals -> still 1 open, 0 closes, 0 duplicate opens
    sess.write_text(content, encoding="utf-8")
    login_alarm.check_monitor_alarms(state, now=T0 + 150, unread=1)
    assert len(gw.asks) == 1 and len(gw.closes) == 0


def test_complete_lines_only_ignores_missing_trailing_newline(tmp_path):
    sess = _write_jsonl(
        tmp_path / "partial.jsonl",
        [_claude_refusal(T0), _claude_refusal(T0 + 30)],
        trailing_newline=False,
    )
    res = login_alarm.scan_claude_session(sess)
    assert res.refusal_count == 1 and res.active is False


def test_antigravity_cli_log_never_read_or_alerted(isolated, gw, tmp_path):
    cli_log = isolated / ".gemini" / "cli-1.log"
    cli_log.parent.mkdir(parents=True)
    cli_log.write_text("You are not logged into Antigravity.\n" * 5, encoding="utf-8")
    state = mesh.MonitorState(
        self_name="cell-a", state_dir=tmp_path / "state", gateway=gw.url,
        token="tok", sinks=[mesh.PullSink()], poll_s=30, min_interval_s=0,
    )
    assert login_alarm.resolve_point2_source(state) is None
    login_alarm.check_monitor_alarms(state, now=T0, unread=2)
    assert gw.asks == []


# ── Point 3: silent fixed-session targets + growth anchor (gpt-ops #2) ───────

def test_point3_codex_silent_session_alerts_at_30m_and_closes_on_growth(isolated, gw, monkeypatch, tmp_path):
    monkeypatch.setenv(escalation.ENV_TARGET, "peer-target")
    thread_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    sess = isolated / ".codex" / "sessions" / "2026" / "12" / "09" / f"rollout-{thread_id}.jsonl"
    sess.parent.mkdir(parents=True)
    sess.write_text('{"type":"session_meta"}\n', encoding="utf-8")
    os.utime(sess, (T0 - 60, T0 - 60))

    sink = mesh.CodexSink(thread_id)
    state = mesh.MonitorState(
        self_name="cell-a", state_dir=tmp_path / "state", gateway=gw.url,
        token="tok", sinks=[sink], poll_s=30, min_interval_s=0,
    )
    led = state.ledger(sink.name)
    led["wake_outstanding"] = True
    led["last_wake_injected_at"] = T0

    login_alarm.check_monitor_alarms(state, now=T0 + 60, unread=1)
    login_alarm.check_monitor_alarms(state, now=T0 + 1799, unread=1)
    assert gw.asks == []
    login_alarm.check_monitor_alarms(state, now=T0 + 1800, unread=1)
    login_alarm.check_monitor_alarms(state, now=T0 + 1860, unread=1)
    assert len(gw.asks) == 1
    assert gw.asks[0]["holder"] == "peer-target"
    assert f"messages go to a session that gives no sign since {_hhmmz(T0)}" in gw.asks[0]["what"]

    with open(sess, "a", encoding="utf-8") as fh:
        fh.write('{"type":"event_msg","payload":{"type":"agent_message"}}\n')
    login_alarm.check_monitor_alarms(state, now=T0 + 1900, unread=1)
    assert len(gw.closes) == 1


def test_point3_growth_resets_anchor_not_stale_wake(isolated, gw, monkeypatch, tmp_path):
    """gpt-ops #2: wake t=1000, growth t=2799, polls t=2800/2801 -> NO alert until t=4599."""
    monkeypatch.setenv(escalation.ENV_TARGET, "peer-target")
    thread_id = "cccccccc-dddd-eeee-ffff-000000000000"
    sess = isolated / ".codex" / "sessions" / "2026" / "12" / "09" / f"rollout-{thread_id}.jsonl"
    sess.parent.mkdir(parents=True)
    sess.write_text('{"type":"session_meta"}\n', encoding="utf-8")
    os.utime(sess, (900.0, 900.0))

    sink = mesh.CodexSink(thread_id)
    state = mesh.MonitorState(
        self_name="cell-a", state_dir=tmp_path / "state", gateway=gw.url,
        token="tok", sinks=[sink], poll_s=30, min_interval_s=0,
    )
    led = state.ledger(sink.name)
    led["wake_outstanding"] = True
    led["last_wake_injected_at"] = 1000.0

    login_alarm.check_monitor_alarms(state, now=1060.0, unread=1)
    with open(sess, "a", encoding="utf-8") as fh:
        fh.write('{"type":"event_msg"}\n')
    login_alarm.check_monitor_alarms(state, now=2799.0, unread=1)
    login_alarm.check_monitor_alarms(state, now=2800.0, unread=1)
    login_alarm.check_monitor_alarms(state, now=2801.0, unread=1)
    login_alarm.check_monitor_alarms(state, now=4598.0, unread=1)
    assert gw.asks == []

    login_alarm.check_monitor_alarms(state, now=4599.0, unread=1)
    assert len(gw.asks) == 1
    assert gw.asks[0]["holder"] == "peer-target"
    assert f"since {_hhmmz(2799.0)}" in gw.asks[0]["what"]


def test_point3_codex_deliver_end_to_end_attaches_note_once(isolated, gw, monkeypatch, tmp_path):
    monkeypatch.setenv(escalation.ENV_TARGET, "peer-target")
    thread_id = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
    sess = isolated / ".codex" / "sessions" / "2026" / "12" / "09" / f"rollout-{thread_id}.jsonl"
    sess.parent.mkdir(parents=True)
    sess.write_text('{"type":"session_meta"}\n', encoding="utf-8")
    os.utime(sess, (T0 - 60, T0 - 60))

    clock = {"now": T0}
    monkeypatch.setattr(mesh, "time", types.SimpleNamespace(
        time=lambda: clock["now"], monotonic=lambda: clock["now"], sleep=lambda s: None))
    monkeypatch.setattr(watchdog, "_gateway_unread_count", lambda *a, **k: 3)
    monkeypatch.setattr(mesh, "_codex_send", lambda th, text: (True, ""))

    sink = mesh.CodexSink(thread_id)
    state = mesh.MonitorState(
        self_name="cell-a", state_dir=tmp_path / "state", gateway=gw.url,
        token="tok", sinks=[sink], poll_s=30, min_interval_s=0,
    )
    msg_id = 1
    for t in range(0, 1861, 30):
        clock["now"] = T0 + t
        if t % 120 == 0:
            mesh._log_dm(state, {"id": msg_id, "from_node": "peer-target", "to_node": "cell-a",
                                 "kind": "question", "content": f"m{msg_id}"})
            state.observed["last_msg_id"] = msg_id
            msg_id += 1
        mesh._monitor_deliver(state)

    assert len(gw.asks) == 1
    assert gw.asks[0]["holder"] == "peer-target"
    assert f"messages go to a session that gives no sign since {_hhmmz(T0)}" in gw.asks[0]["what"]


def test_point2_claude_cell_yaml_sidecar_resolution(isolated, tmp_path):
    sid = "12345678-1234-1234-1234-1234567890ab"
    _write_claude_cell("cell-claude", sid, tmp_path)
    sess = isolated / ".claude" / "projects" / "proj" / f"{sid}.jsonl"
    _write_jsonl(sess, [_claude_refusal(T0)])
    state = mesh.MonitorState(
        self_name="cell-claude", state_dir=tmp_path / "st", gateway="http://127.0.0.1:1",
        token="tok", sinks=[mesh.PullSink()], poll_s=30, min_interval_s=0,
    )
    assert login_alarm.resolve_point2_source(state) == ("claude", sess)


def test_point3_muse_growth_before_30m_and_routed_alert(isolated, gw, monkeypatch, tmp_path):
    monkeypatch.setenv(escalation.ENV_TARGET, "peer-target")
    sid = "muse-sess-1"
    sess = isolated / ".local" / "share" / "muse" / "sessions" / "2026" / "12" / "09" / sid / "session.jsonl"
    sess.parent.mkdir(parents=True)
    sess.write_text("line1\n", encoding="utf-8")
    os.utime(sess, (T0 - 60, T0 - 60))

    sink = mesh.MuseSink(sid)
    state = mesh.MonitorState(
        self_name="cell-a", state_dir=tmp_path / "state", gateway=gw.url,
        token="tok", sinks=[sink], poll_s=30, min_interval_s=0,
    )
    led = state.ledger(sink.name)
    led["last_delivery_at"] = T0

    login_alarm.check_monitor_alarms(state, now=T0 + 60, unread=1)
    with open(sess, "a", encoding="utf-8") as fh:
        fh.write("line2\n")
    login_alarm.check_monitor_alarms(state, now=T0 + 1700, unread=1)
    login_alarm.check_monitor_alarms(state, now=T0 + 2500, unread=1)
    assert gw.asks == []
    # A new delivery with no further growth alerts routed after 30 minutes
    led["last_delivery_at"] = T0 + 2600
    login_alarm.check_monitor_alarms(state, now=T0 + 2600, unread=1)
    assert gw.asks == []
    login_alarm.check_monitor_alarms(state, now=T0 + 4400, unread=1)
    assert len(gw.asks) == 1 and gw.asks[0]["holder"] == "peer-target"  # L1: routed


def test_point3_excludes_grok_leader_sink(isolated, tmp_path):
    sink = mesh.GrokLeaderSink(str(isolated / ".grok"))
    state = mesh.MonitorState(
        self_name="cell-a", state_dir=tmp_path / "state", gateway="http://127.0.0.1:1",
        token="tok", sinks=[sink], poll_s=30, min_interval_s=0,
    )
    assert login_alarm.resolve_point3_sinks(state) == []


# ── L2 performance: <=1 dir scan, 0 extra unread calls, <=256 KiB reads ──────

def test_l2_100_idle_polls_cache_paths_and_skip_unread(isolated, gw, monkeypatch, tmp_path):
    monkeypatch.setenv(escalation.ENV_TARGET, "peer-target")
    thread_id = "dddddddd-eeee-ffff-0000-111111111111"
    sess = isolated / ".codex" / "sessions" / "2026" / "12" / "09" / f"rollout-{thread_id}.jsonl"
    _write_jsonl(sess, [_codex_complete(T0, None)])

    scandir_calls = 0
    real_scandir = os.scandir

    def spy_scandir(p):
        nonlocal scandir_calls
        scandir_calls += 1
        return real_scandir(p)

    finder_calls = 0
    real_codex_finder = login_alarm.codex_session_path

    def spy_finder(tid, home=None):
        nonlocal finder_calls
        finder_calls += 1
        return real_codex_finder(tid, home=home)

    unread_calls = 0

    def spy_unread():
        nonlocal unread_calls
        unread_calls += 1
        return 0

    monkeypatch.setattr(login_alarm.os, "scandir", spy_scandir)
    monkeypatch.setattr(login_alarm, "codex_session_path", spy_finder)
    sink = mesh.CodexSink(thread_id)
    state = mesh.MonitorState(
        self_name="cell-a", state_dir=tmp_path / "state", gateway=gw.url,
        token="tok", sinks=[sink], poll_s=30, min_interval_s=0,
    )
    for i in range(100):
        login_alarm.check_monitor_alarms(state, now=T0 + i * 30, unread=None, get_unread=spy_unread)

    # Poll 1 resolves Codex once across Point 2 and Point 3 (4 scandirs); next 99 polls do 0.
    assert finder_calls == 1
    assert scandir_calls == 4
    assert unread_calls == 0
    assert gw.asks == []


# ── Edge cases & 256 KiB bound ───────────────────────────────────────────────

def test_tail_reader_edge_cases_and_200mb_sparse_file(tmp_path, monkeypatch):
    assert login_alarm._read_tail_lines(tmp_path / "missing.jsonl") is None
    assert login_alarm._read_tail_lines(tmp_path) is None
    if sys.platform != "win32" and hasattr(os, "geteuid") and os.geteuid() != 0:
        unreadable = tmp_path / "unreadable.jsonl"
        unreadable.write_text("hi\n", encoding="utf-8")
        unreadable.chmod(0o000)
        try:
            assert login_alarm._read_tail_lines(unreadable) is None
        finally:
            unreadable.chmod(0o600)

    small = tmp_path / "small.jsonl"
    content = (
        json.dumps(_claude_refusal(T0)) + "\n"
        + json.dumps(_claude_refusal(T0 + 30)) + "\n"
        + '{"type":"assistant","truncated'
    )
    small.write_text(content, encoding="utf-8")
    lines = login_alarm._read_tail_lines(small, max_bytes=len(content.encode()) - 10)
    assert len(lines) == 1  # partial leading line AND incomplete trailing line both dropped
    res = login_alarm.scan_claude_session(small)
    assert res.refusal_count == 2 and res.active is True

    sparse = tmp_path / "sparse-200mb.jsonl"
    with open(sparse, "wb") as fh:
        fh.seek(200 * 1024 * 1024)
        fh.write(b"\n")
        fh.write((json.dumps(_claude_refusal(T0)) + "\n").encode("utf-8"))
        fh.write((json.dumps(_claude_refusal(T0 + 60)) + "\n").encode("utf-8"))

    t_start = time.monotonic()
    res = login_alarm.scan_claude_session(sparse)
    assert (time.monotonic() - t_start) < 0.5
    assert res.refusal_count == 2 and res.active is True

    bytes_read = 0
    real_open_nofollow = login_alarm._open_regular_nofollow

    class _CountingFile:
        def __init__(self, f):
            self._f = f

        def seek(self, *a, **k):
            return self._f.seek(*a, **k)

        def tell(self):
            return self._f.tell()

        def read(self, n=-1):
            nonlocal bytes_read
            data = self._f.read(n)
            bytes_read += len(data)
            return data

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return self._f.__exit__(*a)

    monkeypatch.setattr(login_alarm, "_open_regular_nofollow", lambda p, root=None: _CountingFile(real_open_nofollow(p, root)))
    login_alarm._read_tail_lines(sparse)
    assert 0 < bytes_read <= login_alarm.TAIL_MAX_BYTES

    expected_ns = datetime(2026, 12, 9, 10, 28, 1, 123456, tzinfo=timezone.utc).timestamp()
    assert login_alarm._parse_ts("2026-12-09T10:28:01.123456789Z") == pytest.approx(expected_ns, abs=1e-4)


def test_login_rollover_to_single_refusal_does_not_close_or_reopen(isolated, gw, monkeypatch, tmp_path):
    monkeypatch.setenv(escalation.ENV_TARGET, "peer-target")
    thread_id = "eeeeeeee-1111-2222-3333-444444444444"
    msg = "Your access token could not be refreshed because your refresh token was revoked."
    sess = isolated / ".codex" / "sessions" / "2026" / "12" / "09" / f"rollout-{thread_id}.jsonl"
    _write_jsonl(sess, [_codex_complete(T0, msg), _codex_complete(T0 + 30, msg)])

    state = mesh.MonitorState(
        self_name="cell-a", state_dir=tmp_path / "state", gateway=gw.url,
        token="tok", sinks=[mesh.CodexSink(thread_id)], poll_s=30, min_interval_s=0,
    )
    login_alarm.check_monitor_alarms(state, now=T0 + 60, unread=1)
    assert len(gw.asks) == 1 and gw.closes == []

    # Push earlier refusals out of the 256 KiB tail, leaving only 1 refusal -> must stay open!
    with open(sess, "a", encoding="utf-8") as fh:
        fh.write("{}\n" * 90000)
        fh.write(json.dumps(_codex_complete(T0 + 120, msg)) + "\n")
    login_alarm.check_monitor_alarms(state, now=T0 + 150, unread=1)
    assert len(gw.asks) == 1 and gw.closes == []

    # Another refusal still does not reopen or close the active alert.
    with open(sess, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_codex_complete(T0 + 180, msg)) + "\n")
    login_alarm.check_monitor_alarms(state, now=T0 + 210, unread=1)
    assert len(gw.asks) == 1 and gw.closes == []

    # Push all events out of the 256 KiB tail -> 0 events still must not close without recovery.
    with open(sess, "a", encoding="utf-8") as fh:
        fh.write("{}\n" * 90000)
    login_alarm.check_monitor_alarms(state, now=T0 + 240, unread=1)
    assert len(gw.asks) == 1 and gw.closes == []

    # Positive recovery (good task_complete) closes the row once.
    with open(sess, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_codex_complete(T0 + 300, None)) + "\n")
    login_alarm.check_monitor_alarms(state, now=T0 + 330, unread=1)
    assert len(gw.asks) == 1 and len(gw.closes) == 1


def test_failed_close_retries_on_next_healthy_poll_for_login_silent_and_mesh_drain(
    isolated, gw, monkeypatch, tmp_path
):
    monkeypatch.setenv(escalation.ENV_TARGET, "peer-target")
    thread_id = "ffffffff-1111-2222-3333-444444444444"
    msg = "Your access token could not be refreshed because your refresh token was revoked."
    sess = isolated / ".codex" / "sessions" / "2026" / "12" / "09" / f"rollout-{thread_id}.jsonl"
    _write_jsonl(sess, [_codex_complete(T0, msg), _codex_complete(T0 + 30, msg)])

    # Part A: Point 2 login close POST fails once -> retries on next healthy poll with unread=1.
    state = mesh.MonitorState(
        self_name="cell-a", state_dir=tmp_path / "state-a", gateway=gw.url,
        token="tok", sinks=[mesh.CodexSink(thread_id)], poll_s=30, min_interval_s=0,
    )
    login_alarm.check_monitor_alarms(state, now=T0 + 60, unread=1)
    assert len(gw.asks) == 1

    with open(sess, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_codex_complete(T0 + 120, None)) + "\n")

    real_clear = stall_alert.clear_stall_alert
    fail_attempts = 0
    should_fail = True

    def flaky_clear(gateway, token, self_name):
        nonlocal fail_attempts
        if should_fail:
            fail_attempts += 1
            return False
        return real_clear(gateway, token, self_name)

    monkeypatch.setattr(stall_alert, "clear_stall_alert", flaky_clear)
    login_alarm.check_monitor_alarms(state, now=T0 + 150, unread=1)
    assert fail_attempts == 1 and gw.closes == []
    assert login_alarm._alarm_state(state)["alert_open"] is True

    should_fail = False
    login_alarm.check_monitor_alarms(state, now=T0 + 180, unread=1)
    assert len(gw.closes) == 1
    assert login_alarm._alarm_state(state)["alert_open"] is False
    login_alarm.check_monitor_alarms(state, now=T0 + 210, unread=1)
    assert len(gw.closes) == 1

    # Part B: Point 3 silent close POST fails once on growth -> retries on next poll without more growth.
    os.utime(sess, (T0 - 60, T0 - 60))
    state_b = mesh.MonitorState(
        self_name="cell-a", state_dir=tmp_path / "state-b", gateway=gw.url,
        token="tok", sinks=[mesh.CodexSink(thread_id)], poll_s=30, min_interval_s=0,
    )
    state_b.ledgers[f"codex:{thread_id}"] = {"wake_outstanding": True, "wake_sent_at": T0}
    login_alarm.check_monitor_alarms(state_b, now=T0 + 1800, unread=1)
    assert len(gw.asks) == 2

    should_fail = True
    with open(sess, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_codex_complete(T0 + 1900, None)) + "\n")
    login_alarm.check_monitor_alarms(state_b, now=T0 + 1930, unread=1)
    assert fail_attempts == 2 and len(gw.closes) == 1
    assert login_alarm._alarm_state(state_b)["close_pending"] is True

    should_fail = False
    login_alarm.check_monitor_alarms(state_b, now=T0 + 1960, unread=1)
    assert len(gw.closes) == 2
    assert login_alarm._alarm_state(state_b)["alert_open"] is False

    # Part C: mesh._monitor_deliver drain does NOT set already_cleared=True when clear_stall_alert returns False.
    state_c = mesh.MonitorState(
        self_name="cell-a", state_dir=tmp_path / "state-c", gateway=gw.url,
        token="tok", sinks=[mesh.CodexSink(thread_id)], poll_s=30, min_interval_s=0,
    )
    state_c.state_dir.mkdir(parents=True, exist_ok=True)
    state_c.observed = {"last_msg_id": 1}
    state_c.ledgers[f"codex:{thread_id}"] = {"last_delivered_id": 1, "deferred_ticks": 60, "wake_backoff_k": 1}

    monkeypatch.setattr(mesh, "_persist_monitor_ledgers", lambda *a, **k: None)
    monkeypatch.setattr(watchdog, "_gateway_unread_count", lambda *a, **k: 0)
    monkeypatch.setattr(stall_alert, "clear_stall_alert", lambda *a, **k: False)
    seen_already_cleared: list[bool] = []
    monkeypatch.setattr(
        login_alarm,
        "check_monitor_alarms",
        lambda st, **kw: seen_already_cleared.append(bool(kw.get("already_cleared"))),
    )
    mesh._monitor_deliver(state_c)
    assert seen_already_cleared == [False]


# ── Lab B1–B4: restart hygiene, live-row adopt, drain reopen, skip once ───

def test_b1_restart_through_monitor_deliver_no_false_alarm_and_zero_idle_reads(
    isolated, gw, monkeypatch, tmp_path
):
    monkeypatch.setenv(escalation.ENV_TARGET, "peer-target")
    thread_id = "12121212-3434-5656-7878-909090909090"
    sess = isolated / ".codex" / "sessions" / "2026" / "12" / "09" / f"rollout-{thread_id}.jsonl"
    _write_jsonl(sess, [_codex_complete(T0, None)])
    os.utime(sess, (T0, T0))

    clock = {"now": T0}
    monkeypatch.setattr(mesh, "time", types.SimpleNamespace(
        time=lambda: clock["now"], monotonic=lambda: clock["now"], sleep=lambda s: None))
    monkeypatch.setattr(mesh, "_codex_send", lambda th, text: (True, ""))
    unread_state = {"count": 1, "calls": 0}

    def spy_gateway_unread(*a, **k):
        unread_state["calls"] += 1
        return unread_state["count"]

    monkeypatch.setattr(watchdog, "_gateway_unread_count", spy_gateway_unread)

    state_dir = tmp_path / "restart-state"
    sink = mesh.CodexSink(thread_id)
    state1 = mesh.MonitorState(
        self_name="cell-a", state_dir=state_dir, gateway=gw.url,
        token="tok", sinks=[sink], poll_s=30, min_interval_s=0,
    )
    mesh._log_dm(state1, {"id": 1, "from_node": "peer-target", "to_node": "cell-a", "kind": "question", "content": "dm1"})
    state1.observed["last_msg_id"] = 1
    mesh._monitor_deliver(state1)
    assert len(gw.asks) == 0

    # Session answers DM 1 and inbox drains -> wake_outstanding clears and ledgers persist.
    with open(sess, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_codex_complete(T0 + 10, None)) + "\n")
    os.utime(sess, (T0 + 10, T0 + 10))
    clock["now"] = T0 + 30
    unread_state["count"] = 0
    mesh._monitor_deliver(state1)
    assert state1.ledger(sink.name).get("wake_outstanding") is False

    # 3 hours later the monitor restarts on the SAME state_dir.
    clock["now"] = T0 + 10800
    state2 = mesh.MonitorState(
        self_name="cell-a", state_dir=state_dir, gateway=gw.url,
        token="tok", sinks=[mesh.CodexSink(thread_id)], poll_s=30, min_interval_s=0,
    )
    unread_state["calls"] = 0
    for i in range(20):
        clock["now"] = T0 + 10800 + i * 30
        mesh._monitor_deliver(state2)
    assert unread_state["calls"] == 0
    assert gw.asks == []

    # DM 2 arrives after the idle polls: SAME poll must not fire a false alarm at DM 1's time!
    clock["now"] = T0 + 11430
    mesh._log_dm(state2, {"id": 2, "from_node": "peer-target", "to_node": "cell-a", "kind": "question", "content": "dm2"})
    state2.observed["last_msg_id"] = 2
    mesh._monitor_deliver(state2)
    assert gw.asks == []

    # Subcase: wake_outstanding=True on restart with unread=0 clears anchor inside loop so idle polls stop reading.
    state3 = mesh.MonitorState(
        self_name="cell-a", state_dir=tmp_path / "restart-sub", gateway=gw.url,
        token="tok", sinks=[mesh.CodexSink(thread_id)], poll_s=30, min_interval_s=0,
    )
    state3.ledgers[sink.name] = {"wake_outstanding": True, "last_wake_injected_at": T0}
    sub_calls = 0

    def zero_unread():
        nonlocal sub_calls
        sub_calls += 1
        return 0

    for i in range(20):
        login_alarm.check_monitor_alarms(state3, now=T0 + 2000 + i * 30, unread=None, get_unread=zero_unread)
    assert sub_calls == 1
    assert gw.asks == []


def test_b2_restart_adopts_open_login_row_and_closes_on_good_answer(
    isolated, gw, monkeypatch, tmp_path
):
    monkeypatch.setenv(escalation.ENV_TARGET, "peer-target")
    thread_id = "23232323-3434-5656-7878-909090909090"
    msg = "Your access token could not be refreshed because your refresh token was revoked."
    sess = isolated / ".codex" / "sessions" / "2026" / "12" / "09" / f"rollout-{thread_id}.jsonl"
    _write_jsonl(sess, [_codex_complete(T0, msg), _codex_complete(T0 + 30, msg)])

    state1 = mesh.MonitorState(
        self_name="cell-a", state_dir=tmp_path / "state-b2", gateway=gw.url,
        token="tok", sinks=[mesh.CodexSink(thread_id)], poll_s=30, min_interval_s=0,
    )
    login_alarm.check_monitor_alarms(state1, now=T0 + 60, unread=1)
    assert len(gw.asks) == 1 and len([r for r in gw.rows if r["status"] == "open"]) == 1

    # Subcase A (B2): good answer lands BEFORE monitor restarts -> state2 adopts open row on poll 1 and closes it.
    with open(sess, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_codex_complete(T0 + 120, None)) + "\n")

    live_calls = 0
    real_live = stall_alert._live

    def spy_live(g, tok, name):
        nonlocal live_calls
        live_calls += 1
        return real_live(g, tok, name)

    monkeypatch.setattr(stall_alert, "_live", spy_live)
    state2 = mesh.MonitorState(
        self_name="cell-a", state_dir=tmp_path / "state-b2", gateway=gw.url,
        token="tok", sinks=[mesh.CodexSink(thread_id)], poll_s=30, min_interval_s=0,
    )
    for i, u in enumerate((1, 0, 1, 0, 1)):
        login_alarm.check_monitor_alarms(state2, now=T0 + 150 + i * 30, unread=u)

    assert len(gw.closes) == 1
    assert [r for r in gw.rows if r["status"] == "open"] == []
    assert live_calls == 2  # 1 initial hydrate + 1 clear_stall_alert across 5 polls

    # Subcase B: monitor restarts while an alert is still open -> 1 hydrate lookup, 0 unread calls across 5 polls.
    _write_jsonl(sess, [_codex_complete(T0 + 300, msg), _codex_complete(T0 + 330, msg)])
    login_alarm.check_monitor_alarms(state2, now=T0 + 360, unread=1)
    assert len(gw.asks) == 2
    live_calls = 0
    unread_calls = 0

    def spy_unread():
        nonlocal unread_calls
        unread_calls += 1
        return 1

    state3 = mesh.MonitorState(
        self_name="cell-a", state_dir=tmp_path / "state-b2", gateway=gw.url,
        token="tok", sinks=[mesh.CodexSink(thread_id)], poll_s=30, min_interval_s=0,
    )
    for i in range(5):
        login_alarm.check_monitor_alarms(state3, now=T0 + 400 + i * 30, unread=None, get_unread=spy_unread)
    assert live_calls == 1 and unread_calls == 0 and len(gw.asks) == 2

    # Verify _accept preserves main bytes without note and exposes note with accept list shape (no what).
    assert stall_alert._accept("cell-a", 60, 2) == (
        "STALL card #989 cell=cell-a ticks=60 pending=2 | "
        "PASS = the cell drained and this row is closed | "
        "FAIL = the cell is still unable to deliver"
    )
    assert "what" not in gw.rows[-1]
    assert f"; the login is refused since {_hhmmz(T0 + 300)} | PASS =" in gw.rows[-1]["accept"]

    # Subcase C: transient gateway outage on startup poll 1 must NOT lock hydrated=True; retry adopts & closes.
    with open(sess, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_codex_complete(T0 + 450, None)) + "\n")
    flaky_calls = 0

    def booting_live(g, tok, name):
        nonlocal flaky_calls
        flaky_calls += 1
        if flaky_calls == 1:
            raise urllib.error.URLError("gateway booting")
        return real_live(g, tok, name)

    monkeypatch.setattr(stall_alert, "_live", booting_live)
    state4 = mesh.MonitorState(
        self_name="cell-a", state_dir=tmp_path / "state-b2", gateway=gw.url,
        token="tok", sinks=[mesh.CodexSink(thread_id)], poll_s=30, min_interval_s=0,
    )
    login_alarm.check_monitor_alarms(state4, now=T0 + 480, unread=1)
    assert flaky_calls == 1 and len(gw.closes) == 1
    assert login_alarm._alarm_state(state4)["hydrated"] is False

    login_alarm.check_monitor_alarms(state4, now=T0 + 510, unread=1)
    assert len(gw.closes) == 2
    assert [r for r in gw.rows if r["status"] == "open"] == []
    assert login_alarm._alarm_state(state4)["hydrated"] is True


def test_b3_drain_closes_login_row_and_standing_refusal_reopens(
    isolated, gw, monkeypatch, tmp_path
):
    monkeypatch.setenv(escalation.ENV_TARGET, "peer-target")
    thread_id = "34343434-3434-5656-7878-909090909090"
    msg = "Your access token could not be refreshed because your refresh token was revoked."
    sess = isolated / ".codex" / "sessions" / "2026" / "12" / "09" / f"rollout-{thread_id}.jsonl"
    _write_jsonl(sess, [_codex_complete(T0, msg), _codex_complete(T0 + 30, msg)])

    state = mesh.MonitorState(
        self_name="cell-a", state_dir=tmp_path / "state-b3", gateway=gw.url,
        token="tok", sinks=[mesh.CodexSink(thread_id)], poll_s=30, min_interval_s=0,
    )
    login_alarm.check_monitor_alarms(state, now=T0 + 60, unread=1)
    assert len(gw.asks) == 1

    # Simulated drain closes the open stall row and tells check_monitor_alarms(already_cleared=True).
    assert stall_alert.clear_stall_alert(gw.url, "tok", "cell-a") is True
    assert len(gw.closes) == 1
    login_alarm.check_monitor_alarms(state, now=T0 + 90, unread=0, already_cleared=True)
    for i in range(4):
        login_alarm.check_monitor_alarms(state, now=T0 + 120 + i * 30, unread=1)

    assert len(gw.asks) == 2
    assert len([r for r in gw.rows if r["status"] == "open"]) == 1


def test_b4_no_other_cell_configured_skips_once_per_refusal_and_silent_episode(
    isolated, gw, monkeypatch, tmp_path, capsys
):
    thread_id = "45454545-3434-5656-7878-909090909090"
    msg = "Your access token could not be refreshed because your refresh token was revoked."
    sess = isolated / ".codex" / "sessions" / "2026" / "12" / "09" / f"rollout-{thread_id}.jsonl"
    _write_jsonl(sess, [_codex_complete(T0, msg), _codex_complete(T0 + 30, msg)])
    os.utime(sess, (T0 - 60, T0 - 60))

    unread_calls = 0

    def spy_unread():
        nonlocal unread_calls
        unread_calls += 1
        return 1

    state = mesh.MonitorState(
        self_name="cell-a", state_dir=tmp_path / "state-b4", gateway=gw.url,
        token="tok", sinks=[mesh.CodexSink(thread_id)], poll_s=30, min_interval_s=0,
    )
    capsys.readouterr()
    for i in range(20):
        login_alarm.check_monitor_alarms(state, now=T0 + 60 + i * 30, unread=None, get_unread=spy_unread)
    err1 = capsys.readouterr().err
    assert unread_calls == 1
    assert err1.count("SKIPPED") == 1
    assert gw.asks == []

    # Recovery resets skip-once so a later new refusal episode warns once again.
    with open(sess, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_codex_complete(T0 + 700, None)) + "\n")
    login_alarm.check_monitor_alarms(state, now=T0 + 720, unread=None, get_unread=spy_unread)
    with open(sess, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_codex_complete(T0 + 750, msg)) + "\n")
        fh.write(json.dumps(_codex_complete(T0 + 760, msg)) + "\n")
    capsys.readouterr()
    for i in range(5):
        login_alarm.check_monitor_alarms(state, now=T0 + 780 + i * 30, unread=None, get_unread=spy_unread)
    assert unread_calls == 2
    assert capsys.readouterr().err.count("SKIPPED") == 1

    # Also Point 3 silent episode without target: 1 unread call and 1 SKIPPED over 20 polls.
    state_s = mesh.MonitorState(
        self_name="cell-a", state_dir=tmp_path / "state-b4-s", gateway=gw.url,
        token="tok", sinks=[mesh.CodexSink(thread_id)], poll_s=30, min_interval_s=0,
    )
    os.utime(sess, (T0 - 60, T0 - 60))
    state_s.ledgers[f"codex:{thread_id}"] = {"wake_outstanding": True, "last_wake_injected_at": T0}
    unread_s = 0

    def spy_unread_s():
        nonlocal unread_s
        unread_s += 1
        return 1

    # Clear recent refusals from tail by making latest event good so Point 3 runs.
    with open(sess, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_codex_complete(T0 + 800, None)) + "\n")
    os.utime(sess, (T0 - 60, T0 - 60))
    capsys.readouterr()
    for i in range(20):
        login_alarm.check_monitor_alarms(state_s, now=T0 + 1800 + i * 30, unread=None, get_unread=spy_unread_s)
    err_s = capsys.readouterr().err
    assert unread_s == 1
    assert err_s.count("SKIPPED") == 1
