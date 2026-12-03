"""Card #1928: channel-serve marks an informational DM read only after its
push to the host succeeded (lab ruling on drop 115044: fyi/status/answer only;
a question or any other kind stays unread until the cell replies or acks).

Fake host = the server's stdout/stdin. Fake gateway = a real HTTP server on
loopback that records every POST /messages/{id}/read.
"""
from __future__ import annotations

import io
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import swarph_cli.channel as ch

CELL = "cell-r1"


def _row(i, kind="fyi", to=CELL, body="hello"):
    return json.dumps({"id": i, "from_node": "lab-ovh", "to_node": to, "kind": kind,
                       "content": body, "card": 1})


def _chan(tmp_path, rows):
    inbox = tmp_path / "inbox.log"
    inbox.write_text("\n".join(rows) + "\n", encoding="utf-8")
    c = ch.Channel(CELL, inbox, tmp_path / "channel_cursor.json", tmp_path / "channel_heartbeat.json")
    return c


def _arm(c, tmp_path, rows):
    """First poll arms the cursor (rows are fresh: created_at absent -> pushed by
    the normal path once appended after arming)."""
    c.poll(now=1_000_000.0)
    with open(c.inbox, "a", encoding="utf-8") as fh:
        fh.write("\n".join(rows) + "\n")


class Recorder:
    """Fake receipt: records each batch; confirms the ids ok(id) accepts."""
    def __init__(self, ok=lambda i: True):
        self.batches = []
        self.ok = ok

    def __call__(self, ids):
        self.batches.append(list(ids))
        return {i for i in ids if self.ok(i)}

    @property
    def calls(self):
        return [i for b in self.batches for i in b]


class Host(io.StringIO):
    """A fake host pipe. fail_ids: DM ids whose notification write raises."""
    def __init__(self, fail_ids=()):
        super().__init__()
        self.fail_ids = {str(i) for i in fail_ids}

    def write(self, s):
        try:
            meta = json.loads(s)["params"]["meta"]
        except (ValueError, KeyError, TypeError):
            meta = {}
        if meta.get("id") in self.fail_ids:
            raise BrokenPipeError("host went away")
        return super().write(s)


def _pushed_ids(host):
    out = []
    for line in host.getvalue().splitlines():
        meta = json.loads(line).get("params", {}).get("meta", {})
        if meta.get("id"):
            out.append(int(meta["id"]))
    return out


# -- the kind rule --------------------------------------------------------------------

@pytest.mark.parametrize("kind,marked", [
    ("fyi", True), ("status", True), ("answer", True), ("FYI", True),
    ("question", False), ("offer", False), ("request", False), ("", False), ("ask", False),
])
def test_only_informational_kinds_are_marked_after_a_push(tmp_path, monkeypatch, kind, marked):
    c = _chan(tmp_path, [])
    _arm(c, tmp_path, [_row(101, kind=kind)])
    c.receipt = rec = Recorder()
    host = Host()
    monkeypatch.setattr(ch.sys, "stdout", host)
    assert ch.push(c, c.poll(now=1_000_001.0)) == 0
    assert _pushed_ids(host) == [101], "the DM itself is always pushed"
    assert rec.calls == ([101] if marked else [])


def test_a_question_pushed_ok_stays_unread_and_an_fyi_is_marked_once(tmp_path, monkeypatch):
    c = _chan(tmp_path, [])
    _arm(c, tmp_path, [_row(201, "question"), _row(202, "fyi")])
    c.receipt = rec = Recorder()
    monkeypatch.setattr(ch.sys, "stdout", Host())
    ch.push(c, c.poll(now=1_000_001.0))
    for t in (2, 3, 4):                       # later polls: nothing new, nothing re-marked
        ch.push(c, c.poll(now=1_000_000.0 + t))
    assert rec.calls == [202]


# -- push error -----------------------------------------------------------------------

