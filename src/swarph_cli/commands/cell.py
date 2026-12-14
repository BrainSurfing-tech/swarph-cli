# src/swarph_cli/commands/cell.py
"""`swarph cell <subcommand>` — capture-at-birth operator surface.

Subcommands:
  harden <cell>   Emit the durable revival kit (launch wrapper + manifest +
                  genesis lineage). Never installs systemd units.
  verify <cell>   Fail-loud pre-spawn gate (cwd-drift + per-UUID liveness PROBE).
                  Exit 0 = safe to spawn; non-zero = refuse. Run from
                  claude-tmux@.service ExecStart before `swarph spawn`.
"""
from __future__ import annotations

import sys
from typing import List, Optional

from swarph_shared.cell import CellError

from swarph_cli.capture import harden as _harden
from swarph_cli.capture import verify as _verify
from swarph_cli.capture.paths import CaptureRoleError, validate_role

_USAGE = """\
Usage:
  swarph cell harden <cell>    Emit the durable revival kit (no install)
  swarph cell verify <cell>    Pre-spawn gate (exit 0 = ok, non-zero = refuse)
  swarph cell selfcheck        Does this cell agree with itself about its state paths? (#133)
  swarph cell probe            Do this cell's TOOLS actually answer? (#139)
  swarph cell identity provision|status|config|canary <cell> ...
                               Give a cell its own OS identity, phase by phase;
                               prints privileged steps, never runs them (#2007)
"""


def run_cell(argv: Optional[List[str]] = None) -> int:
    if argv is None:
        argv = sys.argv[2:]  # skip "swarph cell"
    if not argv:
        print(_USAGE, file=sys.stderr)
        return 0
    sub, rest = argv[0], argv[1:]
    if sub == "selfcheck":
        from .cell_selfcheck import run_cell_selfcheck
        return run_cell_selfcheck(argv[1:])
    if sub == "probe":
        from .cell_probe import run_cell_probe
        return run_cell_probe(argv[1:])
    if sub == "identity":
        from .identity_provision import run
        return run(rest)
    if sub == "verify":
        return _run_verify(rest)
    if sub == "harden":
        return _run_harden(rest)
    print(f"swarph cell: unknown subcommand {sub!r}\n\n{_USAGE}", file=sys.stderr)
    return 2


def _run_verify(rest: List[str]) -> int:
    if not rest:
        print("swarph cell verify: missing <cell>", file=sys.stderr)
        return 2
    role = rest[0]
    try:
        validate_role(role)  # charset gate before any fs/shell reach
    except CaptureRoleError as exc:
        print(f"swarph cell verify: {exc}", file=sys.stderr)
        return 2
    result = _verify.verify_cell(role)
    stream = sys.stdout if result.ok else sys.stderr
    print(f"[verify {role}] {'OK' if result.ok else 'REFUSE'}: {result.reason}", file=stream)
    # Warnings are always loud (stderr/journal) even on an OK verdict — the gate
    # is fail-LOUD; a silent pass on an unprotected cell is the bug being fixed.
    for w in result.warnings:
        print(f"[verify {role}] WARN: {w}", file=sys.stderr)
    return result.code


def _run_harden(rest: List[str]) -> int:
    if not rest:
        print("swarph cell harden: missing <cell>", file=sys.stderr)
        return 2
    role = rest[0]
    try:
        validate_role(role)  # charset gate before any fs/shell reach
    except CaptureRoleError as exc:
        print(f"swarph cell harden: {exc}", file=sys.stderr)
        return 2
    try:
        res = _harden.harden_cell(role)
    except (CellError, CaptureRoleError) as exc:
        print(f"swarph cell harden: {exc}", file=sys.stderr)
        return 1
    print(f"[harden {res.role}] revival kit emitted:")
    print(f"  launch:   {res.launch_script}")
    print(f"  manifest: {res.manifest_path}")
    print(f"  lineage:  {res.lineage_path}")
    print(f"  service:  {res.service}")
    print("\nEnable (commander-gated — harden does NOT install):")
    for line in res.enable_instructions:
        print(f"  {line}")
    return 0
