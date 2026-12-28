"""Card #2204. mesh wait reads the inbox only when its stat triple changed."""
from __future__ import annotations

import argparse
import json
import threading
import time
from pathlib import Path

import swarph_cli.commands.mesh as mesh_mod


def _row(i, to, kind="status", body="hello", frm="lab-ovh"):
    return json.dumps({
        "id": i, "from_node": frm, "to_node": to, "kind": kind, "content": body, "card": 1,
    })


def _side(tmp_path: Path, cell: str = "stat-cell") -> Path:
    side = tmp_path / cell / "mesh-sidecar"
    side.mkdir(parents=True)
    return side


def _args(cell: str, max_wait_s: float) -> argparse.Namespace:
    return argparse.Namespace(self_name=cell, max_wait_s=max_wait_s, since=None)


def _run_in_thread(args, out: dict, monkeypatch=None):
    out["rc"] = mesh_mod._run_wait(args)


def test_unchanged_inbox_reads_once(tmp_path, monkeypatch, capsys):
    """Unchanged inbox over several turns calls _wait_pending exactly once."""
    import os
    os.environ["SWARPH_STATE"] = str(tmp_path)
    cell = "stat-cell"
    side = _side(tmp_path, cell)
    (side / "wait_cursor.json").write_text(json.dumps({"last_delivered_id": 0}) + "\n")
    (side / "inbox.log").write_text("", encoding="utf-8")

    real = mesh_mod._wait_pending
    calls = []
    def counting(text, c, last_id):
        calls.append(1)
        return real(text, c, last_id)
    monkeypatch.setattr(mesh_mod, "_wait_pending", counting)

    rc = mesh_mod._run_wait(_args(cell, 0.5))
    assert rc == 0
    assert len(calls) == 1, f"expected exactly 1 read, got {len(calls)}"


def test_shorter_replacement_with_new_dm_is_delivered(tmp_path, monkeypatch, capsys):
    """After idle turns, a SHORTER inbox with a new DM row is read and delivered."""
    import os
    os.environ["SWARPH_STATE"] = str(tmp_path)
    cell = "stat-cell"
    side = _side(tmp_path, cell)
    (side / "wait_cursor.json").write_text(json.dumps({"last_delivered_id": 0}) + "\n")
    inbox = side / "inbox.log"
    # Long initial content (foreign rows), so the replacement is shorter.
    inbox.write_text(
        "\n".join(_row(i + 100, "other-cell", body="x" * 200) for i in range(10)) + "\n",
        encoding="utf-8",
    )

    real = mesh_mod._wait_pending
    calls = []
    def counting(text, c, last_id):
        calls.append(1)
        return real(text, c, last_id)
    monkeypatch.setattr(mesh_mod, "_wait_pending", counting)

    out = {}
    t = threading.Thread(target=_run_in_thread, args=(_args(cell, 5.0), out))
    t.start()
    time.sleep(0.5)
    assert len(calls) == 1, f"expected 1 read before replace, got {len(calls)}"
    new_size = len((_row(1, cell, body="fresh") + "\n").encode())
    assert new_size < inbox.stat().st_size
    inbox.write_text(_row(1, cell, body="fresh") + "\n", encoding="utf-8")
    t.join(timeout=5)
    assert not t.is_alive()
    assert out.get("rc") == 0
    captured = capsys.readouterr()
    assert "id=1 " in captured.out
    assert len(calls) == 2, f"expected reads 1 -> 2, got {len(calls)}"


def test_appended_dm_is_delivered(tmp_path, monkeypatch, capsys):
    """A plain append of a new DM row is read and delivered."""
    import os
    os.environ["SWARPH_STATE"] = str(tmp_path)
    cell = "stat-cell"
    side = _side(tmp_path, cell)
    (side / "wait_cursor.json").write_text(json.dumps({"last_delivered_id": 0}) + "\n")
    inbox = side / "inbox.log"
    inbox.write_text("", encoding="utf-8")

    real = mesh_mod._wait_pending
    calls = []
    def counting(text, c, last_id):
        calls.append(1)
        return real(text, c, last_id)
    monkeypatch.setattr(mesh_mod, "_wait_pending", counting)

    out = {}
    t = threading.Thread(target=_run_in_thread, args=(_args(cell, 5.0), out))
    t.start()
    time.sleep(0.5)
    assert len(calls) == 1, f"expected 1 read before append, got {len(calls)}"
    inbox.write_text(_row(7, cell, body="later") + "\n", encoding="utf-8")
    t.join(timeout=5)
    assert not t.is_alive()
    assert out.get("rc") == 0
    captured = capsys.readouterr()
    assert "id=7 " in captured.out
    assert len(calls) == 2, f"expected reads 1 -> 2, got {len(calls)}"


def test_appended_dm_frame_rearm_and_cursor(tmp_path, monkeypatch, capsys):
    """Regression guard: appended DM prints frame + re-arm line, cursor advances."""
    import os
    os.environ["SWARPH_STATE"] = str(tmp_path)
    cell = "stat-cell"
    side = _side(tmp_path, cell)
    (side / "wait_cursor.json").write_text(json.dumps({"last_delivered_id": 0}) + "\n")
    inbox = side / "inbox.log"
    inbox.write_text("", encoding="utf-8")

    out = {}
    t = threading.Thread(target=_run_in_thread, args=(_args(cell, 5.0), out))
    t.start()
    time.sleep(0.5)
    inbox.write_text(_row(7, cell, body="later") + "\n", encoding="utf-8")
    t.join(timeout=5)
    assert not t.is_alive()
    assert out.get("rc") == 0
    captured = capsys.readouterr()
    assert "id=7 " in captured.out
    assert captured.out.strip().splitlines()[-1] == f"swarph mesh wait --once --as {cell}"
    cursor = json.loads((side / "wait_cursor.json").read_text(encoding="utf-8"))
    assert cursor["last_delivered_id"] == 7
