"""Wake watchdog recognizes tmux:, muse:, and codex: monitor deliver sinks (card #1821)."""
from __future__ import annotations

import shlex

import pytest

from swarph_cli.scripts.wake_watchdog import scan

MUSE_CELL = "meta-muse"
MUSE_SINK = "muse:01a1f43f-b017-7152-b595-349c8ad82471"
CODEX_CELL = "codex-peer"
CODEX_SINK = "codex:019c0000-0000-7000-8000-000000000001"
TMUX_CELL = "tmux-peer"
TMUX_SINK = "tmux:tmux-peer:0"

PYTHON_MODULE = ["/usr/bin/python3", "-m", "swarph_cli"]
SWARPH_BIN = ["swarph"]


def _inbox(tmp_path, cell: str) -> dict[str, str]:
    return {cell: str(tmp_path / cell / "mesh-sidecar" / "inbox.log")}


def test_meta_muse_live_argv_prevents_outage(tmp_path):
    argv = [
        "/usr/bin/python3",
        "-m",
        "swarph_cli",
        "monitor",
        "start",
        "--as",
        "meta-muse",
        "--deliver",
        "muse:01a1f43f-b017-7152-b595-349c8ad82471",
        "--deliver",
        "pull",
    ]
    cells = _inbox(tmp_path, MUSE_CELL)
    listing = [shlex.join(argv)]
    state = {}
    assert scan(cells, listing, state, now=0) == []
    assert scan(cells, listing, state, now=120) == []
    assert state[MUSE_CELL]["missing_since"] is None
    assert state[MUSE_CELL].get("outage") is not True


@pytest.mark.parametrize(
    ("cell", "argv"),
    [
        pytest.param(
            MUSE_CELL,
            [*PYTHON_MODULE, "monitor", "start", f"--as={MUSE_CELL}", f"--deliver={MUSE_SINK}"],
            id="muse-module-equals-only",
        ),
        pytest.param(
            MUSE_CELL,
            [*PYTHON_MODULE, "monitor", "start", "--as", MUSE_CELL, f"--deliver={MUSE_SINK}", "--deliver", "pull"],
            id="muse-module-equals-with-pull",
        ),
        pytest.param(
            MUSE_CELL,
            [*PYTHON_MODULE, "monitor", "start", "--as", MUSE_CELL, "--deliver", MUSE_SINK],
            id="muse-module-space-only",
        ),
        pytest.param(
            MUSE_CELL,
            [*SWARPH_BIN, "monitor", "start", "--as", MUSE_CELL, "--deliver", MUSE_SINK],
            id="muse-swarph-space-only",
        ),
        pytest.param(
            MUSE_CELL,
            ["/usr/local/bin/swarph", "monitor", "start", f"--as={MUSE_CELL}", f"--deliver={MUSE_SINK}", "--deliver=pull"],
            id="muse-swarph-equals-with-pull",
        ),
        pytest.param(
            CODEX_CELL,
            [*PYTHON_MODULE, "monitor", "start", "--as", CODEX_CELL, "--deliver", CODEX_SINK],
            id="codex-module-space-only",
        ),
        pytest.param(
            CODEX_CELL,
            [*PYTHON_MODULE, "monitor", "start", "--as", CODEX_CELL, "--deliver", CODEX_SINK, "--deliver", "pull"],
            id="codex-module-space-with-pull",
        ),
        pytest.param(
            CODEX_CELL,
            [*PYTHON_MODULE, "monitor", "start", f"--as={CODEX_CELL}", f"--deliver={CODEX_SINK}"],
            id="codex-module-equals-only",
        ),
        pytest.param(
            CODEX_CELL,
            [*PYTHON_MODULE, "monitor", "start", "--as", CODEX_CELL, f"--deliver={CODEX_SINK}", "--deliver=pull"],
            id="codex-module-equals-with-pull",
        ),
        pytest.param(
            CODEX_CELL,
            [*SWARPH_BIN, "monitor", "start", "--as", CODEX_CELL, "--deliver", CODEX_SINK],
            id="codex-swarph-space-only",
        ),
        pytest.param(
            CODEX_CELL,
            [*SWARPH_BIN, "monitor", "start", "--as", CODEX_CELL, "--deliver", CODEX_SINK, "--deliver", "pull"],
            id="codex-swarph-space-with-pull",
        ),
        pytest.param(
            CODEX_CELL,
            [*SWARPH_BIN, "monitor", "start", f"--as={CODEX_CELL}", f"--deliver={CODEX_SINK}"],
            id="codex-swarph-equals-only",
        ),
        pytest.param(
            CODEX_CELL,
            [*SWARPH_BIN, "monitor", "start", "--as", CODEX_CELL, f"--deliver={CODEX_SINK}", "--deliver", "pull"],
            id="codex-swarph-equals-with-pull",
        ),
        pytest.param(
            TMUX_CELL,
            [*PYTHON_MODULE, "monitor", "start", "--as", TMUX_CELL, "--deliver", TMUX_SINK],
            id="tmux-module-space",
        ),
        pytest.param(
            TMUX_CELL,
            [*PYTHON_MODULE, "monitor", "start", f"--as={TMUX_CELL}", f"--deliver={TMUX_SINK}"],
            id="tmux-module-equals",
        ),
        pytest.param(
            TMUX_CELL,
            [*SWARPH_BIN, "monitor", "start", "--as", TMUX_CELL, "--deliver", TMUX_SINK],
            id="tmux-swarph-space",
        ),
        pytest.param(
            TMUX_CELL,
            [*SWARPH_BIN, "monitor", "start", f"--as={TMUX_CELL}", f"--deliver={TMUX_SINK}"],
            id="tmux-swarph-equals",
        ),
    ],
)
def test_push_sink_prevents_outage(tmp_path, cell, argv):
    cells = _inbox(tmp_path, cell)
    listing = [shlex.join(argv)]
    state = {}
    assert scan(cells, listing, state, now=0) == []
    assert scan(cells, listing, state, now=120) == []
    assert state[cell]["missing_since"] is None
    assert state[cell].get("outage") is not True


@pytest.mark.parametrize(
    "monitor_argv",
    [
        pytest.param([*SWARPH_BIN, "monitor", "start", "--as", CODEX_CELL, "--deliver", "pull"], id="space-pull"),
        pytest.param([*PYTHON_MODULE, "monitor", "start", "--as", CODEX_CELL, "--deliver=pull"], id="equals-pull"),
    ],
)
def test_pull_only_monitor_requires_waiter(tmp_path, monitor_argv):
    cells = _inbox(tmp_path, CODEX_CELL)
    pull_listing = [shlex.join(monitor_argv)]
    state = {}
    assert scan(cells, pull_listing, state, now=0) == []
    assert scan(cells, pull_listing, state, now=120) == [CODEX_CELL]

    waiter_argv = [*SWARPH_BIN, "mesh", "wait", "--once", "--as", CODEX_CELL]
    combined_listing = [shlex.join(monitor_argv), shlex.join(waiter_argv)]
    state_with_waiter = {}
    assert scan(cells, combined_listing, state_with_waiter, now=0) == []
    assert scan(cells, combined_listing, state_with_waiter, now=120) == []
    assert state_with_waiter[CODEX_CELL]["missing_since"] is None
    assert state_with_waiter[CODEX_CELL].get("outage") is not True


