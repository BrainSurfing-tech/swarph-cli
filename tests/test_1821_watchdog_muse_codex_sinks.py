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


from swarph_cli.commands.monitor import _build_parser  # noqa: E402
from swarph_cli.scripts.wake_watchdog import _monitor_sink_pushes  # noqa: E402


def _two_cell_inboxes(tmp_path, first: str, second: str) -> dict[str, str]:
    return {
        first: str(tmp_path / first / "mesh-sidecar" / "inbox.log"),
        second: str(tmp_path / second / "mesh-sidecar" / "inbox.log"),
    }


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
    listing = [shlex.join(argv)]
    state = {}
    assert scan(cells, listing, state, now=0) == []
    assert scan(cells, listing, state, now=120) == [loser]
    assert state[winner]["missing_since"] is None
    assert state[winner].get("outage") is not True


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
    listing = [shlex.join(argv)]
    state = {}
    assert scan(cells, listing, state, now=0) == []
    assert scan(cells, listing, state, now=120) == [loser]
    assert state[winner]["missing_since"] is None
    assert state[winner].get("outage") is not True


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
            ("alpha",),
            ("beta",),
            id="trailing-as-after-double-dash",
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