def test_a_push_error_leaves_that_dm_unread(tmp_path, monkeypatch, capsys):
    c = _chan(tmp_path, [])
    _arm(c, tmp_path, [_row(301), _row(302), _row(303)])
    c.receipt = rec = Recorder()
    host = Host(fail_ids=[302])
    monkeypatch.setattr(ch.sys, "stdout", host)
    assert ch.push(c, c.poll(now=1_000_001.0)) == 1
    assert _pushed_ids(host) == [301, 303]
    assert rec.calls == [301, 303], "302's write failed: no receipt"
    err = capsys.readouterr().err
    assert "1 notification(s) not written" in err and "302" not in err


# -- restart --------------------------------------------------------------------------

def test_restart_between_push_and_receipt_sends_it_once(tmp_path, monkeypatch):
    c = _chan(tmp_path, [])
    _arm(c, tmp_path, [_row(401)])
    c.receipt = Recorder()
    monkeypatch.setattr(ch.sys, "stdout", Host())
    for note in c.poll(now=1_000_001.0):      # pushed and queued, then the process dies
        ch._write(note)
        if ch._frame_id(note):
            c.delivered(ch._frame_id(note))
    c2 = ch.Channel(CELL, c.inbox, c.cursor_path, c.heartbeat_path)
    c2.receipt = rec = Recorder()
    ch.push(c2, c2.poll(now=1_000_002.0))
    assert rec.calls == [401], "the queued receipt is not skipped"
    c3 = ch.Channel(CELL, c.inbox, c.cursor_path, c.heartbeat_path)
    c3.receipt = rec3 = Recorder()
    ch.push(c3, c3.poll(now=1_000_003.0))
    assert rec3.calls == [], "and not re-marked on the next restart"


def test_restart_after_the_receipt_neither_remarks_nor_repushes(tmp_path, monkeypatch):
    c = _chan(tmp_path, [])
    _arm(c, tmp_path, [_row(501)])
    c.receipt = Recorder()
    monkeypatch.setattr(ch.sys, "stdout", Host())
    ch.push(c, c.poll(now=1_000_001.0))
    c2 = ch.Channel(CELL, c.inbox, c.cursor_path, c.heartbeat_path)
    c2.receipt = rec = Recorder()
    host = Host()
    monkeypatch.setattr(ch.sys, "stdout", host)
    ch.push(c2, c2.poll(now=1_000_002.0))
    assert rec.calls == [] and _pushed_ids(host) == []
    assert "receipt_pending" not in json.loads(c.cursor_path.read_text())


def test_a_failed_receipt_is_not_retried_and_logs_counts_only(tmp_path, monkeypatch, capsys):
    c = _chan(tmp_path, [])
    _arm(c, tmp_path, [_row(601, body="SECRET-BODY-601"), _row(602)])
    c.receipt = rec = Recorder(ok=lambda i: i != 601)
    monkeypatch.setattr(ch.sys, "stdout", Host())
    ch.push(c, c.poll(now=1_000_001.0))
    for t in (2, 3):
        ch.push(c, c.poll(now=1_000_000.0 + t))
    assert rec.calls == [601, 602], "one attempt per DM, never a retry"
    err = capsys.readouterr().err
    assert "1 marked read, 1 not marked (left unread)" in err
    assert "601" not in err and "602" not in err and "SECRET" not in err


def test_receipts_off_when_the_gateway_is_unset(monkeypatch, capsys):
    monkeypatch.delenv("MESH_GATEWAY_URL", raising=False)
    assert ch.make_receipt(CELL) is None
    assert "read receipts off: MESH_GATEWAY_URL is not set" in capsys.readouterr().err


# -- end to end: real serve(), fake host on stdio, fake gateway on a real socket ---------