@pytest.mark.parametrize(
    ("cell", "argv"),
    [
        pytest.param(
            MUSE_CELL,
            [*PYTHON_MODULE, "monitor", "start", "--as", "other-cell", "--deliver", MUSE_SINK],
            id="other-cell-muse",
        ),
        pytest.param(
            CODEX_CELL,
            [*SWARPH_BIN, "monitor", "start", "--as=other-cell", f"--deliver={CODEX_SINK}"],
            id="other-cell-codex",
        ),
        pytest.param(
            MUSE_CELL,
            ["/usr/bin/python3", "-c", repr(shlex.join([*PYTHON_MODULE, "monitor", "start", "--as", MUSE_CELL, "--deliver", MUSE_SINK]))],
            id="quoted-python-c-muse",
        ),
        pytest.param(
            CODEX_CELL,
            ["/usr/bin/python3", "-c", repr(shlex.join([*SWARPH_BIN, "monitor", "start", "--as", CODEX_CELL, "--deliver", CODEX_SINK]))],
            id="quoted-python-c-codex",
        ),
        pytest.param(
            MUSE_CELL,
            ["logger", shlex.join([*PYTHON_MODULE, "monitor", "start", "--as", MUSE_CELL, "--deliver", MUSE_SINK])],
            id="logger-muse",
        ),
        pytest.param(
            CODEX_CELL,
            ["logger", shlex.join([*SWARPH_BIN, "monitor", "start", "--as", CODEX_CELL, f"--deliver={CODEX_SINK}"])],
            id="logger-codex",
        ),
        pytest.param(
            MUSE_CELL,
            [*PYTHON_MODULE, "monitor", "start", "--as", MUSE_CELL, "--deliver", "muse:"],
            id="empty-target-muse-space",
        ),
        pytest.param(
            MUSE_CELL,
            [*PYTHON_MODULE, "monitor", "start", "--as", MUSE_CELL, "--deliver=muse:"],
            id="empty-target-muse-equals",
        ),
        pytest.param(
            CODEX_CELL,
            [*PYTHON_MODULE, "monitor", "start", "--as", CODEX_CELL, "--deliver", "codex:"],
            id="empty-target-codex-space",
        ),
        pytest.param(
            CODEX_CELL,
            [*PYTHON_MODULE, "monitor", "start", "--as", CODEX_CELL, "--deliver=codex:"],
            id="empty-target-codex-equals",
        ),
        pytest.param(
            TMUX_CELL,
            [*PYTHON_MODULE, "monitor", "start", "--as", TMUX_CELL, "--deliver", "tmux:"],
            id="empty-target-tmux-space",
        ),
        pytest.param(
            TMUX_CELL,
            [*PYTHON_MODULE, "monitor", "start", "--as", TMUX_CELL, "--deliver=tmux:"],
            id="empty-target-tmux-equals",
        ),
        pytest.param(
            MUSE_CELL,
            [*PYTHON_MODULE, "monitor", "start", "--as", MUSE_CELL, "--deliver", "pull"],
            id="non-push-pull-space",
        ),
        pytest.param(
            MUSE_CELL,
            [*PYTHON_MODULE, "monitor", "start", "--as", MUSE_CELL, "--deliver=pull"],
            id="non-push-pull-equals",
        ),
        pytest.param(
            MUSE_CELL,
            [*PYTHON_MODULE, "monitor", "start", "--as", MUSE_CELL, "--deliver", "stdout"],
            id="non-push-stdout",
        ),
        pytest.param(
            MUSE_CELL,
            [*PYTHON_MODULE, "monitor", "start", "--as", MUSE_CELL, "--deliver=none"],
            id="non-push-none",
        ),
        pytest.param(
            MUSE_CELL,
            [*PYTHON_MODULE, "monitor", "start", "--as", MUSE_CELL, "--deliver", "inbox"],
            id="non-push-inbox",
        ),
        pytest.param(
            MUSE_CELL,
            ["python3", "-m", "swarph_cli.other", "monitor", "start", "--as", MUSE_CELL, "--deliver", MUSE_SINK],
            id="wrong-module-muse",
        ),
        pytest.param(
            CODEX_CELL,
            ["python3", "-m", "swarph_cli.other", "monitor", "start", "--as", CODEX_CELL, f"--deliver={CODEX_SINK}"],
            id="wrong-module-codex",
        ),
    ],
)
def test_non_wake_monitor_allows_outage(tmp_path, cell, argv):
    cells = _inbox(tmp_path, cell)
    listing = [shlex.join(argv)]
    state = {}
    assert scan(cells, listing, state, now=0) == []
    assert scan(cells, listing, state, now=120) == [cell]


import contextlib  # noqa: E402
import io  # noqa: E402

from swarph_cli import escalation  # noqa: E402
from swarph_cli.commands import monitor as monitor_cmd  # noqa: E402
from swarph_cli.commands.monitor import _build_parser  # noqa: E402
from swarph_cli.scripts import wake_watchdog  # noqa: E402
from swarph_cli.scripts.wake_watchdog import (  # noqa: E402
    _FlattenedCmdline,
    _is_push_sink,
    _monitor_sink_pushes,
    _process_cmdlines,
    _read_proc_argv,
    _swarph_subcommand,
    _watching,
)


def _two_cell_inboxes(tmp_path, first: str, second: str) -> dict[str, str]:
    return {
        first: str(tmp_path / first / "mesh-sidecar" / "inbox.log"),
        second: str(tmp_path / second / "mesh-sidecar" / "inbox.log"),
    }


def _write_proc_cmdline(proc_root, pid: int, argv: list[str] | bytes) -> None:
    proc_dir = proc_root / str(pid)
    proc_dir.mkdir(parents=True, exist_ok=True)
    raw = argv if isinstance(argv, bytes) else ("\0".join(argv) + "\0").encode("utf-8")
    (proc_dir / "cmdline").write_bytes(raw)


def _setup_state_inboxes(tmp_path, *cells: str):
    root = tmp_path / "state_root"
    for cell in cells:
        inbox = root / cell / "mesh-sidecar" / "inbox.log"
        inbox.parent.mkdir(parents=True, exist_ok=True)
        inbox.write_text("", encoding="utf-8")
    return root


