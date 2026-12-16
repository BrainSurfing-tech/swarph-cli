"""``swarph gh-route`` — the #397 PreToolUse hook body, and its inspector.

Two entry points, one resolver:

  ``swarph gh-route hook``    reads a Claude Code PreToolUse payload on stdin and
                              emits the hook JSON that rewrites `gh ...` into
                              `GH_TOKEN=$(gh auth token --user <login>) gh ...`,
                              or DENIES when the cell is unmapped.
  ``swarph gh-route show``    prints what THIS cell would resolve to, and exits
                              non-zero on a refusal.

>>> `show` EXISTS BECAUSE A ROUTER YOU CANNOT INTERROGATE IS A SECOND AMBIENT
IDENTITY. <<< The whole defect class here is that structured provenance and prose
provenance disagreed and nothing could notice. An operator must be able to ask
"who am I about to be?" without performing a write to find out — the same reason
GET /whoami exists on the gateway and the same reason a DELETE was the wrong way
to learn a token's binding.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Optional

from swarph_cli import identity
from swarph_cli import gh_identity as ghid
from swarph_cli.cell import cells_dir
from swarph_cli.console_safe import print_safe


_MAX_HOOK_INPUT_CHARACTERS = 1536000


def _deny(reason: str) -> int:
    """Emit a PreToolUse denial. The reason is operator-facing and must name the
    remedy — a refusal that does not carry its escape is #468's class."""
    json.dump({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": f"swarph gh-route (#397): {reason}",
        }
    }, sys.stdout)
    sys.stdout.write("\n")
    return 0


def _allow_unchanged() -> int:
    """Say nothing. An empty output leaves the tool call exactly as it was — the
    router must be inert on every command it does not own."""
    return 0


def run_hook(stdin_text: Optional[str] = None) -> int:
    state_token = ghid._HOOK_STATE.set({"scans": {}, "work": None})
    try:
        return _run_hook(stdin_text)
    except ghid.RouterRefusal as exc:
        return _deny(str(exc))
    except Exception as exc:
        # A hook crash otherwise leaves gh on the ambient shared identity.
        return _deny(f"identity routing failed ({type(exc).__name__}); "
                     "correct the command or hook payload and retry")
    finally:
        ghid._HOOK_STATE.reset(state_token)


def _run_hook(stdin_text: Optional[str] = None) -> int:
    raw = stdin_text if stdin_text is not None else sys.stdin.read(_MAX_HOOK_INPUT_CHARACTERS + 1)
    if len(raw or "") > _MAX_HOOK_INPUT_CHARACTERS:
        raise ghid.RouterRefusal("command too long to route; use a file or split the command and retry")
    # PS 5.1 native pipes prefix a (double) UTF-8 BOM; strip before parse.
    raw = (raw or "").lstrip("\ufeff")
    payload = json.loads(raw or "{}")

    command = (payload.get("tool_input") or {}).get("command") or ""
    if not ghid.targets_gh(command):
        return _allow_unchanged()
    state = ghid._HOOK_STATE.get()
    work_token = ghid._ROUTING_WORK.set(state["work"] if state is not None else None)
    try:
        return _route_targeted(payload, command)
    finally:
        ghid._ROUTING_WORK.reset(work_token)


def _route_targeted(payload: dict, command: str) -> int:
    if ghid.has_disallowed_gh_token_assignment(command):
        return _deny("text still contains GH_TOKEN; put that text in "
                     "--body-file or use the explicit form "
                     "GH_TOKEN=$(gh auth token [--user WORD] [--hostname WORD])")
    if ghid.has_unterminated_heredoc(command):
        return _deny("command has an unterminated or unclassifiable heredoc; "
                     "close the heredoc delimiter on its own line or pass input "
                     "via a file")
    if ghid.already_explicit(command):
        # The caller named a credential. #332: an explicit argument is a decision.
        return _allow_unchanged()

    peer = identity.declared(env=identity.SELF_ONLY)[0] or ""
    try:
        res = ghid.resolve(peer or None)
    except ghid.RouterRefusal as exc:
        return _deny(str(exc))
    except Exception as exc:
        # >>> A CRASHED RESOLVER MUST DENY, NOT EXIT NON-ZERO. <<< Claude Code blocks a
        # PreToolUse call only on exit 2 or a deny; any other failure lets `gh` run as
        # the active account (#360). drop-on-meta-edge measured it on #1818.
        return _deny(f"the identity resolver crashed, so no identity was resolved: "
                     f"{type(exc).__name__}: {exc}")

    rewritten = ghid.inject(command, res.login)
    updated = dict(payload.get("tool_input") or {})
    updated["command"] = rewritten
    json.dump({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "updatedInput": updated,
        },
        # >>> STATE THE IDENTITY. <<< A wrong mapping must be DIAGNOSABLE rather
        # than silently wrong; the injected identity is the one fact a reader needs
        # and the one the old ambient path never printed.
        "systemMessage": f"gh identity: {res.peer} -> {res.login} (#397 router)",
    }, sys.stdout)
    sys.stdout.write("\n")
    return 0


