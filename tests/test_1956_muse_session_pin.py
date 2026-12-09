"""Card #1956: a cell.yaml-pinned ``session_id`` drives muse resume.

muse has no ``--session-id`` pin-at-creation flag — it resumes via the
``resume`` SUBCOMMAND (``--last`` / ``<uuid>`` / an interactive picker).
Before this change ``_build_muse_argv`` always used workspace discovery
(``_muse_has_session_for`` → ``--last`` or fresh) and ignored the pinned
UUID entirely, so pinning a session for the meta-muse cell had no effect.

The contract tested here:

* pin set + present in muse's own session index → argv is the EXACT
  ``--last`` resume argv with ONLY ``--last`` replaced by the uuid.
* pin set + missing from the index, or index missing/unreadable/corrupt →
  REFUSE (``CellError``; ``run_spawn`` surfaces it as a spawn refusal).
  NEVER fall back to ``--last`` or a fresh session — either would silently
  run the wrong conversation while looking like a working pinned resume.
* no pin → behaviour byte-identical (workspace discovery, ``--last`` or
  fresh-with-starter).
* malformed uuid in cell.yaml → refused at load by the installed
  swarph-shared (proven here through ``swarph_cli.cell.load_cell``; no
  load-level change in ``src/swarph_cli/cell.py`` was needed).
"""

from __future__ import annotations

import os
import sqlite3
import types
import uuid
from pathlib import Path

import pytest
import yaml

from swarph_cli.cell import CellError, load_cell
from swarph_cli.commands import spawn
from swarph_cli.commands.spawn import _build_muse_argv, run_spawn


PIN = "11111111-2222-3333-4444-555555555555"
OTHER_UUID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

_SEQ = [0]


def _index(tmp_path: Path, session_ids=()) -> Path:
    """A minimal stand-in for muse's own session index.

    Only the columns the code reads: ``sessions(session_id,
    workspace_root, prompt_count)``. Rows are RETAINED (prompt_count 1):
    `--last` ignores zero-prompt stubs, so a bare row must mean a session
    muse would actually resume. Fresh file per call so fixtures never
    share state.
    """
    _SEQ[0] += 1
    db = tmp_path / f"pin-index-{_SEQ[0]}.db"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE sessions (session_id TEXT, workspace_root TEXT, prompt_count INTEGER)"
    )
    for sid in session_ids:
        con.execute(
            "INSERT INTO sessions VALUES (?, ?, 1)", (sid, str(tmp_path))
        )
    con.commit()
    con.close()
    return db


def _cell(cwd: Path, session_id=None):
    return types.SimpleNamespace(
        name="meta-muse",
        cwd=cwd,
        session_id=session_id,
        starter_prompt_path=None,
    )


def _muse_cell_yaml(tmp_path: Path, session_id=None) -> Path:
    payload = {
        "schema_version": "v1",
        "name": "meta-muse",
        "role": "meta-muse",
        "cwd": str(tmp_path),
        "provider": "muse",
    }
    if session_id is not None:
        payload["session_id"] = session_id
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    return p


# --- 1. pinned argv ---------------------------------------------------------

def test_pinned_id_replaces_only_last(tmp_path, monkeypatch):
    """The pinned argv is the --last argv with ONLY --last swapped out."""
    monkeypatch.setattr(
        spawn, "_MUSE_SESSION_INDEX", str(_index(tmp_path, [PIN]))
    )
    cell = _cell(tmp_path, PIN)
    assert _build_muse_argv(cell, False, []) == [
        "muse", "--disable-sandbox", "resume", PIN,
    ]


def test_pinned_argv_is_identical_to_last_apart_from_the_uuid(
    tmp_path, monkeypatch
):
    """Passthrough, root option, and approval posture are untouched."""
    monkeypatch.setattr(
        spawn, "_MUSE_SESSION_INDEX", str(_index(tmp_path, [PIN]))
    )
    passthrough = ["--model", "x", "--verbose"]
    pinned = _build_muse_argv(_cell(tmp_path, PIN), False, passthrough)
    assert pinned == [
        "muse", "--disable-sandbox", "resume", PIN, *passthrough,
    ]
    for unsafe in ("--yolo", "--disable-approval", "--trust-workspace"):
        assert unsafe not in pinned


