"""Card #1869: gpt-ops's Codex wake paths.

1. The Codex waker polled an inbox log the monitor had stopped writing and
   exited 0 in silence on every timer run, so its cursor froze for 3.5 months.
2. The daemon's Codex pane predicate did not know the empty-box placeholder
   and read an idle Codex pane as busy.
"""
import json
import os
import time

import pytest

import swarph_cli.commands.codex_waker as waker
import swarph_cli.session_bridge as sb
from swarph_cli.commands.codex_waker import _load, _save
from swarph_cli.pane_probe import pane_state


class _NoAppServer:
    started = 0

    def __init__(self, *a, **kw):
        type(self).started += 1
        raise AssertionError("the waker must not start a Codex turn here")


def _gpt_ops_layout(tmp_path):
    """The live shape from lab's evidence (card #1869, post 113575): the
    configured monitor dir keeps only an old cursor.json; the live monitor
    writes inbox.log in a different directory."""
    stale_monitor_dir = tmp_path / "gpt-ops" / "state" / "mesh-sidecar"
    stale_monitor_dir.mkdir(parents=True)
    (stale_monitor_dir / "cursor.json").write_text("{}", encoding="utf-8")
    live_monitor_dir = tmp_path / "swarph_state" / "gpt-ops" / "mesh-sidecar"
    live_monitor_dir.mkdir(parents=True)
    (live_monitor_dir / "inbox.log").write_text(
        json.dumps({"id": 113544, "from_node": "lab-ovh", "to_node": "gpt-ops",
                    "kind": "question"}) + "\n",
        encoding="utf-8",
    )
    state_dir = tmp_path / "swarph_state" / "gpt-ops" / "codex-waker"
    state_dir.mkdir(parents=True)
    _save(state_dir / "cursor.json", {"last_message_id": 23983, "thread_id": "019fe013-thread"})
    return stale_monitor_dir, live_monitor_dir, state_dir


def _args(inbox, state_dir, tmp_path, *extra):
    return [
        "--inbox-log", str(inbox), "--state-dir", str(state_dir), "--self", "gpt-ops",
        "--cwd", str(tmp_path / "gpt-ops-cwd"), "--outbox-dir", str(tmp_path / "outbox"),
        *extra,
    ]


def test_missing_inbox_log_is_refused_loudly_not_read_as_an_empty_inbox(tmp_path, monkeypatch, capsys):
    stale_dir, _live_dir, state_dir = _gpt_ops_layout(tmp_path)
    _NoAppServer.started = 0
    monkeypatch.setattr(waker, "AppServer", _NoAppServer)

    rc = waker.run_codex_waker(_args(stale_dir / "inbox.log", state_dir, tmp_path))

    err = capsys.readouterr().err
    assert rc == 2
    assert "REFUSE" in err and str(stale_dir / "inbox.log") in err
    assert _NoAppServer.started == 0
    assert _load(state_dir / "cursor.json") == {"last_message_id": 23983, "thread_id": "019fe013-thread"}


def test_inbox_log_path_that_is_a_directory_is_refused(tmp_path, monkeypatch, capsys):
    _stale_dir, _live_dir, state_dir = _gpt_ops_layout(tmp_path)
    bogus = tmp_path / "other-monitor" / "inbox.log"
    bogus.mkdir(parents=True)
    monkeypatch.setattr(waker, "AppServer", _NoAppServer)

    assert waker.run_codex_waker(_args(bogus, state_dir, tmp_path)) == 2
    assert "missing or not a file" in capsys.readouterr().err


def test_live_inbox_log_is_still_read(tmp_path, monkeypatch, capsys):
    """Control: pointing at the live log reaches the DM (the Codex turn is
    the next step; here it is stopped at the App Server constructor)."""
    _stale_dir, live_dir, state_dir = _gpt_ops_layout(tmp_path)
    _NoAppServer.started = 0
    monkeypatch.setattr(waker, "AppServer", _NoAppServer)

    with pytest.raises(AssertionError, match="must not start"):
        waker.run_codex_waker(_args(live_dir / "inbox.log", state_dir, tmp_path))
    assert _NoAppServer.started == 1
    assert "REFUSE" not in capsys.readouterr().err


def test_empty_live_inbox_log_is_a_quiet_success(tmp_path, monkeypatch, capsys):
    _stale_dir, live_dir, state_dir = _gpt_ops_layout(tmp_path)
    (live_dir / "inbox.log").write_text("", encoding="utf-8")
    monkeypatch.setattr(waker, "AppServer", _NoAppServer)

    assert waker.run_codex_waker(_args(live_dir / "inbox.log", state_dir, tmp_path)) == 0
    assert capsys.readouterr().err == ""


def test_stale_inbox_log_is_refused_only_when_an_age_limit_is_set(tmp_path, monkeypatch, capsys):
    _stale_dir, live_dir, state_dir = _gpt_ops_layout(tmp_path)
    log = live_dir / "inbox.log"
    log.write_text("", encoding="utf-8")
    old = time.time() - 7200
    os.utime(log, (old, old))
    monkeypatch.setattr(waker, "AppServer", _NoAppServer)

    assert waker.run_codex_waker(_args(log, state_dir, tmp_path)) == 0
    assert waker.run_codex_waker(_args(log, state_dir, tmp_path, "--max-inbox-age-s", "3600")) == 2
    assert "stale" in capsys.readouterr().err
    assert waker.run_codex_waker(_args(log, state_dir, tmp_path, "--max-inbox-age-s", "10800")) == 0


