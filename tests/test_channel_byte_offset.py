"""The channel cursor offset counts bytes, so a CRLF or non-ASCII inbox keeps pushing.

Before this fix the poll stored the inbox's byte size and used it as an index into
the decoded text. read_text() folds CRLF to LF, so on a Windows inbox each line put
the index one char further ahead. Every DM after the first was read from mid-line,
failed to parse and was dropped, while the heartbeat said STALLED.
"""
from __future__ import annotations

import json

import pytest

from swarph_cli.channel import Channel


def _row(i, body="hello"):
    return json.dumps({
        "id": i, "from_node": "lab-ovh", "to_node": "workstation-lc",
        "kind": "status", "content": body, "card": 1,
    }, ensure_ascii=False)  # raw UTF-8, so bytes outnumber chars


def _chan(tmp_path, data: bytes):
    inbox = tmp_path / "inbox.log"
    inbox.write_bytes(data)
    return Channel(
        "workstation-lc", inbox,
        tmp_path / "channel_cursor.json",
        tmp_path / "channel_heartbeat.json",
    )


def _append(chan, data: bytes):
    with open(chan.inbox, "ab") as f:
        f.write(data)


def _pushed_ids(notes):
    return [n["params"]["meta"].get("id") for n in notes if n["params"]["meta"].get("id")]


def test_crlf_inbox_pushes_every_later_dm(tmp_path):
    chan = _chan(tmp_path, (_row(1) + "\r\n" + _row(2) + "\r\n").encode())
    chan.poll(now=1_000)  # arms at cursor 2
    for i in (3, 4, 5):
        _append(chan, (_row(i) + "\r\n").encode())
        assert _pushed_ids(chan.poll(now=1_000 + i)) == [str(i)]
    assert chan.cursor["offset"] == chan.inbox.stat().st_size
    assert chan.stall_since is None


def test_non_ascii_inbox_pushes_every_later_dm(tmp_path):
    body = "réponse — déjà vu → ok"
    chan = _chan(tmp_path, (_row(1, body) + "\n").encode())
    chan.poll(now=1_000)
    for i in (2, 3):
        _append(chan, (_row(i, body) + "\n").encode())
        assert _pushed_ids(chan.poll(now=1_000 + i)) == [str(i)]


def test_half_written_line_waits_for_its_newline(tmp_path):
    chan = _chan(tmp_path, (_row(1) + "\r\n").encode())
    chan.poll(now=1_000)
    line = (_row(2) + "\r\n").encode()
    _append(chan, line[:20])  # the writer is mid-append
    assert _pushed_ids(chan.poll(now=1_001)) == []
    before = chan.cursor["offset"]
    _append(chan, line[20:])
    assert _pushed_ids(chan.poll(now=1_002)) == ["2"]
    assert chan.cursor["offset"] > before


def test_a_shrunk_inbox_rereads_from_the_start_without_repushing(tmp_path):
    chan = _chan(tmp_path, (_row(1) + "\n" + _row(2) + "\n").encode())
    chan.poll(now=1_000)
    chan.inbox.write_bytes((_row(3) + "\n").encode())  # same file, shorter content
    chan.cursor["inode"] = chan.inbox.stat().st_ino
    assert _pushed_ids(chan.poll(now=1_001)) == ["3"]


def _dated(i, created_at):
    return json.dumps({
        "id": i, "from_node": "lab-ovh", "to_node": "workstation-lc",
        "kind": "status", "content": "hello", "card": 1, "created_at": created_at,
    })


@pytest.mark.parametrize("held_back", ["\r\n", "}\r\n"], ids=["newline-late", "brace-late"])
def test_first_start_classifies_only_complete_lines(tmp_path, held_back):
    """gpt-lc validate #7097: first start must classify on the same last-newline
    snapshot that delivery reads. A JSON-complete row 2 (created_at=940, older than
    the 30 s grace at now=1000) with no newline yet used to be classified stale
    (cursor 2, offset 0), so it was never pushed once its CRLF landed. A row missing
    its closing brace was pushed once. Both shapes are the same half-written line,
    so both must be pushed exactly once."""
    tail = _dated(2, 940) + "\r\n"
    cut = len(held_back)
    chan = _chan(tmp_path, (_dated(1, 900) + "\r\n" + tail[:-cut]).encode())
    assert _pushed_ids(chan.poll(now=1_000)) == []
    assert chan.cursor["last_pushed_id"] == 1  # row 1 is stale; row 2 is not read yet
    assert chan.cursor["offset"] == len((_dated(1, 900) + "\r\n").encode())
    _append(chan, tail[-cut:].encode())
    assert _pushed_ids(chan.poll(now=1_001)) == ["2"]
    assert _pushed_ids(chan.poll(now=1_002)) == []  # exactly once
    assert chan.cursor["offset"] == chan.inbox.stat().st_size
