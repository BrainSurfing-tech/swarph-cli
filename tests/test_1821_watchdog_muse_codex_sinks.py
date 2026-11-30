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