@pytest.mark.parametrize(
    ("sink_kind", "sink"),
    [
        ("tmux", TMUX_SINK),
        ("muse", MUSE_SINK),
        ("codex", CODEX_SINK),
    ],
)
@pytest.mark.parametrize("deliver_style", ["space", "equals"])
@pytest.mark.parametrize(
    ("as_args", "winner", "loser"),
    [
        (["--as", "alpha", "--as=beta"], "beta", "alpha"),
        (["--as", "beta", "--as=alpha"], "alpha", "beta"),
        (["--as=alpha", "--as", "beta"], "beta", "alpha"),
        (["--as=beta", "--as", "alpha"], "alpha", "beta"),
    ],
    ids=["space-then-eq-beta", "space-then-eq-alpha", "eq-then-space-beta", "eq-then-space-alpha"],
)
def test_duplicate_as_last_wins_across_sinks_and_spellings(
    tmp_path, sink_kind, sink, deliver_style, as_args, winner, loser,
):
    deliver_args = ["--deliver", sink] if deliver_style == "space" else [f"--deliver={sink}"]
    argv = [*SWARPH_BIN, "monitor", "start", *as_args, *deliver_args]

    assert _monitor_sink_pushes(argv, winner) is True, sink_kind
    assert _monitor_sink_pushes(argv, loser) is False, sink_kind

    parsed = _build_parser().parse_args(["start", *as_args, *deliver_args])
    assert parsed.self_name == winner
    assert parsed.self_name != loser

    cells = _two_cell_inboxes(tmp_path, loser, winner)
    state = {}
    assert scan(cells, [argv], state, now=0) == []
    assert scan(cells, [argv], state, now=120) == [loser]
    assert state[winner]["missing_since"] is None
    assert state[winner].get("outage") is not True

    quoted_state = {}
    quoted_listing = [shlex.join(argv)]
    assert scan(cells, quoted_listing, quoted_state, now=0) == []
    assert scan(cells, quoted_listing, quoted_state, now=120) == [loser]

    flat_state = {}
    flat_listing = [_FlattenedCmdline(" ".join(argv))]
    assert scan(cells, flat_listing, flat_state, now=0) == []
    assert set(scan(cells, flat_listing, flat_state, now=120)) == {loser, winner}


@pytest.mark.parametrize("sink", [TMUX_SINK, MUSE_SINK, CODEX_SINK], ids=["tmux", "muse", "codex"])
@pytest.mark.parametrize(
    ("build_tail", "winner", "loser"),
    [
        (lambda s: ["--deliver", s, "--as", "alpha", "--as", "beta"], "beta", "alpha"),
        (lambda s: ["--as", "alpha", "--deliver", s, "--as", "beta"], "beta", "alpha"),
        (lambda s: ["--deliver", s, "--as", "alpha", "--as=beta"], "beta", "alpha"),
        (lambda s: ["--as", "alpha", "--as", "beta", "--as", "alpha", "--deliver", s], "alpha", "beta"),
    ],
    ids=["after-deliver", "straddle-deliver", "deliver-then-dup", "three-as-flags"],
)
def test_duplicate_as_position_variations(tmp_path, sink, build_tail, winner, loser):
    tail = build_tail(sink)
    argv = [*PYTHON_MODULE, "monitor", "start", *tail]

    assert _monitor_sink_pushes(argv, winner) is True
    assert _monitor_sink_pushes(argv, loser) is False

    parsed = _build_parser().parse_args(["start", *tail])
    assert parsed.self_name == winner
    assert parsed.self_name != loser

    cells = _two_cell_inboxes(tmp_path, loser, winner)
    state = {}
    assert scan(cells, [argv], state, now=0) == []
    assert scan(cells, [argv], state, now=120) == [loser]
    assert state[winner]["missing_since"] is None
    assert state[winner].get("outage") is not True

    quoted_state = {}
    quoted_listing = [shlex.join(argv)]
    assert scan(cells, quoted_listing, quoted_state, now=0) == []
    assert scan(cells, quoted_listing, quoted_state, now=120) == [loser]

    flat_state = {}
    flat_listing = [_FlattenedCmdline(" ".join(argv))]
    assert scan(cells, flat_listing, flat_state, now=0) == []
    assert set(scan(cells, flat_listing, flat_state, now=120)) == {loser, winner}


@pytest.mark.parametrize(
    ("tail", "expected_true", "expected_false"),
    [
        pytest.param(
            ["--as", "alpha", "--as=", "--deliver=muse:x"],
            (),
            ("alpha", ""),
            id="empty-as-equals-overrides",
        ),
        pytest.param(
            ["--as", "alpha", "--as", "--deliver=muse:x"],
            (),
            ("alpha",),
            id="malformed-bare-as-before-deliver",
        ),
        pytest.param(
            ["--as", "alpha", "--deliver=muse:x", "--as"],
            (),
            ("alpha",),
            id="trailing-bare-as",
        ),
        pytest.param(
            ["--", "--as", "alpha", "--deliver=muse:x"],
            (),
            ("alpha",),
            id="after-double-dash-terminator",
        ),
        pytest.param(
            ["--as", "alpha", "--deliver=muse:x", "--", "--as", "beta"],
            (),
            ("alpha", "beta"),
            id="trailing-as-after-double-dash",
        ),
        pytest.param(
            ["--as", "alpha", "--deliver=muse:x", "--"],
            (),
            ("alpha",),
            id="bare-double-dash-terminator",
        ),
        pytest.param(
            ["--deliver", "--as", "alpha"],
            (),
            ("alpha",),
            id="malformed-deliver-before-as",
        ),
        pytest.param(
            ["--as", "alpha", "--deliver=muse:x", "--deliver"],
            (),
            ("alpha",),
            id="trailing-bare-deliver",
        ),
    ],
)
def test_option_parsing_edge_cases(tail, expected_true, expected_false):
    argv = [*SWARPH_BIN, "monitor", "start", *tail]
    for cell in expected_true:
        assert _monitor_sink_pushes(argv, cell) is True
    for cell in expected_false:
        assert _monitor_sink_pushes(argv, cell) is False


def test_empty_as_equals_matches_argparse_self_name():
    parsed = _build_parser().parse_args(["start", "--as", "alpha", "--as=", "--deliver=muse:x"])
    assert parsed.self_name == ""


@pytest.mark.parametrize(
    ("cell", "argv"),
    [
        pytest.param(
            MUSE_CELL,
            ["vim", shlex.join([*SWARPH_BIN, "monitor", "start", "--as", MUSE_CELL, "--deliver", MUSE_SINK])],
            id="editor-vim-cmdline",
        ),
        pytest.param(
            MUSE_CELL,
            ["bash", "-c", shlex.join([*SWARPH_BIN, "monitor", "start", "--as", MUSE_CELL, "--deliver", MUSE_SINK])],
            id="bash-c-cmdline",
        ),
        pytest.param(
            "alpha",
            ["/usr/local/bin/other", "monitor", "start", "--as", "alpha", "--deliver", "muse:x"],
            id="non-swarph-binary",
        ),
        pytest.param(
            "alpha",
            [*SWARPH_BIN, "monitor", "start", "--as", "alpha", "--deliver", "tmux-notify:alpha:0"],
            id="tmux-notify-non-push",
        ),
        pytest.param(
            "alpha",
            [*SWARPH_BIN, "monitor", "start", "--as", "alpha", "--deliver", "pull", "--deliver", "stdout"],
            id="pull-and-stdout-combined",
        ),
    ],
)
def test_additional_7196_attack_vectors_allow_outage(tmp_path, cell, argv):
    assert _monitor_sink_pushes(argv, cell) is False
    cells = _inbox(tmp_path, cell)
    listing = [shlex.join(argv)]
    state = {}
    assert scan(cells, listing, state, now=0) == []
    assert scan(cells, listing, state, now=120) == [cell]


