"""Suite-wide hermeticity: tests must not inherit the developer's swarph environment.

MEASURED 2026-07-29. Nine tests passed in CI and failed on lab-ovh, on identical code:

    with SWARPH_BRAIN_GATEWAY set (a real cell's config)  ->  9 failed
    with it unset (what CI sees)                          ->  48 passed

`brain-ask` and `memory` branch on `SWARPH_BRAIN_GATEWAY` — gateway mode when present,
direct mode when absent. The tests exercise the direct path and never cleared the
variable, so they silently took the OTHER branch on any box where a cell is configured.

>>> CI COULD NEVER SEE THIS: CI HAS NO SWARPH ENV, SO CI ONLY EVER RUNS ONE OF THE TWO
    BRANCHES, AND GREEN CI SAYS NOTHING ABOUT THE OTHER. <<<
It surfaced only because lab-ovh added SWARPH_BRAIN_GATEWAY to its own settings that
morning — a change OUTSIDE the repo, in a file the repo does not know exists — and
every "suite green" reported after that point was measured under an environment CI does
not have. Not wrong; not the same measurement, while being presented as equivalent.

THE RULE THIS ENFORCES: a test declares the environment it needs. Ambient env is not an
input; it is contamination. Anything that wants gateway mode does
`monkeypatch.setenv("SWARPH_BRAIN_GATEWAY", ...)` and thereby says so in the test body,
where the next reader can see it.

This is the same defect family as the other false instruments found the same day — a
`bash --noprofile --norc` "cold" shell that inherits the parent env, and a `fire-now`
"rehearsal" that only marks a watermark: **the instrument could not reach the condition,
and its output was read as evidence about it.**
"""
import builtins
import datetime
import io
import json
import os
import pathlib
import subprocess

import pytest

#: the real entry, kept before any fixture can patch it
_REAL_SUBPROCESS_RUN = subprocess.run

_SRC = str(pathlib.Path(__file__).resolve().parents[1] / "src")


def pytest_configure(config):  # noqa: ARG001 — pytest hook signature
    """Make SUBPROCESS tests import the tree, exactly like in-process tests do.

    >>> `pythonpath` IN THE PYTEST CONFIG BINDS THIS PROCESS ONLY. A SUBPROCESS
        INHERITS PYTHONPATH FROM THE ENVIRONMENT, WHICH PYTEST DOES NOT SET. <<<

    So tests that shell out to `python -m swarph_cli.main` imported whatever is
    INSTALLED while the assertions around them read the tree. That is a
    cross-boundary comparison, and it is silently vacuous whenever the two agree —
    which is always, right up until the tree moves ahead of the install.

    Found by a version bump: `assert __version__ in result.stdout` compared the
    tree's new version against a subprocess printing the installed one. Before the
    `pythonpath` fix BOTH sides were the install, so it passed while measuring
    nothing. CI cannot see this — CI installs editable, so tree and install are the
    same bytes and the boundary is invisible there BY CONSTRUCTION.

    One test had already patched this at its own call site (console-encoding e2e,
    PYTHONPATH="src"). Doing it here covers the other three and every future one,
    because the next person to shell out will not know the boundary exists.

    Deliberately NOT covered: subprocesses launched with -I/-S, which drop
    PYTHONPATH on purpose to assert isolation. Those must keep failing to see the
    tree — that is precisely what they test.
    """
    prior = os.environ.get("PYTHONPATH", "")
    if _SRC not in prior.split(os.pathsep):
        os.environ["PYTHONPATH"] = _SRC + (os.pathsep + prior if prior else "")


