"""No real managed settings, registry, Claude cache, or gateway needed."""

import json
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from swarph_cli import channel


ALLOW = {"channelsEnabled": True,
         "allowedChannelPlugins": [{"plugin": "swarph", "marketplace": "swarph"}]}
SKIP = "Channel notifications skipped: plugin swarph@swarph is not on the approved channels allowlist"


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
@pytest.mark.parametrize("policy, warning", [
    (json.dumps(ALLOW), None), (None, "missing"), ("{", "unreadable"),
    (json.dumps(ALLOW | {"channelsEnabled": "true"}), "channelsEnabled"),
    (json.dumps(ALLOW | {"allowedChannelPlugins": [{"plugin": "swarph"}]}),
     "allowedChannelPlugins"),
])
def test_managed_file(platform, policy, warning, tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "winreg", _registry({}))
    path = tmp_path / "managed-settings.json"
    if policy is not None:
        path.write_text(policy, encoding="utf-8")
    result = channel.managed_channel_warning(platform, path)
    assert result is None if warning is None else warning in result


def _registry(values):
    from contextlib import nullcontext

    def open_key(hive, path):
        assert path == r"SOFTWARE\Policies\ClaudeCode"
        if hive not in values:
            raise FileNotFoundError
        return nullcontext(hive)

    def query(key, name):
        assert name == "Settings"
        return values[key], 1

    return SimpleNamespace(HKEY_LOCAL_MACHINE="hklm", HKEY_CURRENT_USER="hkcu",
                           REG_SZ=1, REG_EXPAND_SZ=2,
                           OpenKey=open_key, QueryValueEx=query)


def test_windows_admin_precedence(tmp_path, monkeypatch):
    path = tmp_path / "managed-settings.json"
    monkeypatch.setitem(sys.modules, "winreg", _registry({"hkcu": json.dumps(ALLOW)}))
    assert channel.managed_channel_warning("win32", path) is None
    path.write_text("{", encoding="utf-8")
    assert "unreadable" in channel.managed_channel_warning("win32", path)
    monkeypatch.setitem(sys.modules, "winreg", _registry({"hklm": json.dumps(ALLOW)}))
    assert channel.managed_channel_warning("win32", path) is None


def test_documented_managed_locations():
    assert channel._MANAGED_PATHS == {
        "linux": "/etc/claude-code/managed-settings.json",
        "darwin": "/Library/Application Support/ClaudeCode/managed-settings.json",
        "win32": r"C:\Program Files\ClaudeCode\managed-settings.json",
    }
@pytest.mark.parametrize("message, deaf", [(SKIP, True), ("Server started", False)])
def test_approved_channel_log(tmp_path, message, deaf):
    (tmp_path / "claude.jsonl").write_text(json.dumps({"message": message}) + "\n",
                                          encoding="utf-8")
    assert channel.claude_channel_skipped(tmp_path) is deaf


def test_heartbeat_keeps_unread_push_pending_until_exact_read(tmp_path):
    inbox = tmp_path / "inbox.log"
    stamp = datetime.fromtimestamp(1000, timezone.utc).isoformat()
    inbox.write_text("".join(json.dumps(dict(id=i, from_node="lab-ovh", to_node="cell",
                                             kind="question", content="check", created_at=stamp))
                            + "\n" for i in (7, 8)), encoding="utf-8")
    heartbeat = tmp_path / "channel_heartbeat.json"
    cursor = tmp_path / "channel_cursor.json"
    drain = tmp_path / "drain_heartbeat.json"
    chan = channel.Channel("cell", inbox, cursor, heartbeat)
    assert [n["params"]["meta"]["id"] for n in chan.poll(1000) if n["params"]["meta"]] == ["7", "8"]
    assert json.loads(heartbeat.read_text())["status"] == "unconfirmed"
    drain.write_text(json.dumps({"read_dm_ids": [8, 99]}), encoding="utf-8")
    chan = channel.Channel("cell", inbox, cursor, heartbeat)  # same pending IDs after restart
    assert chan.poll(1061) == []
    assert json.loads(heartbeat.read_text())["status"] == "unconfirmed"
    drain.write_text(json.dumps({"read_dm_ids": [7]}), encoding="utf-8")
    chan.poll(1062)  # don't leave stale status until the next periodic heartbeat
    assert json.loads(heartbeat.read_text())["status"] == "confirmed"
    with inbox.open("a", encoding="utf-8") as out:
        out.write(json.dumps(dict(id=9, from_node="lab-ovh", to_node="cell",
                                  kind="question", content="new push", created_at=stamp)) + "\n")
    chan.poll(1063)
    assert json.loads(heartbeat.read_text())["status"] == "unconfirmed"


def test_deaf_overrides_confirmed_read(tmp_path):
    chan = channel.Channel("cell", tmp_path / "inbox.log", tmp_path / "cursor.json",
                           tmp_path / "channel_heartbeat.json", health=lambda: SKIP)
    chan.cursor = {"pending_read_ids": [], "last_pushed_id": 8}
    chan.poll(1000)
    assert json.loads(chan.heartbeat_path.read_text())["status"] == "DEAF"


def test_monitor_publishes_only_exact_read_dm_ids(tmp_path, monkeypatch):
    from swarph_cli.commands import mesh

    state = mesh.MonitorState(self_name="cell", state_dir=tmp_path,
                              gateway="http://127.0.0.1:9", token="fixture", sinks=[])
    rows = [dict(id=1, to_node="cell", read_at="timestamp"),
            dict(id=2, to_node="cell", read_at=None),
            dict(id=3, to_node="other", read_at="timestamp"),
            dict(id=4, to_node="cell", read_at="timestamp", channel="news")]
    monkeypatch.setattr(mesh, "_http_get_json", lambda *_: (200, {"messages": rows}))
    mesh._monitor_iteration(state, poll_channels=False)
    assert json.loads(state.heartbeat_path.read_text())["read_dm_ids"] == [1]