def test_as_after_deliver_positive_control_and_meta_muse_live_argv():
    pos_argv = [*SWARPH_BIN, "monitor", "start", "--deliver", MUSE_SINK, "--as", "alpha"]
    assert _monitor_sink_pushes(pos_argv, "alpha") is True
    assert _monitor_sink_pushes(pos_argv, "beta") is False

    live_argv = [
        "/usr/bin/python3",
        "-m",
        "swarph_cli",
        "monitor",
        "start",
        "--as",
        "meta-muse",
        "--deliver",
        "muse:01a1f43f-b017-7152-b595-349c8ad82471",
        "--deliver",
        "pull",
    ]
    assert _monitor_sink_pushes(live_argv, MUSE_CELL) is True
    assert _monitor_sink_pushes(live_argv, "other-cell") is False


@pytest.mark.parametrize(
    ("sink_kind", "sink"),
    [
        ("tmux", TMUX_SINK),
        ("muse", MUSE_SINK),
        ("codex", CODEX_SINK),
    ],
)
@pytest.mark.parametrize(
    ("deliver_args_fn", "abbr_args"),
    [
        (lambda s: [f"--deliver={s}"], ["--a=beta"]),
        (lambda s: ["--deliver", s], ["--a=beta"]),
        (lambda s: [f"--deliver={s}"], ["--a", "beta"]),
        (lambda s: ["--deliver", s], ["--a", "beta"]),
    ],
    ids=["eq-deliver-eq-a", "space-deliver-eq-a", "eq-deliver-space-a", "space-deliver-space-a"],
)
def test_7211_abbreviated_as_matches_real_parser_and_proc_scan(
    tmp_path, sink_kind, sink, deliver_args_fn, abbr_args,
):
    tail = ["--as", "alpha", *deliver_args_fn(sink), *abbr_args]
    argv = [*PYTHON_MODULE, "monitor", "start", *tail]

    parsed = _build_parser().parse_args(["start", *tail])
    assert parsed.self_name == "beta"
    assert _monitor_sink_pushes(argv, "beta") is True, sink_kind
    assert _monitor_sink_pushes(argv, "alpha") is False, sink_kind

    proc_root = tmp_path / "proc"
    _write_proc_cmdline(proc_root, 1001, argv)
    cmdlines = _process_cmdlines(proc_root)
    assert cmdlines == [argv]

    cells = _two_cell_inboxes(tmp_path, "alpha", "beta")
    state = {}
    assert scan(cells, cmdlines, state, now=0, proc_root=proc_root) == []
    assert scan(cells, cmdlines, state, now=120, proc_root=proc_root) == ["alpha"]
    assert state["beta"]["missing_since"] is None
    assert state["beta"].get("outage") is not True


@pytest.mark.parametrize(
    ("sink_kind", "sink"),
    [
        ("tmux", TMUX_SINK),
        ("muse", MUSE_SINK),
        ("codex", CODEX_SINK),
    ],
)
def test_proc_nul_argv_state_dir_with_fake_as_preserves_identity(
    tmp_path, monkeypatch, capsys, sink_kind, sink,
):
    argv = [
        "/usr/bin/python3",
        "-m",
        "swarph_cli",
        "monitor",
        "start",
        "--as",
        "alpha",
        "--state-dir",
        "/scratch/path --as beta",
        "--deliver",
        sink,
    ]
    parsed = _build_parser().parse_args(["start", *argv[5:]])
    assert parsed.self_name == "alpha"
    assert parsed.state_dir == "/scratch/path --as beta"

    proc_root = tmp_path / "proc"
    _write_proc_cmdline(proc_root, 2001, argv)
    cmdlines = _process_cmdlines(proc_root)
    assert cmdlines == [argv], sink_kind

    cells = _two_cell_inboxes(tmp_path, "alpha", "beta")
    state = {}
    assert scan(cells, cmdlines, state, now=0, proc_root=proc_root) == []
    assert scan(cells, cmdlines, state, now=120, proc_root=proc_root) == ["beta"]
    assert state["alpha"]["missing_since"] is None
    assert state["alpha"].get("outage") is not True

    state_root = _setup_state_inboxes(tmp_path, "alpha", "beta")
    monkeypatch.setenv("WAKE_WATCHDOG_PROC", str(proc_root))
    monkeypatch.setenv("SWARPH_STATE_ROOT", str(state_root))
    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(tmp_path / "watchdog.json"))
    monkeypatch.setenv("MESH_GATEWAY_URL", "")
    monkeypatch.setenv("WAKE_WATCHDOG_ESCALATE", "other-peer")
    monkeypatch.setattr(wake_watchdog, "_timer_lines", lambda: [])
    monkeypatch.setattr(wake_watchdog, "_crontab", lambda: "")

    rc = wake_watchdog.main(["--dry-run"])
    assert rc == 0
    out = capsys.readouterr().out.splitlines()
    assert out == ["beta"]


def test_non_linux_flattened_ps_fallback_credits_no_monitor_silently(tmp_path, monkeypatch, capsys):
    missing_proc = tmp_path / "no-such-proc"
    flat_line = "swarph monitor start --as alpha --state-dir /scratch/path --as beta --deliver muse:x"
    monkeypatch.setattr(wake_watchdog, "_listing", lambda _argv: flat_line + "\n")

    build_calls = 0
    parse_calls = 0
    real_build = monitor_cmd._build_parser
    real_parse = wake_watchdog._parse_monitor_start

    def spy_build():
        nonlocal build_calls
        build_calls += 1
        return real_build()

    def spy_parse(rest, *, parser=None):
        nonlocal parse_calls
        parse_calls += 1
        return real_parse(rest, parser=parser)

    monkeypatch.setattr(monitor_cmd, "_build_parser", spy_build)
    monkeypatch.setattr(wake_watchdog, "_parse_monitor_start", spy_parse)

    cmdlines = _process_cmdlines(missing_proc)
    assert cmdlines == [_FlattenedCmdline(flat_line)]

    cells = _two_cell_inboxes(tmp_path, "alpha", "beta")
    assert _watching(cells["alpha"], cmdlines, cell="alpha", proc_root=missing_proc) is False
    assert _watching(cells["beta"], cmdlines, cell="beta", proc_root=missing_proc) is False

    state = {}
    assert scan(cells, cmdlines, state, now=0, proc_root=missing_proc) == []
    assert scan(cells, cmdlines, state, now=120, proc_root=missing_proc) == ["alpha", "beta"]
    assert build_calls == 0
    assert parse_calls == 0

    state_root = _setup_state_inboxes(tmp_path, "alpha", "beta")
    monkeypatch.setenv("WAKE_WATCHDOG_PROC", str(missing_proc))
    monkeypatch.setenv("SWARPH_STATE_ROOT", str(state_root))
    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(tmp_path / "watchdog.json"))
    monkeypatch.setenv("MESH_GATEWAY_URL", "")
    monkeypatch.setenv("WAKE_WATCHDOG_ESCALATE", "other-peer")
    monkeypatch.setattr(wake_watchdog, "_timer_lines", lambda: [])
    monkeypatch.setattr(wake_watchdog, "_crontab", lambda: "")

    assert wake_watchdog.main(["--dry-run"]) == 0
    captured = capsys.readouterr()
    assert captured.out.splitlines() == ["alpha", "beta"]
    assert captured.err == ""
    assert build_calls == 0
    assert parse_calls == 0