# Every env var that changes a code path. Cleared by default so a configured cell's
# box and a bare CI runner produce the SAME result. Add to this list rather than
# letting a new variable quietly fork behaviour again.
# >>> THIS LIST IS ONLY AS GOOD AS ITS COMPLETENESS, AND NOTHING CHECKED IT. <<<
# It stripped MESH_GATEWAY_TOKEN and NOT MESH_GATEWAY_URL, so four tests asserting
# the default gateway measured the developer's box instead of the code — red on any
# machine with the mesh configured, green on a clean one. The more integrated the
# cell, the less usable its test run (card #524).
#
# test_conftest_hermeticity.py now derives the env vars the SOURCE reads and asserts
# each one is either stripped here or exempted with a reason, so the next variable
# cannot leak in silently.
_SWARPH_ENV = (
    # identity + addressing
    "SWARPH_SELF",
    "SWARPH_STATE_ROOT",
    "SWARPH_STATE",
    "SWARPH_CHANNEL",
    "SWARPH_CHANNEL_CELL",
    "SWARPH_BIN",
    "SWARPH_NODE",
    "SWARPH_CELL",
    "SWARPH_SESSION_NAME",
    "SWARPH_TMUX_TARGET",
    "SWARPH_PROXY_SOCKET",
    # supervision (#644): who claims the monitor process — a test box's
    # supervisor env must not leak into pidfile assertions
    "SWARPH_SUPERVISOR",
    # #682: daemon pane probe is per-membrane; a test box's provider
    # must not leak into fail-closed / idle assertions
    "SWARPH_PROVIDER",
    # gateways
    "MESH_GATEWAY_URL",
    "SWARPH_GATEWAY",
    "SWARPH_HIGHLIGHT_GATEWAY",
    "SWARPH_CODEGRAPH_GATEWAY",
    "SWARPH_BRAIN_GATEWAY",
    "SWARPH_BRAIN_MCP",
    "SWARPH_METAEDGE_URL",
    "GBRAIN_MCP_URL",
    # credentials
    "MESH_GATEWAY_TOKEN",
    "MESH_GATEWAY_COMMANDER_TOKEN",
    # card #1645: the commander sub turns the queue on; a configured box's
    # value must not make the suite's queue live.
    "META_EDGE_COMMANDER_SUB",
    "SWARPH_BRAIN_TOKEN",
    "SWARPH_SERVICE_TOKEN",
    "SWARPH_METAEDGE_TOKEN",
    "SWARPH_FACADE_TOKEN",
    "GBRAIN_TOKEN",
    # behaviour switches a test must declare rather than inherit
    "SWARPH_FACADE",
    "SWARPH_FACADE_MODEL",
    "SWARPH_TIMELINE",
    "SWARPH_TIMELINE_DIR",
    # gateway host only — a live MainPID exports this; fallback must not
    # inherit the box's clone path (PR #392 / #716)
    "GATEWAY_TIMELINE_DIR",
    "SWARPH_EMIT_STATE",
    "SWARPH_MEMORY_DIR",
    "SWARPH_CODEGRAPH_INDEX",
    "SWARPH_WITNESS",
    # card #432: a developer's SWARPH_ROWCLEAR=live must not make the suite
    # type /clear. A test that wants shadow or live sets it itself.
    "SWARPH_ROWCLEAR",
    # card #1064: the sweep's repo list, state file and report path must not
    # leak in from the developer's box (a test that wants them passes flags).
    "SWARPH_SWEEP_REPOS",
    "SWARPH_SWEEP_STATE",
    "SWARPH_SWEEP_REPORT",
    # card #1066: quiet-wake opt-in must not leak in (default-off is the
    # regression surface; opt-in tests set it themselves).
    "SWARPH_QUIET_WAKES",
    # bench registry path — a developer's file must not become the suite's
    "SWARPH_BENCH_PROVIDERS",
    # card #1248: the price cache path. A developer's file must not become
    # the suite's table. Tests that want one set it themselves.
    "SWARPH_BENCH_PRICE_CACHE",
    # card #1250: the price source URL. A developer's override must not
    # become the suite's source. Tests that want one set it themselves.
    "SWARPH_BENCH_PRICE_URL",
    # card #1243: session injection reads this repo. A developer's checkout
    # must not become the suite's source. Tests that want one set it.
    "SWARPH_PROVEN_REPO",
    "MESH_DB_PATH",
    "MESH_CALLER_BINDING_ENFORCE",
    "MESH_REVOCATION_ENFORCE",
    "MESH_GROUP_ADMINS",
    # card #1321: layered outbound redaction settings
    "SWARPH_REDACT_AUDIT_LOG",
    "SWARPH_REDACT_CUSTOM_RULES",
    "SWARPH_REDACT_OPTOUT",
    # card #1521: shim firing ledger directory override
    "SWARPH_SHIM_LEDGER_DIR",
    # card #1541: cell_selfcheck fixture-root overrides — a test that wants
    # them sets them itself; the box's values must not become the suite's.
    "SWARPH_SELFCHECK_UNIT_DIRS",
    "SWARPH_SELFCHECK_SYSTEM_CRON_PATHS",
    # card #1685: who an alert escalates to. The wheel names no peer; a test that
    # wants today's lab routing asks for the `lab_routing` fixture below.
    "SWARPH_ESCALATION_TARGET",
    "SWARPH_ESCALATION_ALTERNATE",
    "SWARPH_ROWCLEAR_OPT_IN",
    "SWARPH_TRIAGE_OWNERS_FILE",
    # card #1812: opt-out switch for the Antigravity wait Stop hook
    "SWARPH_DISABLE_WAIT_STOP_HOOK",
    # card #887: env-membrane wait/gh timeouts — a developer's overrides must
    # not become the suite's poll step or deadline. Tests that want them set
    # them themselves via monkeypatch.
    "SWARPH_ENV_GH_TIMEOUT",
    "SWARPH_ENV_WAIT_INTERVAL",
    "SWARPH_ENV_WAIT_TIMEOUT",
)