def test_negative_age_limit_is_rejected(tmp_path):
    _stale_dir, live_dir, state_dir = _gpt_ops_layout(tmp_path)
    with pytest.raises(SystemExit):
        waker.run_codex_waker(_args(live_dir / "inbox.log", state_dir, tmp_path, "--max-inbox-age-s", "-1"))


def test_thread_reset_does_not_need_a_readable_inbox_log(tmp_path):
    stale_dir, _live_dir, state_dir = _gpt_ops_layout(tmp_path)
    rc = waker.run_codex_waker(_args(
        stale_dir / "inbox.log", state_dir, tmp_path,
        "--reset-thread", "--acknowledge-thread-reset", "--reset-reason", "card 1869 test",
    ))
    assert rc == 0
    assert _load(state_dir / "cursor.json") == {"last_message_id": 23983, "thread_id": None}


# -- pane predicate ---------------------------------------------------------

# Idle Codex 0.172.0 pane, captured with `tmux capture-pane -p` on gpu-wsl
# 2026-12-02 after one finished turn (path shortened). The submitted prompt is
# echoed with the same marker ABOVE the composer.
_CODEX_IDLE = (
    "› Reply with the single word ok. Do not run any tools.\n"
    "\n"
    "• ok\n"
    "\n"
    "  Worked for 1s • 18:09\n"
    "\n"
    "› Ask Codex to do anything\n"
    "\n"
    "  GPT-6.2-Sol default · ~/scratch/codexpane · Reply with ok\n"
    "  ← for agents · ? for shortcuts\n"
)


def test_idle_codex_pane_with_its_placeholder_reads_idle():
    assert pane_state("codex", _CODEX_IDLE) == "idle"


def test_codex_pane_holding_human_text_reads_busy():
    typed = _CODEX_IDLE.replace("› Ask Codex to do anything", "› fix the login redirect")
    assert pane_state("codex", typed) == "busy"


def test_running_codex_turn_still_reads_busy():
    running = _CODEX_IDLE.replace("  Worked for 1s • 18:09", "• Working (3s • esc to interrupt)")
    assert pane_state("codex", running) == "busy"


@pytest.mark.parametrize("provider", ["claude", "muse", "cursor"])
def test_other_harnesses_do_not_learn_the_codex_placeholder(provider):
    marker = {"claude": ">", "muse": ">", "cursor": "→"}[provider]
    pane = f"{marker} Ask Codex to do anything\n"
    assert pane_state(provider, pane) == "busy"


def test_session_bridge_probe_reads_the_idle_codex_pane_as_idle(monkeypatch):
    class _CP:
        returncode = 0
        stdout = _CODEX_IDLE

    monkeypatch.setattr(sb.subprocess, "run", lambda cmd, **kw: _CP())
    monkeypatch.setattr(sb, "_mux", lambda: "tmux")
    assert sb.probe_pane("%1", provider="codex") == "idle"


# -- #7596: the placeholder must be the WHOLE composer body -----------------

_PLACEHOLDER_ROWS = [
    ("› Ask Codex to do anything", "idle"),
    ("›   Ask   Codex to do anything   ", "idle"),
    ("› ask codex to do ANYTHING", "idle"),
    ("› Ask Codex to do anything about the login redirect", "busy"),
    ("› Ask Codex to do anything.", "busy"),
    ("› please Ask Codex to do anything", "busy"),
    ("› Ask Codex to do", "busy"),
]


@pytest.mark.parametrize("row,expected", _PLACEHOLDER_ROWS)
def test_pane_probe_codex_placeholder_is_whole_body_only(row, expected):
    pane = _CODEX_IDLE.replace("› Ask Codex to do anything", row)
    assert pane_state("codex", pane) == expected


@pytest.mark.parametrize("row,expected", _PLACEHOLDER_ROWS)
def test_monitor_gate_codex_placeholder_is_whole_body_only(row, expected, monkeypatch):
    from swarph_cli.commands import mesh
    pane = _CODEX_IDLE.replace("› Ask Codex to do anything", row)
    monkeypatch.setattr(mesh, "_capture_pane_lines",
                        lambda target: [ln for ln in pane.splitlines() if ln.strip()])
    assert mesh._composer_state("gpt-ops:0.0") == {"idle": "clear", "busy": "busy"}[expected]


@pytest.mark.parametrize("row,expected", [
    ("→ Add a follow-up", "clear"),
    ("→ Add a follow-up                         ctrl+c to stop", "clear"),
    ("→ Add a follow-up and rename the module", "busy"),
    ("→ Add a follow-up and rename it        ctrl+c to stop", "busy"),
])
def test_monitor_gate_cursor_placeholder_allows_only_its_run_hint(row, expected, monkeypatch):
    from swarph_cli.commands import mesh
    lines = ["some scrollback", row, "Kimi K3 Max · 50%", "~"]
    monkeypatch.setattr(mesh, "_capture_pane_lines", lambda target: lines)
    assert mesh._composer_state("cursor-lin:0.0") == expected