def test_membrane_build_argv_honours_the_pin(tmp_path, monkeypatch):
    """The membrane seam (what run_spawn calls) carries the pin through."""
    monkeypatch.setattr(
        spawn, "_MUSE_SESSION_INDEX", str(_index(tmp_path, [PIN]))
    )
    argv = spawn.MEMBRANES["muse"].build_argv(
        _cell(tmp_path, PIN),
        session_id=PIN,
        no_starter=False,
        passthrough=[],
        effective_role=None,
    )
    assert argv == ["muse", "--disable-sandbox", "resume", PIN]


# --- 2/3. refusal ------------------------------------------------------------

def test_pinned_id_missing_from_index_is_refused(tmp_path, monkeypatch):
    """Pin present in cell.yaml but absent from the index: no argv, no start."""
    monkeypatch.setattr(
        spawn, "_MUSE_SESSION_INDEX", str(_index(tmp_path, [OTHER_UUID]))
    )
    with pytest.raises(CellError, match="not found in"):
        _build_muse_argv(_cell(tmp_path, PIN), False, [])


def test_pinned_id_with_empty_index_is_refused(tmp_path, monkeypatch):
    """An index that knows NO session is the same refusal, not a fresh start."""
    monkeypatch.setattr(spawn, "_MUSE_SESSION_INDEX", str(_index(tmp_path)))
    with pytest.raises(CellError, match="not found in"):
        _build_muse_argv(_cell(tmp_path, PIN), False, [])


def test_pinned_id_with_missing_index_file_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(
        spawn, "_MUSE_SESSION_INDEX", str(tmp_path / "absent.db")
    )
    with pytest.raises(CellError, match="not found in"):
        _build_muse_argv(_cell(tmp_path, PIN), False, [])


def test_pinned_id_with_directory_as_index_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(spawn, "_MUSE_SESSION_INDEX", str(tmp_path))
    with pytest.raises(CellError, match="not found in"):
        _build_muse_argv(_cell(tmp_path, PIN), False, [])


def test_pinned_id_with_corrupt_index_is_refused(tmp_path, monkeypatch):
    broken = tmp_path / "corrupt.db"
    broken.write_bytes(b"this is not sqlite")
    monkeypatch.setattr(spawn, "_MUSE_SESSION_INDEX", str(broken))
    with pytest.raises(CellError, match="not found in"):
        _build_muse_argv(_cell(tmp_path, PIN), False, [])


def test_refusal_names_the_pin_and_says_no_fallback(tmp_path, monkeypatch):
    """The message must tell the operator the pin was kept, not replaced."""
    monkeypatch.setattr(spawn, "_MUSE_SESSION_INDEX", str(_index(tmp_path)))
    with pytest.raises(CellError) as excinfo:
        _build_muse_argv(_cell(tmp_path, PIN), False, [])
    message = str(excinfo.value)
    assert PIN in message
    assert "fresh" in message  # names the fallback it refused to take


# --- 4. no pin: unchanged ----------------------------------------------------

def test_no_pin_still_resumes_last_when_workspace_known(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        spawn, "_MUSE_SESSION_INDEX", str(_index(tmp_path, [OTHER_UUID]))
    )
    # The workspace row keys resume even though its uuid is not the pin —
    # discovery is workspace-scoped, exactly as before.
    assert _build_muse_argv(_cell(tmp_path), False, []) == [
        "muse", "--disable-sandbox", "resume", "--last",
    ]