class _Gateway(BaseHTTPRequestHandler):
    """The bulk route as mesh-gateway main serves it: marks ids whose read_at is
    NULL, returns them in `ids`, everything else in `skipped`."""
    posts: list = []
    down = False
    read: set = set()

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        req = json.loads(self.rfile.read(n) or b"{}")
        ids = req.get("ids") or []
        type(self).posts.append((self.path, ids, self.headers.get("Authorization")))
        if type(self).down or self.path != "/messages/read":
            code = 503 if type(self).down else 404
            # Even the failure echoes the ids: only the status says it failed.
            body = json.dumps({"ids": ids, "detail": "down"}).encode()
        else:
            code = 200
            marked = [i for i in ids if i not in type(self).read]
            type(self).read.update(marked)
            body = json.dumps({"read_at": "2026-12-03T16:00:00Z", "ids": marked,
                               "skipped": [i for i in ids if i not in marked]}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def gateway():
    _Gateway.posts, _Gateway.down, _Gateway.read = [], False, set()
    srv = HTTPServer(("127.0.0.1", 0), _Gateway)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def _serve(tmp_path, monkeypatch, gateway, rows, host):
    monkeypatch.setenv("SWARPH_SELF", CELL)
    monkeypatch.setenv("SWARPH_CHANNEL_CELL", CELL)
    monkeypatch.setenv("SWARPH_CHANNEL", "allowlisted")
    monkeypatch.setenv("MESH_GATEWAY_URL", gateway)
    from swarph_cli.commands import mesh as _mesh
    monkeypatch.setattr(_mesh, "_resolve_token", lambda cell, tf, **k: "peer-token-xyz")
    c = _chan(tmp_path, [])
    _arm(c, tmp_path, rows)
    c.receipt = ch.make_receipt(CELL)
    init = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    monkeypatch.setattr(ch.sys, "stdin", io.StringIO(init + "\n"))
    monkeypatch.setattr(ch.sys, "stdout", host)
    monkeypatch.setattr(ch, "POLL_S", 3600)       # only the post-initialize poll runs
    ch.serve(c)
    return c


def test_serve_end_to_end_marks_only_pushed_informational_dms(tmp_path, monkeypatch, gateway, capsys):
    _Gateway.read = {705}                         # the cell already acked 705 by hand
    host = Host(fail_ids=[703])
    c = _serve(tmp_path, monkeypatch, gateway,
               [_row(701, "fyi"), _row(702, "question"), _row(703, "answer"), _row(704, "status"),
                _row(705, "fyi")], host)
    assert _pushed_ids(host) == [701, 702, 704, 705]
    # One bulk POST: 702 is a question, 703's push failed; neither is sent.
    assert [(p, ids) for p, ids, _ in _Gateway.posts] == [("/messages/read", [701, 704, 705])]
    assert all(a == "Bearer peer-token-xyz" for _, _, a in _Gateway.posts)
    assert _Gateway.read == {701, 704, 705}
    # 705 came back skipped (already read): counted as not marked, never re-marked.
    assert "2 marked read, 1 not marked (left unread)" in capsys.readouterr().err
    assert "receipt_pending" not in json.loads(c.cursor_path.read_text())


def test_serve_end_to_end_gateway_down_marks_nothing_and_does_not_retry(tmp_path, monkeypatch, gateway, capsys):
    _Gateway.down = True
    c = _serve(tmp_path, monkeypatch, gateway, [_row(711, "fyi"), _row(712, "status")], Host())
    assert [(p, ids) for p, ids, _ in _Gateway.posts] == [("/messages/read", [711, 712])]
    assert "0 marked read, 2 not marked (left unread)" in capsys.readouterr().err
    _Gateway.down = False
    ch.push(c, c.poll(now=1_000_010.0))
    assert len(_Gateway.posts) == 1, "a failed batch is never re-posted"
    assert _Gateway.read == set()


def test_each_id_leaves_the_durable_queue_before_its_post(tmp_path, monkeypatch):
    """A crash during the POST must not leave the ids queued for a second POST."""
    c = _chan(tmp_path, [])
    _arm(c, tmp_path, [_row(801), _row(802)])
    seen = []

    def receipt(ids):
        on_disk = json.loads(c.cursor_path.read_text()).get("receipt_pending", [])
        seen.append((list(ids), [i for i in ids if i in on_disk]))
        return set(ids)
    c.receipt = receipt
    monkeypatch.setattr(ch.sys, "stdout", Host())
    ch.push(c, c.poll(now=1_000_001.0))
    assert seen == [([801, 802], [])], "one batch, already off the durable queue"