@pytest.mark.parametrize(
    ("sink_kind", "sink"),
    [
        ("tmux", TMUX_SINK),
        ("muse", MUSE_SINK),
        ("codex", CODEX_SINK),
    ],
)
@pytest.mark.parametrize("explicit_as", [False, True], ids=["no-explicit-as", "explicit-as-alpha"])
def test_7215_single_flag_counterexample_no_proc_vs_genuine_proc(
    tmp_path, monkeypatch, capsys, sink_kind, sink, explicit_as,
):
    as_prefix = ["--as", "alpha"] if explicit_as else []
    argv = [
        "/usr/bin/python3",
        "-m",
        "swarph_cli",
        "monitor",
        "start",
        *as_prefix,
        "--state-dir",
        "/scratch/path --as beta",
        f"--deliver={sink}",
    ]
    missing_proc = tmp_path / "no-such-proc"
    flat_line = " ".join(argv)
    monkeypatch.setattr(wake_watchdog, "_listing", lambda _argv: flat_line + "\n")

    flat_cmdlines = _process_cmdlines(missing_proc)
    assert flat_cmdlines == [_FlattenedCmdline(flat_line)], sink_kind
    cells = _two_cell_inboxes(tmp_path, "alpha", "beta")
    assert _watching(cells["alpha"], flat_cmdlines, cell="alpha", proc_root=missing_proc) is False
    assert _watching(cells["beta"], flat_cmdlines, cell="beta", proc_root=missing_proc) is False

    flat_state = {}
    assert scan(cells, flat_cmdlines, flat_state, now=0, proc_root=missing_proc) == []
    assert scan(cells, flat_cmdlines, flat_state, now=120, proc_root=missing_proc) == ["alpha", "beta"]

    state_root = _setup_state_inboxes(tmp_path, "alpha", "beta")
    monkeypatch.setenv("WAKE_WATCHDOG_PROC", str(missing_proc))
    monkeypatch.setenv("SWARPH_STATE_ROOT", str(state_root))
    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(tmp_path / "watchdog-flat.json"))
    monkeypatch.setenv("MESH_GATEWAY_URL", "")
    monkeypatch.setenv("WAKE_WATCHDOG_ESCALATE", "other-peer")
    monkeypatch.setattr(wake_watchdog, "_timer_lines", lambda: [])
    monkeypatch.setattr(wake_watchdog, "_crontab", lambda: "")

    assert wake_watchdog.main(["--dry-run"]) == 0
    captured = capsys.readouterr()
    assert captured.out.splitlines() == ["alpha", "beta"]
    assert captured.err == ""

    proc_root = tmp_path / "proc"
    _write_proc_cmdline(proc_root, 5001, argv)
    proc_cmdlines = _process_cmdlines(proc_root)
    assert proc_cmdlines == [argv]
    proc_state = {}
    expected_outage = ["beta"] if explicit_as else ["alpha", "beta"]
    assert scan(cells, proc_cmdlines, proc_state, now=0, proc_root=proc_root) == []
    assert scan(cells, proc_cmdlines, proc_state, now=120, proc_root=proc_root) == expected_outage


def test_no_proc_flattened_waiter_still_counts_and_bad_shlex_fails_closed(tmp_path, monkeypatch):
    missing_proc = tmp_path / "no-such-proc"
    waiter_line = "swarph mesh wait --once --as alpha"
    monitor_line = "swarph monitor start --as beta --deliver=muse:x"
    monkeypatch.setattr(wake_watchdog, "_listing", lambda _argv: f"{waiter_line}\n{monitor_line}\n")

    cmdlines = _process_cmdlines(missing_proc)
    assert cmdlines == [_FlattenedCmdline(waiter_line), _FlattenedCmdline(monitor_line)]

    cells = _two_cell_inboxes(tmp_path, "alpha", "beta")
    state = {}
    assert scan(cells, cmdlines, state, now=0, proc_root=missing_proc) == []
    assert scan(cells, cmdlines, state, now=120, proc_root=missing_proc) == ["beta"]
    assert state["alpha"]["missing_since"] is None

    malformed_quoted = 'swarph monitor start --as alpha --deliver="muse:unclosed'
    malformed_state = {}
    assert scan(cells, [malformed_quoted], malformed_state, now=0) == []
    assert scan(cells, [malformed_quoted], malformed_state, now=120) == ["alpha", "beta"]


def _build_parse_count_workload(tmp_path):
    cells = {
        f"cell-{i:02d}": str(tmp_path / "state" / f"cell-{i:02d}" / "mesh-sidecar" / "inbox.log")
        for i in range(16)
    }
    non_monitors = [
        ["/usr/bin/python3", "-m", "http.server", str(8000 + i)]
        for i in range(500)
    ]
    monitors = [
        [
            "/usr/bin/python3",
            "-m",
            "swarph_cli",
            "monitor",
            "start",
            "--as",
            f"cell-{i:02d}",
            "--deliver",
            f"muse:session-{i:02d}",
            "--deliver",
            "pull",
        ]
        for i in range(12)
    ]
    return cells, non_monitors, monitors