def run_show() -> int:
    peer = identity.declared(env=identity.SELF_ONLY)[0] or ""
    try:
        res = ghid.resolve(peer or None)
    except Exception as exc:  # RouterRefusal, or a resolver crash: both are "no identity"
        print_safe(f"swarph gh-route: REFUSED\n  {exc}", file=sys.stderr)
        return 1
    print_safe(f"cell        {res.peer}")
    print_safe(f"github      {res.login}")
    print_safe(f"mapping     {res.source}")
    print_safe(f"injected as GH_TOKEN=$(gh auth token --user {res.login}) <your gh command>")
    return 0


def _cells_on_this_box() -> list:
    """Every cell config on this box — NOT just the caller.

    >>> THE HOOK IS INSTALLED PER-BOX AND FIRES FOR EVERY CELL SHARING IT. <<< A
    preflight that inspects only the caller reports GREEN on a box where five other
    cells are one install away from a total `gh` refusal. lab-ovh runs eleven cells
    on one uid; a caller-scoped check there measures the wrong population, which is
    the defect this whole card family keeps finding.

    >>> IT MUST RETURN THE MESH NAME, NOT THE FILENAME. <<< The router resolves
    `SWARPH_SELF` (run_show, and the hook path) and looks THAT up in the mapping. A
    preflight keyed on `p.stem` is asking a different question than the thing it
    certifies, and the two only agree when the filename happens to equal the mesh name.

    Found on lab-ovh 2026-08-18: `lab.yaml` carries `name: lab-ovh` with `role: lab` —
    a deliberate split (commander, 2026-05-28: "I want lab to be lab"; the mesh name is
    lab-ovh, the display role is lab). Doctor reported `lab -> (unmapped)` while
    SWARPH_SELF=lab-ovh WAS mapped and would have worked.

    Both directions are wrong, and the second is the dangerous one:
      FALSE POSITIVE  doctor cries refusal for a cell that resolves fine
      FALSE NEGATIVE  "fix" it by adding the FILENAME key and doctor goes GREEN while
                      the router still looks up the mesh name — a preflight certifying
                      an install that refuses every gh call. A green that means nothing
                      is worse than a red that means nothing.
    """
    import yaml  # local import — keeps `swarph --version` PyYAML-free (cell.py:254)

    out = []
    try:
        files = sorted(cells_dir().glob("*.yaml"))
    except Exception:
        return []

    for f in files:
        try:
            doc = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
            name = doc.get("name") if isinstance(doc, dict) else None
        except (OSError, UnicodeDecodeError, RecursionError) as exc:
            # >>> AN UNREADABLE CONFIG IS NOT A CELL NAMED AFTER ITS FILE. <<< The first
            # version's docstring promised this distinction and the CODE DID NOT MAKE IT:
            # OSError and no-name-found both set name=None and both fell through to
            # f.stem, so an unreadable config was silently reported as a mesh name that
            # nothing had asserted. gpu-wsl, reviewing PR #262: "the docstring asserts a
            # safety property the code does not have, which is exactly the invents-a-fact
            # failure that same docstring warns against."
            #
            # Report it as unreadable and let doctor surface it. Coverage lab cannot
            # establish must not be reported as coverage it has.
            print_safe(f"  UNREADABLE  {f.name}: {exc} — cannot determine this cell's "
                       f"mesh name, so it is NOT counted as covered", file=sys.stderr)
            continue
        except yaml.YAMLError as exc:
            print_safe(f"  UNPARSEABLE {f.name}: {exc} — cannot determine this cell's "
                       f"mesh name, so it is NOT counted as covered", file=sys.stderr)
            continue
        # Fall back to the stem ONLY when the file parsed and declares no name — a real
        # fact about a readable config, not a guess about an unreadable one.
        out.append(name if isinstance(name, str) and name else f.stem)
    return sorted(out)


def _any_yaml_login() -> bool:
    """True when at least one cell yaml on this box carries a ``github:`` value. With no
    json AND no yaml login the router is unconfigured, not merely incomplete."""
    import yaml  # local import — keeps `swarph --version` PyYAML-free (cell.py:254)

    try:
        files = sorted(cells_dir().glob("*.yaml"))
    except OSError:
        return False
    for f in files:
        try:
            doc = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        except Exception:
            continue
        if isinstance(doc, dict) and doc.get(ghid.YAML_KEY):
            return True
    return False