def test_no_pin_still_starts_fresh_when_workspace_unknown(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(spawn, "_MUSE_SESSION_INDEX", str(_index(tmp_path)))
    assert _build_muse_argv(_cell(tmp_path), False, []) == [
        "muse", "--disable-sandbox",
    ]


def test_no_pin_still_starts_fresh_when_index_unreadable(
    tmp_path, monkeypatch
):
    """>>> THE OPPOSITE FAILURE DIRECTION FROM THE PINNED CASE. <<< Without
    a pin, an unreadable index resolves toward the recoverable side
    (fresh); WITH a pin it refuses. These two tests pin that asymmetry."""
    monkeypatch.setattr(spawn, "_MUSE_SESSION_INDEX", str(tmp_path / "absent.db"))
    assert _build_muse_argv(_cell(tmp_path), False, []) == [
        "muse", "--disable-sandbox",
    ]


# --- 5. malformed uuid refused at load ---------------------------------------

def test_malformed_uuid_in_cell_yaml_is_refused_at_load(tmp_path):
    """Proves the installed swarph-shared already validate_uuid_str()s
    session_id — so no load-level change in src/swarph_cli/cell.py."""
    bad = tmp_path / "bad-cell.yaml"
    bad.write_text(
        yaml.safe_dump(
            {
                "schema_version": "v1",
                "name": "meta-muse",
                "role": "meta-muse",
                "cwd": str(tmp_path),
                "provider": "muse",
                "session_id": "not-a-uuid",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(CellError, match="not a valid UUID"):
        load_cell(bad)


def test_well_formed_uuid_in_cell_yaml_loads_normalised(tmp_path):
    upper = str(uuid.UUID(PIN)).upper()
    path = _muse_cell_yaml(tmp_path, session_id=upper)
    assert load_cell(path).session_id == PIN


# --- run_spawn surface -------------------------------------------------------

def test_run_spawn_refuses_a_pin_missing_from_the_index(
    tmp_path, monkeypatch, capsys, isolated_xdg
):
    """End to end through run_spawn: refusal, rc 1, no launch attempted."""
    _ = isolated_xdg
    monkeypatch.setattr(spawn, "_MUSE_SESSION_INDEX", str(_index(tmp_path)))
    cell_yaml = _muse_cell_yaml(tmp_path, session_id=PIN)
    rc = run_spawn([str(cell_yaml)])
    assert rc == 1
    captured = capsys.readouterr()
    assert "not found in" in captured.err
    assert PIN in captured.err


def test_run_spawn_dry_run_with_a_known_pin_succeeds(
    tmp_path, monkeypatch, capsys, isolated_xdg
):
    """The happy path through run_spawn: rc 0 and the pinned argv shown."""
    _ = isolated_xdg
    monkeypatch.setattr(
        spawn, "_MUSE_SESSION_INDEX", str(_index(tmp_path, [PIN]))
    )
    cell_yaml = _muse_cell_yaml(tmp_path, session_id=PIN)
    rc = run_spawn([str(cell_yaml), "--dry-run"])
    assert rc == 0
    captured = capsys.readouterr()
    assert PIN in captured.err
    assert "--last" not in captured.err


# --- 6. EACCES hardening (build #8400) ----------------------------------------

def _assert_clean_pinned_refusal(capsys, cell_yaml_path):
    """Shared pins for the EACCES refusal surface (both simulations below).

    Returns the captured stderr. Asserts: rc is checked by callers; here the
    refusal is ONE line (``swarph spawn: ...``), names the pin, never falls
    back to ``--last``, and carries no traceback.
    """
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert "Traceback" not in captured.out
    refusal = [l for l in captured.err.splitlines() if "swarph spawn:" in l]
    assert len(refusal) == 1
    assert "not found in" in refusal[0]
    assert PIN in refusal[0]
    assert "--last" not in captured.err
    assert "--last" not in captured.out
    return captured


@pytest.mark.skipif(
    os.name != "posix",
    reason="POSIX mode-bit traverse test; synthetic-EACCES twin covers "
    "other platforms",
)
def test_pinned_eacces_parent_dir_is_refused_without_traceback(
    tmp_path, monkeypatch, capsys, isolated_xdg
):
    """REAL traverse-permission failure: the index lives under a 0o000 dir.

    No stat/open inside that directory can succeed for a non-root uid, so
    the old ``is_file()`` pre-check raised PermissionError straight out of
    ``_muse_session_exists`` — a traceback instead of the refusal. Skipped
    on non-POSIX platforms (os.geteuid does not exist there; the
    monkeypatched test below proves the escape is gone on every platform
    regardless of uid) and for root, where permission bits do not apply.
    """
    if os.geteuid() == 0:
        pytest.skip("root bypasses permission bits; EACCES cannot trigger")
    _ = isolated_xdg
    locked = tmp_path / "no-traverse"
    locked.mkdir(mode=0o000)
    try:
        monkeypatch.setattr(
            spawn, "_MUSE_SESSION_INDEX", str(locked / "session-index.db")
        )
        membrane = spawn.MEMBRANES["muse"]

        def _no_launch(*args, **kwargs):  # pragma: no cover - tripwire
            raise AssertionError("refusal must return before launch")

        monkeypatch.setattr(membrane, "launch", _no_launch)
        cell_yaml = _muse_cell_yaml(tmp_path, session_id=PIN)
        rc = run_spawn([str(cell_yaml)])
    finally:
        locked.chmod(0o700)
    assert rc == 1
    _assert_clean_pinned_refusal(capsys, cell_yaml)
    # The no-pin direction under the same EACCES still fails toward fresh.
    assert spawn._muse_has_session_for(tmp_path) is False


def test_pinned_connect_eacces_is_refused_without_traceback(
    tmp_path, monkeypatch, capsys, isolated_xdg
):
    """SYNTHETIC EACCES: the stat AND the sqlite open raise PermissionError.

    Platform-independent twin of the 0o000-directory test above (which
    root skips): proves no PermissionError escapes from EITHER helper,
    pinned or not, and that the pinned run_spawn surface still refuses
    cleanly with rc 1, no traceback, no ``--last`` fallback, no launch.
    Against the pre-fix code this test fails with the raw PermissionError
    escaping (the stat patch hits the unguarded ``is_file()`` pre-check).
    """
    _ = isolated_xdg
    idx = _index(tmp_path, [PIN])  # built BEFORE the FS starts failing
    monkeypatch.setattr(spawn, "_MUSE_SESSION_INDEX", str(idx))
    # The stat half of the simulation: an untraversable parent makes even
    # the existence probe raise EACCES on platforms where pathlib does not
    # swallow it. The old ``is_file()`` pre-check sat OUTSIDE the try block,
    # so this exact raise escaped as a traceback; the fixed code never
    # stats, so the patch is inert there by construction.
    real_is_file = Path.is_file

    def _eacces_stat(self):
        if str(self) == str(idx):
            raise PermissionError(13, "Permission denied")
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", _eacces_stat)
    # The open half: the guarded ``mode=ro`` open meets the same EACCES.
    real_connect = sqlite3.connect

    def _eacces_on_index(*args, **kwargs):
        if args and str(idx) in str(args[0]):
            raise PermissionError(13, "Permission denied")
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", _eacces_on_index)
    # Both helpers fail closed instead of raising.
    assert spawn._muse_session_exists(PIN) is False
    assert spawn._muse_has_session_for(tmp_path) is False
    # Pinned argv construction refuses (no PermissionError escapes).
    with pytest.raises(CellError, match="not found in"):
        _build_muse_argv(_cell(tmp_path, PIN), False, [])
    # End to end: rc 1, one-line refusal, no traceback, no launch.
    membrane = spawn.MEMBRANES["muse"]

    def _no_launch(*args, **kwargs):  # pragma: no cover - tripwire
        raise AssertionError("refusal must return before launch")

    monkeypatch.setattr(membrane, "launch", _no_launch)
    cell_yaml = _muse_cell_yaml(tmp_path, session_id=PIN)
    assert run_spawn([str(cell_yaml)]) == 1
    _assert_clean_pinned_refusal(capsys, cell_yaml)


@pytest.fixture
def isolated_xdg(tmp_path, monkeypatch):
    config_root = tmp_path / "config"
    state_root = tmp_path / "state"
    config_root.mkdir()
    state_root.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_root))
    monkeypatch.setenv("XDG_STATE_HOME", str(state_root))
    yield tmp_path