def test_parse_count_once_per_monitor_candidate_across_scan_and_main(tmp_path, monkeypatch, capsys):
    cells, non_monitors, monitors = _build_parse_count_workload(tmp_path)
    all_argvs = non_monitors + monitors

    build_calls = 0
    parse_calls = 0
    real_build = monitor_cmd._build_parser
    real_parse = wake_watchdog._parse_monitor_start

    def spy_build():
        nonlocal build_calls
        build_calls += 1
        return real_build()

    def spy_parse(rest, *, parser=None):
        nonlocal parse_calls
        parse_calls += 1
        return real_parse(rest, parser=parser)

    monkeypatch.setattr(monitor_cmd, "_build_parser", spy_build)
    monkeypatch.setattr(wake_watchdog, "_parse_monitor_start", spy_parse)

    # 1. Direct scan() over single-pass generator of 500 non-monitors + 12 monitors x 16 cells.
    state = {}
    gen = (argv for argv in all_argvs)
    assert scan(cells, gen, state, now=0) == []
    assert scan(cells, all_argvs, state, now=120) == [f"cell-{i:02d}" for i in range(12, 16)]
    assert build_calls == 2
    assert parse_calls == 24

    # Single scan() call: exactly 1 parser build and 12 monitor parses (not 16 * 12 = 192).
    build_calls = 0
    parse_calls = 0
    assert scan(cells, (argv for argv in all_argvs), {}, now=0) == []
    assert build_calls == 1
    assert parse_calls == 12

    # 2. main(["--dry-run"]) executes BOTH scan() and the dry-run _watching() loop.
    proc_root = tmp_path / "proc"
    for pid, argv in enumerate(all_argvs, start=1000):
        _write_proc_cmdline(proc_root, pid, argv)
    state_root = _setup_state_inboxes(tmp_path, *cells.keys())
    monkeypatch.setenv("WAKE_WATCHDOG_PROC", str(proc_root))
    monkeypatch.setenv("SWARPH_STATE_ROOT", str(state_root))
    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(tmp_path / "watchdog-dry.json"))
    monkeypatch.setenv("MESH_GATEWAY_URL", "")
    monkeypatch.setenv("WAKE_WATCHDOG_ESCALATE", "other-peer")
    monkeypatch.setattr(wake_watchdog, "_timer_lines", lambda: [])
    monkeypatch.setattr(wake_watchdog, "_crontab", lambda: "")

    build_calls = 0
    parse_calls = 0
    assert wake_watchdog.main(["--dry-run"]) == 0
    assert capsys.readouterr().out.splitlines() == [f"cell-{i:02d}" for i in range(12, 16)]
    assert build_calls == 1
    assert parse_calls == 12

    # 3. Live main(["--as", "cell-00", "--escalate", "other-peer"]) executes scan() + self-recovery lookup.
    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(tmp_path / "watchdog-live.json"))
    monkeypatch.setattr(wake_watchdog, "_swarph_bin", lambda: "/bin/true")
    monkeypatch.setattr(wake_watchdog, "enforce_writers", lambda *_a, **_kw: [])
    monkeypatch.setattr(wake_watchdog, "_list_open_dead_wake_rows", lambda *_a, **_kw: [])

    build_calls = 0
    parse_calls = 0
    assert wake_watchdog.main(["--as", "cell-00", "--escalate", "other-peer"]) == 0
    assert build_calls == 1
    assert parse_calls == 12

    # 4. Zero monitor candidates (500 non-monitors only) -> 0 builds, 0 parses.
    proc_no_mon = tmp_path / "proc_no_mon"
    for pid, argv in enumerate(non_monitors, start=3000):
        _write_proc_cmdline(proc_no_mon, pid, argv)
    monkeypatch.setenv("WAKE_WATCHDOG_PROC", str(proc_no_mon))
    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(tmp_path / "watchdog-nomon.json"))
    build_calls = 0
    parse_calls = 0
    assert wake_watchdog.main(["--dry-run"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 16
    assert build_calls == 0
    assert parse_calls == 0

    # 5. No /proc (_FlattenedCmdline with 12 monitor-looking lines) -> 0 builds, 0 parses.
    missing_proc = tmp_path / "no-such-proc"
    monkeypatch.setenv("WAKE_WATCHDOG_PROC", str(missing_proc))
    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(tmp_path / "watchdog-flat.json"))
    monkeypatch.setattr(
        wake_watchdog,
        "_listing",
        lambda _argv: "\n".join(" ".join(argv) for argv in all_argvs) + "\n",
    )
    build_calls = 0
    parse_calls = 0
    assert wake_watchdog.main(["--dry-run"]) == 0
    captured = capsys.readouterr()
    assert len(captured.out.splitlines()) == 16
    assert captured.err == ""
    assert build_calls == 0
    assert parse_calls == 0


def _reference_oracle_pushes(argv: list[str], cell: str) -> bool:
    args = _swarph_subcommand(argv)
    if args[:2] != ["monitor", "start"]:
        return False
    parser = _build_parser()
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            ns = parser.parse_args(["start", *args[2:]])
    except SystemExit:
        return False
    return bool(ns.self_name) and ns.self_name == cell and any(
        _is_push_sink(s) for s in (ns.deliver or ())
    )


def _differential_vectors() -> list[list[str]]:
    vectors: list[list[str]] = []
    # 1. Full duplicate --as matrix across sinks x deliver spellings x prefixes (24 vectors).
    for prefix in (SWARPH_BIN, PYTHON_MODULE):
        for sink in (TMUX_SINK, MUSE_SINK, CODEX_SINK):
            for deliver in (["--deliver", sink], [f"--deliver={sink}"]):
                for as_args in (["--as", "alpha", "--as=beta"], ["--as=beta", "--as", "alpha"]):
                    vectors.append([*prefix, "monitor", "start", *as_args, *deliver])

    # 2. Abbreviations (8 vectors).
    for prefix in (SWARPH_BIN, PYTHON_MODULE):
        vectors.extend([
            [*prefix, "monitor", "start", "--as", "alpha", "--a", "beta", "--deliver", MUSE_SINK],
            [*prefix, "monitor", "start", "--as", "alpha", "--a=beta", f"--deliver={CODEX_SINK}"],
            [*prefix, "monitor", "start", "--a", "alpha", "--del", TMUX_SINK],
            [*prefix, "monitor", "start", "--a=alpha", "--deli", MUSE_SINK],
        ])

    # 3. Triple --as, empty --as, bare/malformed flags, -- terminators (15 vectors).
    vectors.extend([
        [*SWARPH_BIN, "monitor", "start", "--as", "alpha", "--as", "beta", "--as", "alpha", "--deliver", MUSE_SINK],
        [*PYTHON_MODULE, "monitor", "start", "--as=beta", "--as=alpha", "--as=beta", f"--deliver={CODEX_SINK}"],
        [*SWARPH_BIN, "monitor", "start", "--", "--as", "alpha", "--deliver=muse:x"],
        [*SWARPH_BIN, "monitor", "start", "--as", "alpha", "--deliver=muse:x", "--", "--as", "beta"],
        [*SWARPH_BIN, "monitor", "start", "--as", "alpha", "--deliver=muse:x", "--"],
        [*SWARPH_BIN, "monitor", "start", "--as", "alpha", "--as=", "--deliver=muse:x"],
        [*PYTHON_MODULE, "monitor", "start", "--as", "alpha", "--as", "", "--deliver", "muse:x"],
        [*SWARPH_BIN, "monitor", "start", "--as", "alpha", "--deliver=muse:x", "--as"],
        [*SWARPH_BIN, "monitor", "start", "--as", "alpha", "--as", "--deliver=muse:x"],
        [*SWARPH_BIN, "monitor", "start", "--deliver", "--as", "alpha"],
        [*SWARPH_BIN, "monitor", "start", "--as", "alpha", "--deliver=muse:x", "--deliver"],
        [*SWARPH_BIN, "monitor", "start", "--help"],
        [*SWARPH_BIN, "monitor", "start", "-h"],
        [*SWARPH_BIN, "monitor", "start", "--as", "alpha", "--deliver=muse:x", "--poll-s", "notanint"],
        [*SWARPH_BIN, "monitor", "start", "--as", "alpha", "--deliver=muse:x", "--unknown-flag"],
    ])

    # 4. Positionals, state-dir with fake --as, empty/non-push sinks, wrong binaries/commands (18 vectors).
    vectors.extend([
        [*SWARPH_BIN, "monitor", "start", "--as", "alpha", "--deliver=muse:x", "positional"],
        [*PYTHON_MODULE, "monitor", "start", "--as", "alpha", "--state-dir", "/scratch/path --as beta", "--deliver", MUSE_SINK],
        [*PYTHON_MODULE, "monitor", "start", "--state-dir", "/scratch/path --as beta", "--deliver", MUSE_SINK],
        [*PYTHON_MODULE, "monitor", "start", "--as", "alpha", "--state-dir", "", "--deliver", "muse:x"],
        [*SWARPH_BIN, "monitor", "start", "--as", "alpha", "--deliver", "tmux:"],
        [*SWARPH_BIN, "monitor", "start", "--as", "alpha", "--deliver=muse:"],
        [*SWARPH_BIN, "monitor", "start", "--as", "alpha", "--deliver", "codex:"],
        [*SWARPH_BIN, "monitor", "start", "--as", "alpha", "--deliver", "pull"],
        [*SWARPH_BIN, "monitor", "start", "--as", "alpha", "--deliver=stdout"],
        [*SWARPH_BIN, "monitor", "start", "--as", "alpha", "--deliver=none"],
        [*SWARPH_BIN, "monitor", "start", "--as", "alpha", "--deliver", "inbox"],
        [*SWARPH_BIN, "monitor", "start", "--as", "alpha", "--deliver", "tmux-notify:alpha:0"],
        [*SWARPH_BIN, "monitor", "start", "--as", "beta", "--deliver", "pull", "--deliver", TMUX_SINK],
        ["/usr/bin/python3", "-m", "swarph_cli.other", "monitor", "start", "--as", "alpha", "--deliver", MUSE_SINK],
        ["/usr/local/bin/other", "monitor", "start", "--as", "alpha", "--deliver", MUSE_SINK],
        ["logger", shlex.join([*SWARPH_BIN, "monitor", "start", "--as", "alpha", "--deliver", MUSE_SINK])],
        ["bash", "-c", shlex.join([*SWARPH_BIN, "monitor", "start", "--as", "alpha", "--deliver", MUSE_SINK])],
        [*SWARPH_BIN, "monitor", "status", "--as", "alpha"],
    ])
    return vectors


def test_differential_corpus_agrees_with_monitor_parser_oracle(capsys):
    vectors = _differential_vectors()
    assert len(vectors) >= 63
    disagreements = []
    for idx, argv in enumerate(vectors):
        for cell in ("alpha", "beta"):
            got = _monitor_sink_pushes(argv, cell)
            expected = _reference_oracle_pushes(argv, cell)
            if got != expected:
                disagreements.append((idx, cell, argv, got, expected))
    assert disagreements == []
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_parser_system_exit_and_empty_nul_arg_edge_cases(tmp_path, capsys):
    for flag in ("--help", "-h"):
        assert _monitor_sink_pushes([*SWARPH_BIN, "monitor", "start", flag], "alpha") is False
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""

    assert _monitor_sink_pushes(
        [*SWARPH_BIN, "monitor", "start", "--as", "alpha", "--deliver=muse:x", "--poll-s", "notanint"],
        "alpha",
    ) is False

    proc_root = tmp_path / "proc"
    empty_as_raw = b"/usr/bin/python3\0-m\0swarph_cli\0monitor\0start\0--as\0alpha\0--as\0\0--deliver\0muse:x\0"
    _write_proc_cmdline(proc_root, 3001, empty_as_raw)
    empty_as_argv = _read_proc_argv(proc_root / "3001" / "cmdline")
    assert empty_as_argv == [
        "/usr/bin/python3", "-m", "swarph_cli", "monitor", "start",
        "--as", "alpha", "--as", "", "--deliver", "muse:x",
    ]
    assert _monitor_sink_pushes(empty_as_argv, "alpha") is False
    assert _monitor_sink_pushes(empty_as_argv, "") is False

    empty_state_dir_raw = (
        b"/usr/bin/python3\0-m\0swarph_cli\0monitor\0start\0--as\0alpha\0--state-dir\0\0--deliver\0muse:x\0"
    )
    _write_proc_cmdline(proc_root, 3002, empty_state_dir_raw)
    empty_state_dir_argv = _read_proc_argv(proc_root / "3002" / "cmdline")
    assert empty_state_dir_argv == [
        "/usr/bin/python3", "-m", "swarph_cli", "monitor", "start",
        "--as", "alpha", "--state-dir", "", "--deliver", "muse:x",
    ]
    assert _monitor_sink_pushes(empty_state_dir_argv, "alpha") is True


def test_meta_muse_live_proc_cmdline_scan_and_dry_run_main(tmp_path, monkeypatch, capsys):
    live_argv = [
        "/usr/bin/python3",
        "-m",
        "swarph_cli",
        "monitor",
        "start",
        "--as",
        MUSE_CELL,
        "--deliver",
        MUSE_SINK,
        "--deliver",
        "pull",
    ]
    proc_root = tmp_path / "proc"
    _write_proc_cmdline(proc_root, 4093063, live_argv)

    cmdlines = _process_cmdlines(proc_root)
    assert cmdlines == [live_argv]

    cells = _two_cell_inboxes(tmp_path, MUSE_CELL, "other-cell")
    state = {}
    assert scan(cells, cmdlines, state, now=0, proc_root=proc_root) == []
    assert scan(cells, cmdlines, state, now=120, proc_root=proc_root) == ["other-cell"]
    assert state[MUSE_CELL]["missing_since"] is None
    assert state[MUSE_CELL].get("outage") is not True

    state_root = _setup_state_inboxes(tmp_path, MUSE_CELL, "other-cell")
    monkeypatch.setenv("WAKE_WATCHDOG_PROC", str(proc_root))
    monkeypatch.setenv("SWARPH_STATE_ROOT", str(state_root))
    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(tmp_path / "watchdog.json"))
    monkeypatch.setenv("MESH_GATEWAY_URL", "")
    monkeypatch.setenv("WAKE_WATCHDOG_ESCALATE", "other-peer")
    monkeypatch.setattr(wake_watchdog, "_timer_lines", lambda: [])
    monkeypatch.setattr(wake_watchdog, "_crontab", lambda: "")

    assert wake_watchdog.main(["--dry-run"]) == 0
    assert capsys.readouterr().out.splitlines() == ["other-cell"]