@pytest.fixture(autouse=True)
def _hermetic_swarph_home(monkeypatch, tmp_path_factory):
    """Point HOME at a tmp dir for every test.

    >>> STRIPPING THE ENVIRONMENT IS NOT ENOUGH: THE SECOND LEAK IS THE FILESYSTEM. <<<
    Token resolution falls back to `Path.home()/.config/swarph/<name>.peer_token`, so on
    a box with a configured cell the suite reads a REAL PEER TOKEN off disk. A test
    asserting `token == "tok"` then fails with the live credential in its diff — which is
    both a false red and a credential in test output.

    Same defect class as the env list above and found in the same pass (card #524): a
    guard that covers one channel while a second channel carries the same state. Ambient
    state is not an input a test may inherit, whichever door it arrives through.
    """
    # NOT inside the test's own `tmp_path`: several tests assert `tmp_path` is empty
    # to prove a dry-run wrote nothing, and a fake home there is an extra entry that
    # fails them. The isolation must not become a fixture that plants evidence in the
    # place under inspection.
    home = tmp_path_factory.mktemp("hermetic-home")
    # >>> HOME ANSWERS TWO QUESTIONS AND ONLY ONE OF THEM IS OURS. <<< It resolves
    # CONFIG (~/.config/swarph/<name>.peer_token — the leak) and PACKAGES (Python's
    # user site, ~/.local/lib/...). Redirecting it for the first also moves the second,
    # so the three subprocess tests that shell out to `python3 -m swarph_cli.main` lost
    # their imports. Pin PYTHONUSERBASE to the REAL home so package lookup stays put
    # while config lookup moves. Split the state; do not special-case the callers.
    real_home = os.environ.get("HOME") or str(pathlib.Path.home())
    monkeypatch.setenv("PYTHONUSERBASE",
                       os.environ.get("PYTHONUSERBASE",
                                      str(pathlib.Path(real_home) / ".local")))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # Path.home() on Windows
    # cursor-lin, review of PR #264: the SAME DOOR HAS A THIRD HINGE. cell.py honours
    # XDG_CONFIG_HOME (:78) *and* XDG_STATE_HOME (:90) for the state root. Deleting one
    # and not the other is the MESH_GATEWAY_TOKEN/URL pairing again, one layer down.
    # Both are invisible to the completeness lock, whose prefix filter is SWARPH_/MESH_/
    # GBRAIN_ — a guard cannot check the case it is not looking at.
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)