def run_doctor(quiet: bool = False) -> int:
    """Would installing the router REFUSE anyone on this box? Answer BEFORE installing.

    >>> THE ORDERING IS THE HAZARD, NOT THE REFUSAL. <<< Rule 1 is CORRECT to refuse an
    unmapped cell — falling back to the ambient account is how a cell ran five days as
    another cell (#360). But `~/.config/swarph/gh-identities.json` does not exist on
    lab-ovh, so installing the hook first makes the router refuse EVERY `gh` call on
    the box, discovered one broken command at a time.

    A quoted mention is not a `gh` call (card #1340): `git commit -m "fix; gh routing
    was wrong"` is left alone. The refusal is every real `gh` invocation.

    Exit 0 only when every cell on this box resolves. Non-zero is "do not install yet".
    One exception, --quiet only (the SessionStart hook, #2072): a box with no identity at all
    prints one line and exits 0.

    #1144: each cell is checked through ``ghid.resolve`` — THE SAME CALL THE HOOK MAKES —
    so a yaml-mapped cell reads ok and a yaml/json disagreement reads REFUSED here
    exactly as it would at the first `gh` call. A preflight that loads the json itself
    asks a different question than the hook, the defect _cells_on_this_box records.
    """
    mp = ghid.mapping_path()
    named = bool(os.environ.get(ghid.MAPPING_ENV, "").strip())
    if quiet and not named and not mp.exists() and not _any_yaml_login():
        # #2072: --quiet is the plugin's SessionStart hook, and its rc 1 showed as "Hook
        # failed rc=1" on every Codex session start of a cell with no GitHub identity. That
        # state is reported, not failed. A mapping NAMED by the env var but missing is a
        # misconfiguration and still refuses below. The router still refuses this box's gh
        # calls, and hooks init (non-quiet) still gates on rc 1.
        print_safe(f"swarph gh-route: no GitHub identity on this box (no {mp}, no cell yaml "
                   f"with '{ghid.YAML_KEY}:'); its gh calls will be refused")
        return 0
    try:
        if mp.exists():
            ghid.load_mapping(mp)        # an UNREADABLE json refuses every cell: say so once
        elif not _any_yaml_login():
            raise ghid.RouterRefusal(
                f"no GitHub identity mapping at {mp}, and no cell yaml under "
                f"{cells_dir()} carries '{ghid.YAML_KEY}:'.")
    except ghid.RouterRefusal as exc:
        print_safe(
            f"swarph gh-route doctor: REFUSED\n  {exc}\n"
            f"  >>> DO NOT INSTALL THE HOOK UNTIL THIS EXISTS. <<< The router correctly\n"
            f"  refuses every real `gh` call without it. A quoted mention of gh is not\n"
            f"  one of those calls (card #1340).",
            file=sys.stderr)
        return 1

    cells = _cells_on_this_box()
    if not cells:
        # >>> AN EMPTY CELL LIST IS NOT A CLEAN BOX. <<< It is a box whose config
        # directory is missing or unreadable, and "0 of 0 refused, all good" would be
        # a green derived from having looked nowhere.
        print_safe(
            f"swarph gh-route doctor: CANNOT EVALUATE — no cell configs found under\n"
            f"  {cells_dir()}. This is not a clean box, it is an unread one. The hook\n"
            f"  fires for every cell here and this check cannot see any of them.",
            file=sys.stderr)
        return 1

    unmapped = []
    rows = []
    for c in cells:
        try:
            res = ghid.resolve(c, cells=cells_dir())
        except ghid.RouterRefusal as exc:
            unmapped.append(c)
            why = str(exc).splitlines()[0]
            rows.append(f"  REFUSED  {c} -> (unmapped)  [{why}]")
            continue
        where = "yaml" if res.source.endswith(".yaml") else "json"
        rows.append(f"  ok       {c} -> {res.login}  [{where}: {res.source}]")
    # --quiet is one line when every cell resolves. A refusal still prints the
    # full table: the operator has to see which cell, not only a count (#1346).
    if unmapped or not quiet:
        for line in rows:
            print_safe(line)
        print(f"\ncell yamls: {cells_dir()}  (read first, key '{ghid.YAML_KEY}:')")
        print(f"mapping:    {mp}  (fallback, retiring)")
    if unmapped:
        print(f">>> {len(unmapped)} of {len(cells)} cells on this box would be REFUSED: "
              f"{', '.join(unmapped)}")
        print("    Add them to the mapping before installing the hook.")
        return 1
    print(f"all {len(cells)} cells on this box resolve — safe to install")
    return 0


def run_gh_route(argv: list[str]) -> int:
    p = argparse.ArgumentParser(
        prog="swarph gh-route",
        description="#397 GitHub identity router: resolve a cell's gh identity, or refuse.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("hook", help="PreToolUse hook body (reads the payload on stdin)")
    sub.add_parser("show", help="print what THIS cell resolves to; non-zero on refusal")
    doctor = sub.add_parser(
        "doctor", help="would installing the hook refuse anyone ON THIS BOX?")
    doctor.add_argument(
        "--quiet", action="store_true",
        help="one line when every cell resolves; the full table when one is refused")
    args = p.parse_args(argv)
    if args.cmd == "hook":
        return run_hook()
    if args.cmd == "doctor":
        return run_doctor(quiet=args.quiet)
    return run_show()