def _spy_monitor_parser(monkeypatch):
    counts = {"builds": 0, "parses": 0}
    real_build = monitor_cmd._build_parser
    real_parse = wake_watchdog._parse_monitor_start

    def spy_build():
        counts["builds"] += 1
        return real_build()

    def spy_parse(rest, *, parser=None):
        counts["parses"] += 1
        return real_parse(rest, parser=parser)

    monkeypatch.setattr(monitor_cmd, "_build_parser", spy_build)
    monkeypatch.setattr(wake_watchdog, "_parse_monitor_start", spy_parse)
    return counts


def _configure_no_proc_main_env(tmp_path, monkeypatch, state_root, *, state_name="watchdog.json"):
    missing_proc = tmp_path / "no-such-proc"
    monkeypatch.setenv("WAKE_WATCHDOG_PROC", str(missing_proc))
    monkeypatch.setenv("SWARPH_STATE_ROOT", str(state_root))
    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(tmp_path / state_name))
    monkeypatch.setenv("MESH_GATEWAY_URL", "")
    monkeypatch.setattr(wake_watchdog, "_timer_lines", lambda: [])
    monkeypatch.setattr(wake_watchdog, "_crontab", lambda: "")
    monkeypatch.setattr(wake_watchdog, "_swarph_bin", lambda: "/bin/true")
    monkeypatch.setattr(wake_watchdog, "enforce_writers", lambda *_a, **_kw: [])
    monkeypatch.setattr(wake_watchdog, "_list_open_dead_wake_rows", lambda *_a, **_kw: [])
    return missing_proc


