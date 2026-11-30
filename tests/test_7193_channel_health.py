import json
import os
import sys
import time
from datetime import datetime, timezone

import pytest

from swarph_cli import channel


ALLOW = {"channelsEnabled": True,
         "allowedChannelPlugins": [{"plugin": "swarph", "marketplace": "swarph"}]}


def _write(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
def test_managed_drop_ins_merge_in_order(platform, tmp_path, monkeypatch):
    monkeypatch.setattr(channel, "_registry_settings", lambda machine: None)
    path = tmp_path / "managed-settings.json"
    dropins = tmp_path / "managed-settings.d"
    dropins.mkdir()
    _write(path, {"channelsEnabled": False,
                  "allowedChannelPlugins": [{"plugin": "other", "marketplace": "other"}]})
    _write(dropins / "90-enable.json", {"channelsEnabled": True})
    _write(dropins / "10-swarph.json", {**ALLOW, "channelsEnabled": False})
    _write(dropins / "20-other.json",
           {"allowedChannelPlugins": [{"plugin": "another", "marketplace": "another"}]})
    _write(dropins / ".hidden.json", {"channelsEnabled": False})
    assert channel.managed_channel_warning(platform, path) is None
    (dropins / "90-enable.json").unlink()
    assert "channelsEnabled" in channel.managed_channel_warning(platform, path)


def test_hkcu_fallback_requires_no_managed_file_or_drop_in(tmp_path, monkeypatch):
    monkeypatch.setattr(channel, "_registry_settings",
                        lambda machine: None if machine else json.dumps(ALLOW))
    path = tmp_path / "managed-settings.json"
    dropins = tmp_path / "managed-settings.d"
    dropins.mkdir()
    _write(dropins / ".ignored.json", {"channelsEnabled": False})
    (dropins / "notes.txt").touch()
    assert channel.managed_channel_warning("win32", path) is None
    _write(dropins / "20-deny.json", {"channelsEnabled": False})
    assert "channelsEnabled" in channel.managed_channel_warning("win32", path)


@pytest.mark.parametrize(("policy", "logs", "status", "reason"), [
    (None, "present", "WARN", "settings missing"),
    ("bad-json", "present", "WARN", "malformed"),
    ({"channelsEnabled": False}, "present", "DEAF", "channelsEnabled"),
    ({"channelsEnabled": True}, "present", "DEAF", "allowedChannelPlugins"),
    (ALLOW, "missing", "WARN", "log not found"),
    (None, "skip", "DEAF", "approved channels allowlist"),
    (ALLOW, "present", "confirmed", None),
])
def test_channel_health_needs_positive_evidence(policy, logs, status, reason,
                                                tmp_path, monkeypatch, capsys):
    path = tmp_path / "managed-settings.json"
    monkeypatch.setitem(channel._MANAGED_PATHS, sys.platform, str(path))
    monkeypatch.setattr(channel, "_registry_settings", lambda machine: None)
    log_dir = tmp_path / "mcp-logs-plugin-swarph-swarph"
    monkeypatch.setattr(channel, "_claude_log_dir", lambda project: log_dir)
    other = tmp_path / "mcp-logs-plugin-other-other"
    other.mkdir()
    (other / "fresh.jsonl").write_bytes(channel._SKIP_LINE)
    if isinstance(policy, str):
        path.write_text(policy, encoding="utf-8")
    elif policy is not None:
        _write(path, policy)
    if logs != "missing":
        log_dir.mkdir()
        stale = log_dir / "old.jsonl"
        stale.write_bytes(channel._SKIP_LINE)
        os.utime(stale, (1, 1))
    if logs == "skip":
        (log_dir / "fresh.jsonl").write_bytes(channel._SKIP_LINE)
    heartbeat = tmp_path / "channel_heartbeat.json"
    cursor = tmp_path / "channel_cursor.json"
    _write(cursor, {"pending_read_ids": []})
    chan = channel.Channel("test", tmp_path / "inbox.log", cursor, heartbeat,
                           health=channel._local_health_check())
    chan.poll(1000)
    row = json.loads(heartbeat.read_text())
    assert row["status"] == status
    if reason:
        assert reason in row["reason"]
        assert status in capsys.readouterr().err


def test_expired_push_is_unverifiable_never_confirmed(tmp_path, capsys):
    inbox = tmp_path / "inbox.log"
    heartbeat = tmp_path / "channel_heartbeat.json"
    cursor = tmp_path / "channel_cursor.json"
    drain = tmp_path / "drain_heartbeat.json"

    def push(msg_id, now):
        with inbox.open("a", encoding="utf-8") as out:
            out.write(json.dumps(dict(id=msg_id, from_node="peer", to_node="test",
                                      kind="question", content="ping",
                                      created_at=datetime.fromtimestamp(now, timezone.utc).isoformat())) + "\n")

    def status():
        return json.loads(heartbeat.read_text())["status"]

    chan = channel.Channel("test", inbox, cursor, heartbeat)
    push(7, 1000)
    chan.poll(1000)
    _write(drain, {"read_dm_ids": [8], "dm_window_ids": [], "dm_window_at": 999})
    chan.poll(1001)
    assert status() == "unconfirmed"  # stale window
    _write(drain, {"read_dm_ids": [8]})
    chan.poll(1002)
    assert status() == "unconfirmed"  # partial/legacy window
    _write(drain, {"read_dm_ids": [8], "dm_window_ids": [8], "dm_window_at": 1003})
    chan.poll(1004)
    assert status() == "unverifiable"
    assert "DM #7" in capsys.readouterr().err
    chan = channel.Channel("test", inbox, cursor, heartbeat)
    chan.poll(1070)
    assert status() == "unverifiable"
    push(9, 1071)
    chan.poll(1071)
    assert status() == "unconfirmed"
    _write(drain, {"read_dm_ids": [9], "dm_window_ids": [9], "dm_window_at": 1072})
    chan.poll(1073)
    assert status() == "confirmed"


def test_monitor_exports_the_observed_window_only_on_success(tmp_path, monkeypatch):
    from swarph_cli.commands import mesh

    state = mesh.MonitorState(self_name="test", state_dir=tmp_path,
                              gateway="http://127.0.0.1:9", token="fixture", sinks=[])
    rows = [{"id": 7, "to_node": "test", "read_at": None},
            {"id": 8, "to_node": "test", "read_at": "timestamp"}]
    monkeypatch.setattr(mesh, "_http_get_json", lambda *_: (200, {"messages": rows}))
    mesh._monitor_iteration(state, poll_channels=False)
    before = json.loads(state.heartbeat_path.read_text())
    assert before["dm_window_ids"] == [7, 8]
    assert before["read_dm_ids"] == [8]
    monkeypatch.setattr(mesh, "_http_get_json", lambda *_: (503, {"detail": "fixture outage"}))
    mesh._monitor_iteration(state, poll_channels=False)
    assert json.loads(state.heartbeat_path.read_text()) == before


@pytest.mark.parametrize(("status", "reason"), [
    ("DEAF", "managed channels disabled"),
    ("WARN", "Claude MCP log not found"),
    ("unconfirmed", "waiting for matching DM read receipts"),
])
def test_cli_status_commands_show_channel_problem(tmp_path, capsys, status, reason):
    from swarph_cli.main import main

    _write(tmp_path / "channel_heartbeat.json",
           {"pid": os.getpid(), "ts": time.time(), "status": status, "reason": reason})
    for verb in (["doctor"], ["monitor", "status"]):
        main(verb + ["--as", "test", "--state-dir", str(tmp_path)])
        output = capsys.readouterr().out
        assert status in output and reason in output


def test_watchdog_does_not_treat_deaf_process_as_working(tmp_path, capsys):
    from swarph_cli.scripts import wake_watchdog as wd

    inbox = tmp_path / "test" / "mesh-sidecar" / "inbox.log"
    inbox.parent.mkdir(parents=True)
    inbox.touch()
    now = time.time()
    target = inbox.with_name("channel_heartbeat.json")
    data = {"pid": os.getpid(), "ts": now, "status": "confirmed"}
    _write(target, data)
    assert wd._channel_alive(str(inbox), now=now, proc_root=tmp_path / "no-proc")
    _write(target, {**data, "status": "DEAF", "reason": "policy denies plugin"})
    assert not wd._channel_alive(str(inbox), now=now, proc_root=tmp_path / "no-proc")
    assert "policy denies plugin" in capsys.readouterr().err
    rec = {"test": {"missing_since": now - 3600}}
    assert not wd.scan({"test": str(inbox)}, [], rec, now, proc_root=tmp_path / "no-proc")


def test_unreadable_health_file_does_not_abort_watchdog_or_status(tmp_path, monkeypatch, capsys):
    from pathlib import Path

    from swarph_cli.main import main
    from swarph_cli.scripts import wake_watchdog as wd

    inbox = tmp_path / "test" / "mesh-sidecar" / "inbox.log"
    is_file = Path.is_file

    def denied(path):
        if path.name == "channel_heartbeat.json":
            raise PermissionError("fixture permission denied")
        return is_file(path)

    monkeypatch.setattr(Path, "is_file", denied)
    state = {}
    assert wd.scan({"test": str(inbox)}, [], state, now=10) == []
    assert state["test"]["missing_since"] == 10
    main(["monitor", "status", "--as", "test", "--state-dir", str(inbox.parent)])
    assert "WARN — no fresh channel heartbeat" in capsys.readouterr().out


@pytest.mark.parametrize("first_result", [200, 429, 0])
def test_sidecar_owns_deaf_alert_and_dedupes_across_restarts(tmp_path, monkeypatch,
                                                          capsys, first_result):
    from swarph_cli.commands import mesh

    monkeypatch.setenv("SWARPH_ESCALATION_TARGET", "lab-ovh")
    monkeypatch.setattr(mesh, "_http_get_json", lambda *_: (200, {"messages": []}))
    heartbeat = tmp_path / "channel_heartbeat.json"
    posts = []

    def post(url, payload, token):
        assert url == "http://127.0.0.1:9/messages"
        assert token == "fixture"
        assert payload == {"from_node": "test", "to_node": "lab-ovh", "kind": "fyi",
                           "content": "channel DEAF on test: policy denies plugin"}
        posts.append(payload)
        return (first_result if len(posts) == 1 else 200), {}

    monkeypatch.setattr(mesh, "_post_json", post)

    def poll(status):
        _write(heartbeat, {"pid": os.getpid(), "ts": time.time(), "status": status,
                           "reason": "policy denies plugin"})
        state = mesh.MonitorState(self_name="test", state_dir=tmp_path,
                                  gateway="http://127.0.0.1:9", token="fixture", sinks=[])
        mesh._monitor_iteration(state, poll_channels=False)

    poll("WARN")
    assert not posts
    poll("DEAF")
    assert len(posts) == 1
    poll("DEAF")
    poll("DEAF")
    first_episode = 2 if first_result == 429 else 1
    assert len(posts) == first_episode
    if first_result != 200:
        assert "channel DEAF alert" in capsys.readouterr().err
    poll("confirmed")
    poll("DEAF")
    assert len(posts) == first_episode + 1
