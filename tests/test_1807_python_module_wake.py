"""Only live Python module invocations count as a cell wake."""
from __future__ import annotations

import shlex

import pytest

from swarph_cli.scripts.wake_watchdog import scan

CELL = "meta-muse"
PYTHON_MODULE = ["/usr/bin/python3", "-m", "swarph_cli"]
MONITOR = ["monitor", "start", "--as", CELL, "--deliver", "tmux:meta-muse:0"]
WAITER = ["mesh", "wait", "--once", "--as", CELL]


@pytest.mark.parametrize("argv", [
    pytest.param([*PYTHON_MODULE, *MONITOR], id="live-meta-muse-argv"),
    pytest.param(["/usr/bin/python3.14", "-m", "swarph_cli", "monitor", "start",
                  f"--as={CELL}", "--deliver=tmux:meta-muse:0"], id="equals-form"),
    pytest.param([*PYTHON_MODULE, *WAITER], id="module-one-shot-waiter"),
])
def test_module_wake_prevents_false_outage(tmp_path, argv):
    cells = {CELL: str(tmp_path / CELL / "mesh-sidecar" / "inbox.log")}
    listing = [shlex.join(argv)]
    state = {}
    assert scan(cells, listing, state, now=0) == []
    assert scan(cells, listing, state, now=120) == []
    assert state[CELL]["missing_since"] is None


@pytest.mark.parametrize("argv", [
    pytest.param(["/usr/bin/python3", "-c", repr(shlex.join([*PYTHON_MODULE, *MONITOR]))],
                 id="quoted-monitor"),
    pytest.param(["/usr/bin/python3", "-c", repr(shlex.join([*PYTHON_MODULE, *WAITER]))],
                 id="quoted-waiter"),
    pytest.param(["logger", shlex.join([*PYTHON_MODULE, *MONITOR])], id="log-line"),
    pytest.param([*PYTHON_MODULE, "monitor", "start", "--as", "another",
                  "--deliver", "tmux:meta-muse:0"], id="other-cell"),
    pytest.param([*PYTHON_MODULE, "monitor", "start", "--as", CELL, "--deliver", "inbox"],
                 id="non-tmux-monitor"),
    pytest.param([*PYTHON_MODULE, "mesh", "wait", "--as", CELL], id="not-a-one-shot-waiter"),
    pytest.param(["python3", "-m", "swarph_cli.other", *MONITOR], id="not-swarph-module"),
])
def test_non_wake_process_still_allows_outage(tmp_path, argv):
    cells = {CELL: str(tmp_path / CELL / "mesh-sidecar" / "inbox.log")}
    listing = [shlex.join(argv)]
    state = {}
    assert scan(cells, listing, state, now=0) == []
    assert scan(cells, listing, state, now=120) == [CELL]