@pytest.fixture(autouse=True)
def _no_live_opencode_timer_file(monkeypatch, tmp_path):
    """`swarph usage show` reads opencode's hourly timer file directly (2026-12-14).

    On a box that has the real /var/lib/swarph-usage/opencode-go.json, every show test
    would read it. Point the default at a file that does not exist; tests that need a
    reading pass --opencode-file or set SWARPH_OPENCODE_USAGE_FILE."""
    from swarph_cli.usage import opencode as _opencode
    monkeypatch.setattr(_opencode, "DEFAULT_USAGE_FILE", str(tmp_path / "no-opencode-go.json"))
    monkeypatch.delenv(_opencode.ENV_USAGE_FILE, raising=False)  # an ambient override must not reach show tests either


@pytest.fixture(autouse=True)
def _hermetic_swarph_env(monkeypatch):
    """Strip ambient swarph config from every test.

    autouse so it cannot be forgotten — the failure mode it prevents is invisible to
    the person who forgets, and shows up only on a box configured differently from
    theirs.
    """
    for name in _SWARPH_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _fresh_no_target_line(monkeypatch):
    """The "no target configured" line prints once per process; a test must see it
    again."""
    from swarph_cli import escalation

    monkeypatch.setattr(escalation, "_SAID", set())


@pytest.fixture
def lab_routing(monkeypatch):
    """Card #1685: today's routing, declared. Before #1685 the wheel hardcoded these
    peers; lab's deploy now sets these three (plus a local triage owner map, see
    the PR body). Tests that route through the triage owner map pass their own."""
    monkeypatch.setenv("SWARPH_ESCALATION_TARGET", "lab-ovh")
    monkeypatch.setenv("SWARPH_ESCALATION_ALTERNATE", "drop-on-meta-edge")
    monkeypatch.setenv("SWARPH_ROWCLEAR_OPT_IN", "drop-on-meta-edge")


@pytest.fixture(autouse=True)
def _hermetic_bench_prices(monkeypatch, tmp_path_factory, _hermetic_swarph_env):
    """Prices capture their path at import; env/HOME isolation alone is too late.

    Cache/refresh tests explicitly replace this default with their fixtures.
    """
    from swarph_cli.bench import prices

    # A fresh process cannot inherit _MAP; an empty on-disk table would fetch.
    table = {"test-price-control": {"in": 0.0, "out": 0.0}}
    cache = tmp_path_factory.mktemp("bench-prices") / "llm_prices.json"
    cache.write_text(json.dumps({
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "prices": table,
    }), encoding="utf-8")
    monkeypatch.setenv("SWARPH_BENCH_PRICE_CACHE", str(cache))
    monkeypatch.setattr(prices, "_CACHE_PATH", str(cache))
    monkeypatch.setattr(prices, "_MAP", table)
    monkeypatch.setattr(prices, "_FALLBACK_WARNED", set())


#: #1010 strand-only: the suite makes ZERO unmocked tmux calls against
#: live panes. MEASURED 2026-10-06 (#1083): test_mesh_sidecar_wake_
#: survives_read read the LIVE grok:0.0 pane whenever its autouse patch
#: list missed a seam — on a box where that cell was mid-turn, the test
#: deferred and failed for reasons outside the repo, identically at base
#: and head. The suite's green must mean the same thing on a bare CI
#: runner and on a box with 12 live cells, and a test that reaches a
#: real pane is measuring the box, not the code. A test that genuinely
#: needs the real binary opts in with @pytest.mark.live_tmux and says so
#: in its body — there is no such test today.
@pytest.fixture(autouse=True)
def _no_unmocked_tmux(request, monkeypatch):
    if request.node.get_closest_marker("live_tmux"):
        return

    def _guarded_run(argv, *args, **kwargs):
        if isinstance(argv, (list, tuple)) and argv and argv[0] == "tmux":
            # #1034: a pane-mode query is answerable WITHOUT a real pane -- a
            # bare runner is not in copy-mode. Answer "0" (not in mode) so the
            # many deliver-path tests need not each script this new seam; the
            # live_tmux test drives the real binary.
            if any("pane_in_mode" in str(a) for a in argv):
                return subprocess.CompletedProcess(argv, 0, stdout="0", stderr="")
            raise AssertionError(
                f"unmocked tmux call in {request.node.nodeid}: "
                f"{list(argv[:4])} — script the seam (subprocess.run / "
                "_capture_pane_lines / _tmux_session_created) or mark the "
                "test live_tmux with a stated reason")
        return _REAL_SUBPROCESS_RUN(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _guarded_run)