def test_no_proc_silent_with_zero_monitor_processes(
    tmp_path, monkeypatch, capsys,
):
    counts = _spy_monitor_parser(monkeypatch)
    state_root = _setup_state_inboxes(tmp_path, "alpha", "beta")
    _configure_no_proc_main_env(tmp_path, monkeypatch, state_root, state_name="watchdog-empty.json")
    monkeypatch.setenv("WAKE_WATCHDOG_ESCALATE", "other-peer")
    monkeypatch.setattr(wake_watchdog, "_listing", lambda _argv: "")

    assert wake_watchdog.main(["--dry-run"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.splitlines() == ["alpha", "beta"]
    assert counts == {"builds": 0, "parses": 0}

    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(tmp_path / "watchdog-empty-live.json"))
    assert wake_watchdog.main(["--as", "watcher", "--escalate", "other-peer"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert counts == {"builds": 0, "parses": 0}

    ps_lines = [
        "COMMAND",
        "/usr/bin/python3 -m http.server 8000",
        "sleep 60",
        "swarph mesh wait --once --as alpha",
        "swarph monitor status --as alpha",
        "swarph monitor start --as alpha --deliver pull",
        "swarph monitor start --as beta --deliver=stdout",
        "bash -c swarph monitor start --as beta --deliver muse:x",
        "logger swarph monitor start --as beta --deliver tmux:a:0",
    ]
    monkeypatch.setattr(wake_watchdog, "_listing", lambda _argv: "\n".join(ps_lines) + "\n")
    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(tmp_path / "watchdog-dry.json"))

    assert wake_watchdog.main(["--dry-run"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.splitlines() == ["beta"]
    assert counts == {"builds": 0, "parses": 0}

    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(tmp_path / "watchdog-live-esc.json"))
    assert wake_watchdog.main(["--as", "watcher", "--escalate", "other-peer"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert counts == {"builds": 0, "parses": 0}

    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    monkeypatch.delenv("WAKE_WATCHDOG_ESCALATE", raising=False)
    monkeypatch.delenv("SWARPH_ESCALATION_ALTERNATE", raising=False)
    monkeypatch.setattr(escalation, "_SAID", set())
    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(tmp_path / "watchdog-live-noesc.json"))
    assert wake_watchdog.main(["--as", "watcher"]) == 0
    err_lines = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert len(err_lines) == 1
    assert "no escalation peer configured" in err_lines[0]
    assert counts == {"builds": 0, "parses": 0}


def test_no_proc_silent_with_one_monitor_process(
    tmp_path, monkeypatch, capsys,
):
    counts = _spy_monitor_parser(monkeypatch)
    state_root = _setup_state_inboxes(tmp_path, "alpha", "beta", "waiter-cell")
    _configure_no_proc_main_env(tmp_path, monkeypatch, state_root)
    monkeypatch.setenv("WAKE_WATCHDOG_ESCALATE", "other-peer")

    one_monitor_lines = [
        f"swarph monitor start --as alpha --deliver {TMUX_SINK}",
        f"swarph monitor start --as alpha --deliver={MUSE_SINK}",
        f"/usr/bin/python3 -m swarph_cli monitor start --as alpha --del {CODEX_SINK}",
        "swarph monitor start --as alpha --deliver tmux:a:0 --deliver muse:s1",
        "swarph monitor start --as alpha --deliver -- --deliver=muse:fixture",
    ]
    for idx, monitor_line in enumerate(one_monitor_lines):
        monkeypatch.setattr(wake_watchdog, "_listing", lambda _argv, line=monitor_line: line + "\n")

        monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(tmp_path / f"watchdog-one-dry-{idx}.json"))
        assert wake_watchdog.main(["--dry-run"]) == 0
        captured = capsys.readouterr()
        assert captured.err == ""
        assert set(captured.out.splitlines()) == {"alpha", "beta", "waiter-cell"}
        assert counts == {"builds": 0, "parses": 0}

        monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(tmp_path / f"watchdog-one-live-{idx}.json"))
        assert wake_watchdog.main(["--as", "watcher", "--escalate", "other-peer"]) == 0
        captured = capsys.readouterr()
        assert captured.err == ""
        assert counts == {"builds": 0, "parses": 0}


def test_no_proc_silent_with_two_monitor_processes(
    tmp_path, monkeypatch, capsys,
):
    counts = _spy_monitor_parser(monkeypatch)
    state_root = _setup_state_inboxes(tmp_path, "alpha", "beta", "waiter-cell")
    _configure_no_proc_main_env(tmp_path, monkeypatch, state_root)
    monkeypatch.setenv("WAKE_WATCHDOG_ESCALATE", "other-peer")

    ps_lines = [
        "COMMAND",
        "/usr/bin/python3 -m http.server 8000",
        f"swarph monitor start --as alpha --deliver {TMUX_SINK}",
        f"/usr/bin/python3 -m swarph_cli monitor start --as beta --deliver={CODEX_SINK}",
        "swarph monitor start --as waiter-cell --deliver pull",
        "swarph mesh wait --once --as waiter-cell",
        f"bash -c swarph monitor start --as other --deliver {MUSE_SINK}",
    ]
    monkeypatch.setattr(wake_watchdog, "_listing", lambda _argv: "\n".join(ps_lines) + "\n")

    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(tmp_path / "watchdog-two-dry.json"))
    assert wake_watchdog.main(["--dry-run"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.splitlines() == ["alpha", "beta"]
    assert counts == {"builds": 0, "parses": 0}

    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(tmp_path / "watchdog-two-live-esc.json"))
    assert wake_watchdog.main(["--as", "watcher", "--escalate", "other-peer"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert counts == {"builds": 0, "parses": 0}

    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    monkeypatch.delenv("WAKE_WATCHDOG_ESCALATE", raising=False)
    monkeypatch.delenv("SWARPH_ESCALATION_ALTERNATE", raising=False)
    monkeypatch.setattr(escalation, "_SAID", set())
    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(tmp_path / "watchdog-two-live-noesc.json"))
    assert wake_watchdog.main(["--as", "watcher"]) == 0
    err_lines = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert len(err_lines) == 1
    assert "no escalation peer configured" in err_lines[0]
    assert counts == {"builds": 0, "parses": 0}