# ── card #1541: no real host .env may be opened by the test suite ──────
# SCOPE: the WHOLE test suite (all test modules). The guard RAISES
# AssertionError BEFORE any forbidden open executes (it never calls through
# on a forbidden path, so no real file is ever opened). Opens under the
# test's tmp_path (or the pytest basetemp) are allowed — fixtures live
# there. It patches builtins.open, io.open, os.open and
# pathlib.Path.open (Path.read_text/read_bytes go through Path.open).
_REAL_BUILTINS_OPEN = builtins.open
_REAL_IO_OPEN = io.open
_REAL_OS_OPEN = os.open
_REAL_PATH_OPEN = pathlib.Path.open


@pytest.fixture(autouse=True)
def _no_host_env_open(request, monkeypatch, tmp_path, tmp_path_factory):
    allowed_root = tmp_path.resolve()
    basetemp_root = tmp_path_factory.getbasetemp().resolve()
    _sep = "\\" if os.name == "nt" else "/"

    def _norm_key(path: pathlib.Path) -> str:
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError):
            resolved = path
        text = str(resolved)
        if os.name == "nt":
            text = os.path.normcase(text.replace("/", "\\")).casefold()
        else:
            text = os.path.normpath(text)
        return text.rstrip("\\/") or text

    allowed_key = _norm_key(allowed_root)
    allowed_prefix = allowed_key if allowed_key.endswith(_sep) else allowed_key + _sep
    basetemp_key = _norm_key(basetemp_root)
    basetemp_prefix = basetemp_key if basetemp_key.endswith(_sep) else basetemp_key + _sep

    def _forbidden(file) -> bool:
        if isinstance(file, int):
            return False
        try:
            raw = os.fspath(file)
        except TypeError:
            return False
        if isinstance(raw, bytes):
            raw = os.fsdecode(raw)
        # Normalise separators before naming/resolving so a forward-slash
        # (systemd-style) spelling of a tmp_path fixture on Windows compares
        # equal to the backslash spelling tmp_path itself uses.
        if os.name == "nt":
            raw = raw.replace("/", "\\")
        name = pathlib.Path(raw).name
        if not (name.endswith(".env") or name == "dsn.env"):
            return False
        resolved = pathlib.Path(raw).expanduser()
        if not resolved.is_absolute():
            resolved = pathlib.Path.cwd() / resolved
        candidate_key = _norm_key(resolved)
        if candidate_key == allowed_key or candidate_key.startswith(allowed_prefix):
            return False
        if candidate_key == basetemp_key or candidate_key.startswith(basetemp_prefix):
            return False
        return True

    def _check(file):
        if _forbidden(file):
            raise AssertionError(
                f"forbidden .env open outside tmp_path ({allowed_root}): "
                f"{file!r} — point the selfcheck at a tmp_path fixture "
                f"(card #1541)")

    def _guarded_builtins_open(file, *args, **kwargs):
        _check(file)
        return _REAL_BUILTINS_OPEN(file, *args, **kwargs)

    def _guarded_io_open(file, *args, **kwargs):
        _check(file)
        return _REAL_IO_OPEN(file, *args, **kwargs)

    def _guarded_os_open(file, *args, **kwargs):
        _check(file)
        return _REAL_OS_OPEN(file, *args, **kwargs)

    def _guarded_path_open(self, *args, **kwargs):
        _check(self)
        return _REAL_PATH_OPEN(self, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", _guarded_builtins_open)
    monkeypatch.setattr(io, "open", _guarded_io_open)
    monkeypatch.setattr(os, "open", _guarded_os_open)
    monkeypatch.setattr(pathlib.Path, "open", _guarded_path_open)
