"""An idle Claude Code composer shows a dim prompt suggestion; the gate must read it as clear.

When a Claude Code turn ends, the composer shows a predicted next prompt, drawn
dim (SGR 2) after the ``❯``. A plain ``capture-pane -p`` drops the styling, so
the politeness gate read ``❯ yes, send it to lab`` as a human's half-typed
line. Every tmux wake was then deferred with "composer holds human text" for as
long as the cell sat idle: exactly when a wake is needed. While a turn runs,
there is no suggestion and the gate defers correctly ("muse turn in progress").

Measured live on workstation-lc (Windows, psmux, named Claude Code session)
2026-11-29 with ``capture-pane -p -e``. The idle composer row was::

    '\\x1b[0m❯\\xa0\\x1b[0;2myes, send it to lab\\x1b[0m'

The gate now re-reads the composer row with ``-e`` when the plain read says
busy or wake. Dim text matching the plain read reads clear, even when it equals
the wake prompt. Wake text counts as the wake only when the styled read proves
it typed; anything else (unreadable, changed screen, partly dim) reads busy.
The styled read is one stream over every captured row, so a row starts in the
faint state the rows above it leave (validate #7147).

Enter on a Claude Code pane no longer rests on styling (ruling 108786): each
wake literal carries a fresh random token, and Enter goes only to a composer
whose PLAIN read is exactly that tokened literal, once per token.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from swarph_cli.commands import mesh

_FIX = Path(__file__).resolve().parent / "fixtures" / "muse-1017"

NAMED_RULE = "─" * 85 + " some-cell ─"
PURE_RULE = "─" * 100
FOOTER = [
    "  Model 1M high │ ctx ██░░░░░░░░ 24% │ repo on some-branch",
    "  some-cell │ mesh ● │ chan stalled",
    "  ⏵⏵ auto mode on · 2 shells · ← 2 agents · ↓ to manage",
]
SUGGESTION_ROW = "\x1b[0m❯\xa0\x1b[0;2myes, send it to lab\x1b[0m"


def _plain(row: str) -> str:
    return mesh._strip_ansi(row)


def _screens(composer_raw: str, *, upper: str = NAMED_RULE, footer=FOOTER,
             lead=None):
    if lead is None:
        lead = ["● Ran a shell command",
                "› Message from @general-purpose (ctrl+o to expand)"]
    raw = list(lead) + [upper, composer_raw, PURE_RULE] + list(footer)
    return [_plain(r) for r in raw], raw


def _state(monkeypatch, composer_raw: str, *, ansi="same", upper: str = NAMED_RULE):
    plain, raw = _screens(composer_raw, upper=upper)
    monkeypatch.setattr(mesh, "_capture_pane_lines", lambda target: plain)
    if ansi == "same":
        ansi_lines = raw
    elif ansi is None:
        ansi_lines = None
    else:
        ansi_lines = _screens(ansi, upper=upper)[1]
    monkeypatch.setattr(mesh, "_capture_pane_ansi", lambda target: ansi_lines)
    return mesh._composer_state("some-cell")


@pytest.mark.parametrize("upper", [NAMED_RULE, PURE_RULE], ids=["named", "unnamed"])
def test_dim_prompt_suggestion_reads_clear(monkeypatch, upper):
    # The measured row. Before the fix this read "busy" and deferred every wake.
    assert _state(monkeypatch, SUGGESTION_ROW, upper=upper) == "clear"


def test_typed_text_reads_busy(monkeypatch):
    assert _state(monkeypatch, "\x1b[0m❯\xa0half-typed note\x1b[0m") == "busy"


def test_typed_prefix_with_dim_completion_reads_busy(monkeypatch):
    # A human started typing; the completion is dim, but the typed part is not.
    row = "\x1b[0m❯\xa0yes\x1b[0;2m, send it to lab\x1b[0m"
    assert _state(monkeypatch, row) == "busy"


def test_colour_index_two_is_not_dim(monkeypatch):
    # 38;5;2 is a 256-colour index, not SGR 2: the 2 must not be read as dim.
    row = "\x1b[0m❯\xa0\x1b[38;5;2mgreen human text\x1b[0m"
    assert _state(monkeypatch, row) == "busy"
    row = "\x1b[0m❯\xa0\x1b[38;2;2;2;2mtruecolour human text\x1b[0m"
    assert _state(monkeypatch, row) == "busy"


def test_dim_reset_by_22_then_typed_reads_busy(monkeypatch):
    row = "\x1b[0m❯\xa0\x1b[2mdim\x1b[22m typed\x1b[0m"
    assert _state(monkeypatch, row) == "busy"


def test_unreadable_ansi_capture_stays_busy(monkeypatch):
    assert _state(monkeypatch, SUGGESTION_ROW, ansi=None) == "busy"


def test_screen_changed_between_reads_stays_busy(monkeypatch):
    # The plain read saw one suggestion, the -e read another: do not trust it.
    other = "\x1b[0m❯\xa0\x1b[0;2mcheck the PR\x1b[0m"
    plain, _ = _screens(SUGGESTION_ROW)
    monkeypatch.setattr(mesh, "_capture_pane_lines", lambda target: plain)
    monkeypatch.setattr(mesh, "_capture_pane_ansi", lambda target: _screens(other)[1])
    assert mesh._composer_state("some-cell") == "busy"


WAKE_SUGGESTION_ROW = f"\x1b[0m❯\xa0\x1b[0;2m{mesh._MUSE_WAKE_PROMPT}\x1b[0m"


def test_empty_composer_never_needs_the_ansi_read(monkeypatch):
    def boom(target):
        raise AssertionError("the -e read runs only for a busy or wake plain read")
    plain, _ = _screens("❯")
    monkeypatch.setattr(mesh, "_capture_pane_lines", lambda target: plain)
    monkeypatch.setattr(mesh, "_capture_pane_ansi", boom)
    assert mesh._composer_state("some-cell") == "clear"


def test_typed_wake_text_reads_wake(monkeypatch):
    assert _state(monkeypatch, f"\x1b[0m❯\xa0{mesh._MUSE_WAKE_PROMPT}\x1b[0m") == "wake"


def test_dim_suggestion_equal_to_the_wake_prompt_reads_clear(monkeypatch):
    # The suggestion is often the last prompt submitted, i.e. the wake itself
    # (gpt-lc's #7140 counterexample a). Dim wake text is not ours: it must not
    # read "wake", or the drain-edge nudge and the Enter guard would press
    # Enter on it.
    assert _state(monkeypatch, WAKE_SUGGESTION_ROW) == "clear"


_HALF = len("check mesh")
WAKE_TYPED_ROW = f"\x1b[0m❯\xa0{mesh._MUSE_WAKE_PROMPT}\x1b[0m"


@pytest.mark.parametrize("row,ansi", [
    (WAKE_TYPED_ROW, None),
    (WAKE_TYPED_ROW, "\x1b[0m❯\xa0check the PR\x1b[0m"),
    (f"\x1b[0m❯\xa0{mesh._MUSE_WAKE_PROMPT[:_HALF]}"
     f"\x1b[0;2m{mesh._MUSE_WAKE_PROMPT[_HALF:]}\x1b[0m", "same"),
], ids=["unreadable", "screen-changed", "partly-dim"])
def test_wake_text_not_proven_typed_reads_busy(monkeypatch, row, ansi):
    # Wake text is ours only when the styled read proves it typed. Anything
    # else reads busy, so neither the nudge nor the guard sends an Enter.
    assert _state(monkeypatch, row, ansi=ansi) == "busy"


def test_dim_text_above_the_box_is_not_the_composer(monkeypatch):
    # A dim transcript row is not the composer; only the boxed row counts.
    plain, raw = _screens("\x1b[0m❯\xa0half-typed note\x1b[0m")
    raw = ["\x1b[2m❯ an old dim echo\x1b[0m"] + raw
    plain = [_plain(r) for r in raw]
    monkeypatch.setattr(mesh, "_capture_pane_lines", lambda target: plain)
    monkeypatch.setattr(mesh, "_capture_pane_ansi", lambda target: raw)
    assert mesh._composer_state("some-cell") == "busy"


# --- the sink: Enter only once the wake text is in the composer ---------------
#
# Enter on a Claude Code composer that still shows its suggestion submits the
# suggestion as the user's own line. If the `-l` literal never lands (psmux
# drops), the first Enter would forge a prompt ("yes, send it to lab"). On a
# Claude Code pane (its mode row under the box, or a dim suggestion) Enter is
# sent only after the literal, only on typed wake text, and at most once.


class _Calls(list):
    """The send-keys/capture log, plus the fake pane's state: ``typed`` (the
    literals that landed), ``pane["base"]`` (the row shown when nothing is
    typed), ``pane["lands"]`` (overrides ``lands`` once set) and
    ``pane["typed_dim"]`` (draw what landed dim).

    Fault injection (validate #7150): ``pane["fail"](i, ansi, site)`` makes
    capture ``i`` fail with ``pane.get("fail_rc", 1)`` and no output (or
    time out, with ``fail_rc="timeout"``). Every
    capture is recorded in ``captures`` with its index, whether it was the
    ``-e`` read, the code that asked for it (``site``: the first two
    callers outside the capture helpers) and its position in the log."""


def _fake_tmux(monkeypatch, *, lands: bool, suggestion: str = SUGGESTION_ROW,
               enter_submits: bool = True, after_enter: str | None = None,
               upper: str = NAMED_RULE, footer=FOOTER, lead=None):
    calls = _Calls()
    typed: list[str] = []
    pane = {"base": suggestion}
    calls.typed, calls.pane, calls.captures = typed, pane, []

    def screen():
        row = _row(typed[-1], dim=pane.get("typed_dim", False)) if typed else pane["base"]
        return _screens(row, upper=upper, footer=footer, lead=lead)[1]

    def fake_run(argv, **kw):
        calls.append(list(argv))
        if argv[1] == "capture-pane":
            ansi, site, i = "-e" in argv, _capture_site(), len(calls.captures)
            failed = bool(pane.get("fail") and pane["fail"](i, ansi, site))
            calls.captures.append({"i": i, "ansi": ansi, "site": site,
                                   "pos": len(calls) - 1, "failed": failed})
            if failed and pane.get("fail_rc") == "timeout":
                raise subprocess.TimeoutExpired(argv, 5)
            if failed:
                return subprocess.CompletedProcess(
                    argv, pane.get("fail_rc", 1), stdout="", stderr="injected")
            raw = screen()
            out = raw if "-e" in argv else [_plain(r) for r in raw]
            return subprocess.CompletedProcess(argv, 0, stdout="\n".join(out), stderr="")
        if argv[1] == "send-keys":
            if "-l" in argv:
                if pane.get("lands", lands):
                    typed.append(argv[-1])
            elif argv[-1] == "Enter" and enter_submits:
                typed.clear()
                if after_enter is not None:
                    pane["base"] = after_enter
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(mesh.subprocess, "run", fake_run)
    monkeypatch.setattr(mesh.time, "sleep", lambda _s: None)
    return calls


_CAPTURE_HELPERS = {"_capture_pane_lines", "_capture_pane_ansi",
                    "_muse_composer_style"}


def _capture_site() -> tuple:
    """The first two callers outside the capture helpers, innermost first."""
    f, names = sys._getframe(2), []  # 0 = here, 1 = fake_run
    while f is not None and len(names) < 2:
        if f.f_code.co_name not in _CAPTURE_HELPERS:
            names.append(f.f_code.co_name)
        f = f.f_back
    return tuple(names)


def _enters(calls):
    return [c for c in calls if c[1] == "send-keys" and c[-1] == "Enter"]


def _keys(calls):
    return [c[-1] for c in calls if c[1] == "send-keys"]


TOKENED = re.compile(re.escape(mesh._MUSE_WAKE_PROMPT) + r" wake-[a-z0-9]{6}")


def _literals(calls):
    return [c[-1] for c in calls if c[1] == "send-keys" and "-l" in c]


def _one_tokened_then_enter(calls) -> str:
    keys = _keys(calls)
    assert len(keys) == 2 and keys[1] == "Enter", keys
    assert TOKENED.fullmatch(keys[0]), keys[0]
    return keys[0]


def _row(text: str, *, dim: bool = False) -> str:
    if dim:
        return f"\x1b[0m❯\xa0\x1b[0;2m{text}\x1b[0m"
    return f"\x1b[0m❯\xa0{text}\x1b[0m"


STALE = f"{mesh._MUSE_WAKE_PROMPT} wake-old0ld"


SUGGESTIONS = pytest.mark.parametrize(
    "suggestion", [SUGGESTION_ROW, WAKE_SUGGESTION_ROW, "❯"],
    ids=["other-text", "wake-text", "bare-composer"])


@SUGGESTIONS
def test_dropped_literal_never_presses_enter_on_a_suggestion(monkeypatch, suggestion):
    calls = _fake_tmux(monkeypatch, lands=False, suggestion=suggestion)
    assert mesh._tmux_wake("some-cell") is False
    assert _enters(calls) == []


@SUGGESTIONS
def test_landed_literal_is_submitted_once(monkeypatch, suggestion):
    calls = _fake_tmux(monkeypatch, lands=True, suggestion=suggestion)
    assert mesh._tmux_wake("some-cell") is True
    _one_tokened_then_enter(calls)


def test_enter_that_does_not_submit_is_not_repeated(monkeypatch):
    # At most one Enter per delivery on a Claude Code pane: the wake stays owed.
    calls = _fake_tmux(monkeypatch, lands=True, enter_submits=False)
    assert mesh._tmux_wake("some-cell") is False
    _one_tokened_then_enter(calls)


# --- the token (ruling 108786) -------------------------------------------------


def test_each_claude_code_wake_carries_a_fresh_token(monkeypatch):
    calls = _fake_tmux(monkeypatch, lands=True)
    assert mesh._tmux_wake("some-cell") is True
    assert mesh._tmux_wake("some-cell") is True
    first, second = _literals(calls)
    assert TOKENED.fullmatch(first) and TOKENED.fullmatch(second)
    assert first != second
    assert first.isascii()


@pytest.mark.parametrize("composer", [
    WAKE_TYPED_ROW, _row(STALE), _row(STALE, dim=True),
    _row(mesh._MUSE_WAKE_PROMPT + " wake-"), _row("yes, send it to lab")],
    ids=["bare-typed", "stale-typed", "stale-dim", "token-cut", "other-typed"])
def test_dropped_literal_never_presses_enter_on_text_without_its_token(monkeypatch, composer):
    calls = _fake_tmux(monkeypatch, lands=False, suggestion=composer)
    assert mesh._tmux_wake("some-cell") is not True
    assert _enters(calls) == []


@pytest.mark.parametrize("merge", ["suffix", "prefix"])
def test_literal_merged_with_other_text_gets_no_enter(monkeypatch, merge):
    # The plain read must EQUAL the tokened literal; a prefix or suffix match
    # is a human's line with our text in it.
    calls = _fake_tmux(monkeypatch, lands=True)
    fake_run = mesh.subprocess.run

    def run(argv, **kw):
        out = fake_run(argv, **kw)
        if argv[1] == "send-keys" and "-l" in argv:
            lit = calls.typed[-1]
            calls.typed[-1] = lit + " and the PR" if merge == "suffix" else "re: " + lit
        return out

    monkeypatch.setattr(mesh.subprocess, "run", run)
    assert mesh._tmux_wake("some-cell") is None
    assert _enters(calls) == []


def test_stock_muse_literal_is_the_bare_prompt(monkeypatch):
    pane = (_FIX / "idle.txt").read_text(encoding="utf-8")
    calls: list[list[str]] = []

    def fake_run(argv, **kw):
        calls.append(list(argv))
        out = pane if argv[1] == "capture-pane" else ""
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(mesh.subprocess, "run", fake_run)
    monkeypatch.setattr(mesh.time, "sleep", lambda _s: None)
    assert mesh._tmux_wake("muse-1017-sac") is True
    assert _keys(calls) == [mesh._MUSE_WAKE_PROMPT, "Enter"]


class _State:
    def __init__(self, led):
        self.led = led
        self.gateway = "http://stub.invalid"
        self.self_name = "some-cell"
        self.token = "tok"

    def ledger(self, _name):
        return self.led


def test_deliver_dim_wake_suggestion_with_a_dropped_literal(monkeypatch):
    # gpt-lc's #7140 counterexample a, through the sink: at 82dd7a3 the dim
    # suggestion read "wake", deliver pressed Enter on it and returned True.
    calls = _fake_tmux(monkeypatch, lands=False, suggestion=WAKE_SUGGESTION_ROW)
    assert mesh.TmuxSink("some-cell").deliver(_State({}), [], 1) is not True
    assert _enters(calls) == []


# Base ac616d9 traces of a direct _tmux_wake on the stock pane fixtures (a
# static screen: the literal never shows). No token, and the same keys.
_FIXTURES = Path(__file__).resolve().parent / "fixtures"
BASE_TRACES = {
    "muse-1017/draft.txt": (None, [mesh._MUSE_WAKE_PROMPT, "Enter"]),
    "muse-1017/idle.txt": (True, [mesh._MUSE_WAKE_PROMPT, "Enter"]),
    "muse-1017/running.txt": (True, [mesh._MUSE_WAKE_PROMPT, "Enter"]),
    "cell-wake-20/idle-real-20261115.txt": (True, [mesh._MUSE_WAKE_PROMPT, "Enter"]),
    "cell-wake-20/running-real-20261115.txt": (True, [mesh._MUSE_WAKE_PROMPT, "Enter"]),
}


@pytest.mark.parametrize("name", sorted(BASE_TRACES))
def test_stock_pane_fixtures_keep_the_base_trace(monkeypatch, name):
    # muse-1017/draft.txt holds a human draft: typed, not dim, so the pane
    # is not Claude Code and keeps the bare prompt (#7149 accept (c)).
    pane = (_FIXTURES / name).read_text(encoding="utf-8")
    calls: list[list[str]] = []

    def fake_run(argv, **kw):
        calls.append(list(argv))
        out = pane if argv[1] == "capture-pane" else ""
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(mesh.subprocess, "run", fake_run)
    monkeypatch.setattr(mesh.time, "sleep", lambda _s: None)
    result, keys = BASE_TRACES[name]
    assert mesh._tmux_wake("probe-cell") is result
    assert _keys(calls) == keys


def test_token_waits_while_a_turn_runs(monkeypatch):
    # The ledger's own token sits alone in the composer, but a turn is
    # running: an Enter would queue, so defer with zero keys and keep the
    # token for the next poll.
    tok = f"{mesh._MUSE_WAKE_PROMPT} wake-k3f9x2"
    calls = _fake_tmux(monkeypatch, lands=False, suggestion=_row(tok))
    monkeypatch.setattr(mesh, "_agent_running", lambda target: True)
    for state in (lambda led: _standing(monkeypatch, led), _State):
        led = {"wake_token": tok}
        sink = mesh.TmuxSink("some-cell")
        assert sink.deliver(state(led), [], 2) is None
        assert led["wake_token"] == tok
        assert "turn runs" in sink.deferred_reason
    assert _keys(calls) == []


def test_deliver_dim_wake_suggestion_with_a_landed_literal(monkeypatch):
    calls = _fake_tmux(monkeypatch, lands=True, suggestion=WAKE_SUGGESTION_ROW)
    led: dict = {}
    assert mesh.TmuxSink("some-cell").deliver(_State(led), [], 1) is True
    _one_tokened_then_enter(calls)
    assert "wake_token" not in led  # spent on its Enter


def test_deliver_sends_no_enter_on_wake_text_it_never_sent(monkeypatch):
    # Typed wake text in a Claude Code composer, fresh ledger: no literal was
    # sent, so no Enter and no delivery. The wake stays owed.
    calls = _fake_tmux(monkeypatch, lands=False, suggestion=WAKE_TYPED_ROW)
    sink = mesh.TmuxSink("some-cell")
    assert sink.deliver(_State({}), [], 1) is None
    assert _keys(calls) == []
    assert "without this delivery's token" in sink.deferred_reason


def test_late_literal_gets_one_enter_on_the_next_deliver(monkeypatch):
    # psmux delivered the literal after the settle: the first deliver saw
    # no token and sent no Enter; the next one finds this ledger's own token,
    # alone and exact, and presses Enter once.
    calls = _fake_tmux(monkeypatch, lands=False, after_enter="❯")
    led: dict = {}
    sink = mesh.TmuxSink("some-cell")
    assert sink.deliver(_State(led), [], 1) is not True
    assert _enters(calls) == []
    (literal,) = _literals(calls)
    assert led["wake_token"] == literal
    calls.typed.append(literal)  # lands late
    assert sink.deliver(_State(led), [], 1) is True
    assert _keys(calls) == [literal, "Enter"]
    assert "wake_token" not in led and led["wake_outstanding"] is True


def test_token_echoed_after_its_enter_gets_no_second_enter(monkeypatch):
    # Claude Code can show the submitted prompt back as its suggestion, token
    # included. The Enter spent the token, so the echo earns nothing.
    calls = _fake_tmux(monkeypatch, lands=True)
    led: dict = {}
    sink = mesh.TmuxSink("some-cell")
    assert sink.deliver(_State(led), [], 1) is True
    literal = _one_tokened_then_enter(calls)
    calls.pane["lands"] = False  # later wakes drop: only the echo is on screen
    for echo in (_row(literal, dim=True), _row(literal)):
        calls.pane["base"] = echo
        sink.deliver(_standing(monkeypatch, led), [], 2)
        led.pop("wake_outstanding", None)
        sink.deliver(_State(led), [], 2)
    assert len(_enters(calls)) == 1


def test_a_look_that_misses_the_token_retires_it(monkeypatch):
    # The token is live only while the composer is seen holding it: once a
    # look finds anything else, the same text showing up later is an echo.
    calls = _fake_tmux(monkeypatch, lands=False)
    led: dict = {}
    sink = mesh.TmuxSink("some-cell")
    sink.deliver(_State(led), [], 1)
    (literal,) = _literals(calls)
    assert led["wake_token"] == literal
    calls.pane["base"] = "❯"
    sink.deliver(_standing(monkeypatch, led), [], 1)
    assert "wake_token" not in led
    calls.pane["base"] = _row(literal)
    sink.deliver(_standing(monkeypatch, led), [], 1)
    led.pop("wake_outstanding", None)
    sink.deliver(_State(led), [], 1)
    assert _enters(calls) == []


def test_enter_that_did_not_submit_is_never_repeated_across_polls(monkeypatch):
    calls = _fake_tmux(monkeypatch, lands=True, enter_submits=False)
    led: dict = {}
    sink = mesh.TmuxSink("some-cell")
    assert sink.deliver(_State(led), [], 1) is False
    for _ in range(3):
        sink.deliver(_State(led), [], 1)
        sink.deliver(_standing(monkeypatch, led), [], 1)
        led.pop("wake_outstanding", None)
    assert len(_enters(calls)) == 1


@pytest.mark.parametrize("merge", ["suffix", "prefix"])
def test_nudge_needs_the_exact_token_not_a_match_inside_more_text(monkeypatch, merge):
    # A human typed onto the late literal: the token is in the line, but the
    # line is theirs. Both nudges need the plain read to EQUAL the literal.
    tok = f"{mesh._MUSE_WAKE_PROMPT} wake-k3f9x2"
    line = tok + " and the PR" if merge == "suffix" else "re: " + tok
    calls = _fake_tmux(monkeypatch, lands=False, suggestion=_row(line))
    led = {"wake_token": tok}
    mesh.TmuxSink("some-cell").deliver(_standing(monkeypatch, led), [], 2)
    led = {"wake_token": tok}
    mesh.TmuxSink("some-cell").deliver(_State(led), [], 2)
    assert _enters(calls) == []


# --- the dim veto (ruling 108797: veto only) -----------------------------------


def test_human_enter_then_echo_gets_no_enter(monkeypatch):
    # The late literal landed, a human submitted it between polls, and
    # Claude Code drew it back as the dim suggestion, token included. The
    # plain read equals the token, but the styled read proves the row dim:
    # no Enter, and the token retires.
    calls = _fake_tmux(monkeypatch, lands=False)
    led: dict = {}
    sink = mesh.TmuxSink("some-cell")
    sink.deliver(_State(led), [], 1)
    (literal,) = _literals(calls)
    assert led["wake_token"] == literal
    calls.pane["base"] = _row(literal, dim=True)
    assert sink.deliver(_State(led), [], 1) is None
    assert "wake_token" not in led
    assert "drawn dim" in sink.deferred_reason
    assert _enters(calls) == []


@pytest.mark.parametrize("path", ["standing", "fresh"])
def test_dim_echo_of_our_token_is_vetoed_and_retired(monkeypatch, path):
    tok = f"{mesh._MUSE_WAKE_PROMPT} wake-k3f9x2"
    calls = _fake_tmux(monkeypatch, lands=False, suggestion=_row(tok, dim=True))
    led = {"wake_token": tok}
    sink = mesh.TmuxSink("some-cell")

    def state():
        return _standing(monkeypatch, led) if path == "standing" else _State(led)

    assert sink.deliver(state(), [], 2) is None
    assert "wake_token" not in led
    calls.pane["base"] = _row(tok)  # the same text now typed: retired
    sink.deliver(state(), [], 2)
    assert _enters(calls) == []


def test_typed_literal_drawn_dim_is_vetoed_in_tmux_wake(monkeypatch):
    calls = _fake_tmux(monkeypatch, lands=True)
    calls.pane["typed_dim"] = True
    led: dict = {}
    assert mesh.TmuxSink("some-cell").deliver(_State(led), [], 1) is None
    assert len(_literals(calls)) == 1 and _enters(calls) == []
    assert "wake_token" not in led  # retired, not kept for a later nudge


@pytest.mark.parametrize("style", ["unreadable", "unproven"])
def test_unproven_style_never_vetoes_the_exact_token(monkeypatch, style):
    # The -e parser never causes a key, and never blocks one: the token
    # alone decides when the style cannot be proven.
    tok = f"{mesh._MUSE_WAKE_PROMPT} wake-k3f9x2"
    upper = NAMED_RULE + ("\x1b[38;9;2m" if style == "unproven" else "")
    calls = _fake_tmux(monkeypatch, lands=False, suggestion=f"❯\xa0{tok}",
                       after_enter="❯", upper=upper)
    if style == "unreadable":
        monkeypatch.setattr(mesh, "_capture_pane_ansi", lambda target: None)
    led = {"wake_token": tok}
    assert mesh.TmuxSink("some-cell").deliver(_standing(monkeypatch, led), [], 2) is True
    assert _keys(calls) == ["Enter"]


def test_unreadable_style_never_vetoes_tmux_wake(monkeypatch):
    calls = _fake_tmux(monkeypatch, lands=True, after_enter="❯")
    monkeypatch.setattr(mesh, "_capture_pane_ansi", lambda target: None)
    assert mesh._tmux_wake("some-cell") is True
    _one_tokened_then_enter(calls)


def test_stale_ledger_token_does_not_match_a_new_composer(monkeypatch):
    calls = _fake_tmux(monkeypatch, lands=False, suggestion=_row(STALE))
    led = {"wake_token": f"{mesh._MUSE_WAKE_PROMPT} wake-abc123"}
    mesh.TmuxSink("some-cell").deliver(_standing(monkeypatch, led), [], 2)
    led.pop("wake_outstanding", None)
    mesh.TmuxSink("some-cell").deliver(_State(led), [], 2)
    assert _enters(calls) == []


# --- grouped SGR parameters (validate #7144) ------------------------------------
#
# gpt-lc's counterexample: 38:5:7;2 (colon-form indexed colour, then faint) on
# exactly the wake text read "wake", and the standing deliver pressed Enter on
# the dim suggestion. A colon group is one parameter; the semicolon forms
# consume exactly their own fields; the 2 that follows is faint in every case.

COLOUR_FORMS = pytest.mark.parametrize("form", [
    "38:5:7", "38:2::10:20:30", "38:2:10:20:30", "48:5:7", "48:2::10:20:30",
    "58:5:7", "58:2::10:20:30",
    "38;5;7", "38;2;10;20;30", "48;5;7", "48;2;10;20;30", "58;5;7", "58;2;10;20;30",
])


def _coloured_wake(form: str, faint: bool) -> str:
    sgr = f"{form};2" if faint else form
    return f"\x1b[0m❯\xa0\x1b[{sgr}m{mesh._MUSE_WAKE_PROMPT}\x1b[0m"


@COLOUR_FORMS
def test_colour_then_faint_reads_clear(monkeypatch, form):
    assert _state(monkeypatch, _coloured_wake(form, True)) == "clear"


@COLOUR_FORMS
def test_colour_without_faint_reads_typed(monkeypatch, form):
    assert _state(monkeypatch, _coloured_wake(form, False)) == "wake"


@pytest.mark.parametrize("sgr", ["38;5", "38;2;10;20", "38;9;2", "48"])
def test_malformed_colour_is_unproven(monkeypatch, sgr):
    row = f"\x1b[0m❯\xa0\x1b[{sgr}m{mesh._MUSE_WAKE_PROMPT}\x1b[0m"
    assert _state(monkeypatch, row) == "busy"


@COLOUR_FORMS
def test_colour_then_faint_never_reaches_enter(monkeypatch, form):
    calls = _fake_tmux(monkeypatch, lands=False, suggestion=_coloured_wake(form, True))
    assert mesh._tmux_wake("some-cell") is False
    assert mesh.TmuxSink("some-cell").deliver(_State({}), [], 1) is not True
    assert _enters(calls) == []


def _standing(monkeypatch, led: dict | None = None):
    from swarph_cli.commands import watchdog
    monkeypatch.setattr(watchdog, "_gateway_unread_count", lambda *a, **k: 1)
    led = {} if led is None else led
    led.update({"wake_outstanding": True,
                "last_wake_injected_at": mesh.time.time()})
    return _State(led)


@COLOUR_FORMS
def test_standing_wake_withholds_enter_on_a_faint_suggestion(monkeypatch, form):
    # The #7144 trace: a standing wake (this ledger sent the literal earlier)
    # must not nudge Enter onto a dim suggestion equal to the wake prompt.
    calls = _fake_tmux(monkeypatch, lands=False, suggestion=_coloured_wake(form, True))
    mesh.TmuxSink("some-cell").deliver(_standing(monkeypatch), [], 2)
    assert _enters(calls) == []


@COLOUR_FORMS
def test_standing_wake_never_nudges_bare_wake_text(monkeypatch, form):
    # Ruling 108786: bare wake text, typed or not, carries no token, so it is
    # not this delivery's literal and gets no Enter on a Claude Code pane.
    calls = _fake_tmux(monkeypatch, lands=False, suggestion=_coloured_wake(form, False))
    assert mesh.TmuxSink("some-cell").deliver(_standing(monkeypatch), [], 2) is None
    assert _keys(calls) == []


@COLOUR_FORMS
def test_standing_wake_nudges_its_own_token_once(monkeypatch, form):
    # The standing nudge needs the outstanding delivery's own token, matched
    # on the plain read: the colour it is drawn in does not matter.
    tok = f"{mesh._MUSE_WAKE_PROMPT} wake-k3f9x2"
    row = f"\x1b[0m❯\xa0\x1b[{form}m{tok}\x1b[0m"
    calls = _fake_tmux(monkeypatch, lands=False, suggestion=row, after_enter="❯")
    led = {"wake_token": tok}
    assert mesh.TmuxSink("some-cell").deliver(_standing(monkeypatch, led), [], 2) is True
    assert _keys(calls) == ["Enter"]
    assert "wake_token" not in led


# --- the styled read is one stream (validate #7147) -----------------------------
#
# tmux carries SGR state across rows. gpt-lc's counterexample: the rule row
# above the box ends in SGR 2 and the composer row adds no SGR, so the wake
# text is drawn faint, a suggestion. Read per row, it looked typed.

CARRIED = NAMED_RULE + "\x1b[2m"
WAKE_BARE_ROW = f"❯\xa0{mesh._MUSE_WAKE_PROMPT}"


def test_faint_carried_from_the_row_above_reads_clear(monkeypatch):
    assert _state(monkeypatch, WAKE_BARE_ROW, upper=CARRIED) == "clear"


def test_carried_faint_reset_at_the_row_reads_typed(monkeypatch):
    row = f"\x1b[22m❯\xa0{mesh._MUSE_WAKE_PROMPT}"
    assert _state(monkeypatch, row, upper=CARRIED) == "wake"


def test_faint_carried_across_a_blank_row_reads_clear(monkeypatch):
    plain, raw = _screens(WAKE_BARE_ROW)
    k = raw.index(NAMED_RULE)
    raw = raw[:k] + ["\x1b[2m"] + raw[k:]
    monkeypatch.setattr(mesh, "_capture_pane_lines", lambda target: plain)
    monkeypatch.setattr(mesh, "_capture_pane_ansi", lambda target: raw)
    assert mesh._composer_state("some-cell") == "clear"


def test_malformed_colour_above_leaves_the_state_unproven(monkeypatch):
    upper = NAMED_RULE + "\x1b[38;9;2m"
    assert _state(monkeypatch, WAKE_BARE_ROW, upper=upper) == "busy"
    row = f"\x1b[0m❯\xa0{mesh._MUSE_WAKE_PROMPT}"
    assert _state(monkeypatch, row, upper=upper) == "wake"


def test_carried_faint_trace_never_reaches_enter(monkeypatch):
    # #7147's two traces: the standing deliver sent [Enter]/True, and the
    # dropped-literal wake sent [literal, Enter]/False.
    calls = _fake_tmux(monkeypatch, lands=False, suggestion=WAKE_BARE_ROW, upper=CARRIED)
    assert mesh.TmuxSink("some-cell").deliver(_standing(monkeypatch), [], 2) is not True
    assert mesh._tmux_wake("some-cell") is False
    assert _enters(calls) == []


def test_stock_muse_keeps_the_fresh_nudge(monkeypatch):
    # Control: the same wake text in the stock muse-1017 composer keeps base
    # behaviour (one Enter, delivered). Only Claude Code panes lose the nudge.
    lines = (_FIX / "idle.txt").read_text(encoding="utf-8").splitlines()
    i = max(k for k, ln in enumerate(lines) if ln.strip() == "❯")
    lines[i] = f"❯ {mesh._MUSE_WAKE_PROMPT}"
    pane = "\n".join(lines)
    calls: list[list[str]] = []

    def fake_run(argv, **kw):
        calls.append(list(argv))
        out = pane if argv[1] == "capture-pane" else ""
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(mesh.subprocess, "run", fake_run)
    monkeypatch.setattr(mesh.time, "sleep", lambda _s: None)
    assert mesh.TmuxSink("muse-1017-sac").deliver(_State({}), [], 1) is True
    assert _keys(calls) == ["Enter"]


# --- the footer: Claude Code's permission-mode row anchors the box ------------
#
# Measured live 2026-11-29: once the background agents finished, the footer
# lost its ' · ← 2 agents · ↓ to manage' tail and read '⏵⏵ auto mode on · 2
# shells' (one separator). The two-separator status test then failed, the
# pane read as an unrecognised TUI, and the wake typed into the composer was
# never submitted.


@pytest.mark.parametrize("footer", [
    "  ⏵⏵ auto mode on · 2 shells",
    "  ⏵⏵ auto mode on",
    "  ⏵⏵ accept edits on (shift+tab to cycle)",
    "  ⏸ plan mode on (shift+tab to cycle)",
], ids=["measured", "bare", "accept-edits", "plan"])
def test_permission_mode_footer_keeps_the_pane_readable(monkeypatch, footer):
    raw = ["● Ran a shell command", NAMED_RULE, f"❯\xa0{mesh._MUSE_WAKE_PROMPT}",
           PURE_RULE, FOOTER[0], FOOTER[1], footer]
    assert mesh._bottom_tui(raw) == "muse"
    monkeypatch.setattr(mesh, "_capture_pane_lines", lambda target: raw)
    monkeypatch.setattr(mesh, "_capture_pane_ansi", lambda target: raw)
    assert mesh._composer_state("some-cell") == "wake"


@pytest.mark.parametrize("footer", [
    "  ⏵⏵",
    "  the auto mode on the server is off",
    "  ⏵⏵ Auto Mode On",
], ids=["glyph-only", "prose", "capitalised"])
def test_other_rows_under_a_box_do_not_make_it_a_composer(footer):
    raw = ["● Ran a shell command", NAMED_RULE, "❯ quoted", PURE_RULE, footer]
    assert mesh._bottom_tui(raw) is None


# --- fail closed on a failed capture (validate #7150, ruling 108813) -----------
#
# gpt-lc's fault injection at 7c31fc3: an rc=1 on the last plain capture
# before the fresh or standing nudge fell through to the stock nudge and sent
# [Enter]/True on a Claude Code pane with no token; a failed _tmux_wake
# classification read plus a dropped literal on a dim bare suggestion sent
# ['check mesh', Enter]/True. Ruling 108813: a failed or unreadable capture
# on a path that could send Enter defers — no Enter after it, never True, the
# wake owed and logged. One exception stands: a failed styled read after the
# plain read equalled this delivery's exact token (ruling 108797's trade).

# A stock muse pane, laid out as tests/fixtures/muse-1017/idle.txt: no
# permission-mode row, a one-line footer.
STOCK = {"upper": PURE_RULE, "lead": ["◆ pong"],
         "footer": ["  muse-spark-1.3-contributor · high · /tmp/muse-1017-ws · YOLO"]}
TOK = f"{mesh._MUSE_WAKE_PROMPT} wake-k3f9x2"
EMPTY_ROW = _row("")


def _fail_first(pred):
    """Fail only the first capture matching ``pred``."""
    hit: list[int] = []

    def fail(i, ansi, site):
        if not hit and pred(i, ansi, site):
            hit.append(i)
            return True
        return False
    return fail


def _deliver(monkeypatch, led, *, standing=False, expired=False,
             reanchor=False, **fake):
    calls = _fake_tmux(monkeypatch, **{"lands": False, **fake})
    if reanchor:
        monkeypatch.setattr(mesh, "_tmux_session_created",
                            lambda target: mesh.time.time() + 100)
    sink = mesh.TmuxSink("some-cell")

    def run():
        st = _standing(monkeypatch, led) if standing else _State(led)
        if expired:
            led["last_wake_injected_at"] = 1.0
        return sink.deliver(st, [], 2)
    return calls, run


def _direct(monkeypatch, **fake):
    calls = _fake_tmux(monkeypatch, **{"lands": False, **fake})
    return calls, lambda: mesh._tmux_wake("some-cell")


# name -> (builder, the unfaulted result)
SCENARIOS = {
    "fresh-inject-cc": (lambda mp: _deliver(
        mp, {}, lands=True, after_enter="❯"), True),
    "fresh-inject-dropped-on-dim-wake": (lambda mp: _deliver(
        mp, {}, suggestion=WAKE_SUGGESTION_ROW), False),
    "fresh-inject-stock": (lambda mp: _deliver(
        mp, {}, lands=True, suggestion=EMPTY_ROW, after_enter="❯",
        **STOCK), True),
    "fresh-token-nudge": (lambda mp: _deliver(
        mp, {"wake_token": TOK}, suggestion=_row(TOK), after_enter="❯"), True),
    "standing-token-nudge": (lambda mp: _deliver(
        mp, {"wake_token": TOK}, standing=True, suggestion=_row(TOK),
        after_enter="❯"), True),
    "fresh-bare-wake-cc": (lambda mp: _deliver(
        mp, {}, suggestion=WAKE_TYPED_ROW), None),
    "standing-bare-wake-cc": (lambda mp: _deliver(
        mp, {}, standing=True, suggestion=WAKE_TYPED_ROW), None),
    "fresh-bare-wake-stock": (lambda mp: _deliver(
        mp, {}, suggestion=WAKE_TYPED_ROW, after_enter="❯",
        **STOCK), True),
    "standing-bare-wake-stock": (lambda mp: _deliver(
        mp, {}, standing=True, suggestion=WAKE_TYPED_ROW, after_enter="❯",
        **STOCK), True),
    "standing-expired-reinject": (lambda mp: _deliver(
        mp, {}, standing=True, expired=True, lands=True, after_enter="❯"), True),
    "standing-reanchor-reinject": (lambda mp: _deliver(
        mp, {}, standing=True, reanchor=True, lands=True, after_enter="❯"), True),
    "tmux-wake-cc": (lambda mp: _direct(mp, lands=True, after_enter="❯"), True),
    "tmux-wake-dropped-on-dim-wake": (lambda mp: _direct(
        mp, suggestion=WAKE_SUGGESTION_ROW), False),
    "tmux-wake-stock": (lambda mp: _direct(
        mp, lands=True, suggestion=EMPTY_ROW, after_enter="❯",
        **STOCK), True),
}


def _exempt(c) -> bool:
    # Ruling 108797's trade: the veto's styled read runs only after the plain
    # read equalled this delivery's exact token; unreadable style never vetoes.
    return c["ansi"] and c["site"][0] in ("_cc_submit", "_token_nudge")


def _violation(calls, result):
    """Ruling 108813 on one faulted run: None, or what broke it."""
    failed = [c for c in calls.captures if c["failed"]]
    if not failed or _exempt(failed[0]):
        return None
    f = failed[0]
    after = [c for c in calls[f["pos"] + 1:]
             if c[1] == "send-keys" and c[-1] == "Enter"]
    if after or result is True:
        return (f"capture {f['i']} ({'-e' if f['ansi'] else 'plain'} from "
                f"{'<'.join(f['site'])}) failed: {len(after)} Enter after it, "
                f"result {result!r}")
    return None


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_every_failed_capture_fails_closed(monkeypatch, name):
    build, expected = SCENARIOS[name]
    calls, run = build(monkeypatch)
    assert run() is expected  # the scenario does what it says, unfaulted
    n = len(calls.captures)
    assert n
    bad = []
    for k in range(n):
        calls, run = build(monkeypatch)
        calls.pane["fail"] = lambda i, ansi, site, k=k: i == k
        v = _violation(calls, run())
        if v:
            bad.append(v)
    assert bad == []


@pytest.mark.parametrize("rc", [1, 0], ids=["rc1", "empty"])
@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_failed_runstate_reads_fail_closed(monkeypatch, name, rc):
    # Every run-state read fails (rc=1), or comes back empty (rc=0): no
    # Enter after the first one, never True.
    build, _ = SCENARIOS[name]
    calls, run = build(monkeypatch)
    calls.pane["fail"] = lambda i, ansi, site: site[0] == "_agent_running"
    calls.pane["fail_rc"] = rc
    assert _violation(calls, run()) is None


@pytest.mark.parametrize("path", ["fresh", "standing"])
def test_failed_last_capture_before_the_bare_nudge_defers(monkeypatch, path):
    # gpt-lc's #7150 injection 1. Claude Code pane, bare typed wake text, no
    # token: unfaulted, the nudge defers on the pane test. With the last
    # plain read before the nudge failed, 7c31fc3 skipped that test and sent
    # [Enter]/True.
    build = lambda mp: _deliver(mp, {}, standing=(path == "standing"),
                                suggestion=WAKE_TYPED_ROW)
    calls, run = build(monkeypatch)
    assert run() is None
    k = max(c["i"] for c in calls.captures
            if not c["ansi"] and c["site"][0] == "deliver")
    calls, run = build(monkeypatch)
    calls.pane["fail"] = lambda i, ansi, site: i == k
    assert run() is None
    assert _keys(calls) == []


def test_failed_classification_read_on_a_dim_bare_suggestion_types_nothing(monkeypatch):
    # gpt-lc's #7150 injection 2: the classification read fails, the literal
    # would drop, and the composer shows a dim bare 'check mesh'. 7c31fc3
    # typed the stock prompt, pressed Enter and read the suggestion as clear:
    # ['check mesh', Enter]/True.
    calls, run = _direct(monkeypatch, suggestion=WAKE_SUGGESTION_ROW)
    calls.pane["fail"] = lambda i, ansi, site: i == 0
    assert run() is False
    assert _keys(calls) == []


def test_failed_classification_read_through_deliver_leaves_no_state(monkeypatch):
    # The same injection through the sink: zero keys, not True, and the
    # ledger gains no outstanding flag, stamp or token.
    led: dict = {}
    calls, run = _deliver(monkeypatch, led, suggestion=WAKE_SUGGESTION_ROW)
    calls.pane["fail"] = _fail_first(lambda i, ansi, site: site[0] == "_tmux_wake")
    assert run() is False
    assert _keys(calls) == []
    for key in ("wake_outstanding", "last_wake_injected_at", "wake_token"):
        assert key not in led


def test_failed_styled_read_on_a_typed_stock_draft_types_nothing(monkeypatch):
    # A muse pane with no mode row and text in the composer: without the -e
    # read a dim suggestion cannot be told from a typed draft. Nothing typed.
    calls, run = _direct(monkeypatch, suggestion=_row("half a line"),
                         **STOCK)
    calls.pane["fail"] = lambda i, ansi, site: ansi and site[0] == "_tmux_wake"
    assert run() is False
    assert _keys(calls) == []


@pytest.mark.parametrize("site", ["_token_nudge", "_runstate_read"])
@pytest.mark.parametrize("path", ["fresh", "standing"])
def test_token_nudge_never_enters_after_a_failed_read(monkeypatch, path, site):
    # The ledger's own token sits alone in the composer; the token look or
    # the run-state read before the Enter fails. The wake defers: no Enter,
    # never True, and the token is kept. (A failed token look falls through
    # as at 7c31fc3; the delivery-wide gate blocks every later key.)
    led = {"wake_token": TOK}
    calls, run = _deliver(monkeypatch, led, standing=(path == "standing"),
                          suggestion=_row(TOK), after_enter="❯")
    calls.pane["fail"] = _fail_first(
        lambda i, ansi, s: not ansi and site in s)
    assert run() is None
    assert _keys(calls) == []
    assert led["wake_token"] == TOK


@pytest.mark.parametrize("token", [False, True], ids=["no-token", "token"])
@pytest.mark.parametrize("path", ["fresh", "standing"])
def test_dead_pane_stays_loud_with_or_without_a_token(monkeypatch, path, token):
    # Every capture fails. Both paths report the dead pane as a failure
    # (False + detail) whether or not the ledger holds a token, so the
    # dead-sink alarm still rings (as at 7c31fc3).
    led = {"wake_token": TOK} if token else {}
    calls, run = _deliver(monkeypatch, led, standing=(path == "standing"),
                          lands=True)
    calls.pane["fail"] = lambda i, ansi, site: True
    sink_result = run()
    assert sink_result is False
    assert _keys(calls) == []


@pytest.mark.parametrize("path", ["fresh", "standing"])
def test_failed_styled_reads_never_block_the_exact_token(monkeypatch, path):
    # Ruling 108797's trade, kept under 108813: every -e read fails (rc=1)
    # and the composer holds this delivery's exact token. The dim veto cannot
    # be proven, so it never vetoes, and the delivery-wide gate does not
    # count styled reads: exactly one Enter, True, the token spent.
    led = {"wake_token": TOK}
    calls, run = _deliver(monkeypatch, led, standing=(path == "standing"),
                          suggestion=_row(TOK), after_enter="❯")
    calls.pane["fail"] = lambda i, ansi, site: ansi
    assert run() is True
    assert _keys(calls) == ["Enter"]
    assert "wake_token" not in led


@pytest.mark.parametrize("rc", [1, 0, "timeout"], ids=["rc1", "empty", "timeout"])
@pytest.mark.parametrize("path", ["fresh", "standing"])
def test_failed_entry_probe_blocks_the_exact_token(monkeypatch, path, rc):
    # gpt-lc's shape, one read earlier: the delivery's first capture (the
    # rate-limit / grok probe) fails and every later read is fine, with the
    # exact token in the composer. A failed read anywhere in the delivery
    # means no key: no Enter, not True, the token kept, the reason logged.
    led = {"wake_token": TOK}
    calls, run = _deliver(monkeypatch, led, standing=(path == "standing"),
                          suggestion=_row(TOK), after_enter="❯")
    calls.pane["fail"] = lambda i, ansi, site: i == 0
    calls.pane["fail_rc"] = rc
    assert run() is not True
    assert _keys(calls) == []
    assert led["wake_token"] == TOK


def _none_from(monkeypatch, calls, caller, skip=0):
    """Patch _capture_pane_lines itself (not tmux): reads made from
    ``caller`` return None after the first ``skip`` of them, each marked in
    ``calls``. The real helper never runs for them, so only the value
    checks at the read before a key can stop the key."""
    real = mesh._capture_pane_lines
    seen = {"n": 0}

    def patched(target):
        if sys._getframe(1).f_code.co_name == caller:
            seen["n"] += 1
            if seen["n"] > skip:
                calls.append(["fn", "none"])
                return None
        return real(target)
    monkeypatch.setattr(mesh, "_capture_pane_lines", patched)


@pytest.mark.parametrize("caller,skip", [("_agent_running", 0),
                                         ("_token_nudge", 0),
                                         ("deliver", 1)],
                         ids=["run-state", "token-look", "nudge-look"])
@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_unreadable_value_at_the_read_before_a_key_fails_closed(
        monkeypatch, name, caller, skip):
    # The same rule when the None comes from _capture_pane_lines itself
    # rather than from tmux: no key after it, never True. (The delivery's
    # first read, the entry probe, is skipped: a None there from a patched
    # helper is the placeholder other suites use for an absent pane.)
    build, _ = SCENARIOS[name]
    calls, run = build(monkeypatch)
    _none_from(monkeypatch, calls, caller, skip)
    result = run()
    marks = [i for i, c in enumerate(calls) if c == ["fn", "none"]]
    if marks:
        assert not [c for c in calls[marks[0]:] if c[1] == "send-keys"]
        assert result is not True


_FIXTURE_PANES = sorted(
    str(p.relative_to(_FIXTURES)).replace("\\", "/")
    for p in _FIXTURES.rglob("*.txt"))


def _wake_chain():
    f, names = sys._getframe(2), []
    while f is not None and len(names) < 12:
        names.append(f.f_code.co_name)
        f = f.f_back
    return names


@pytest.mark.parametrize("mode", ["rc1", "empty", "timeout"])
@pytest.mark.parametrize("name", _FIXTURE_PANES)
def test_every_failed_capture_on_every_pane_fixture_fails_closed(monkeypatch, name, mode):
    # Ruling 108813 on every pane kind (stock muse, Claude Code, grok,
    # opencode, copilot, cursor): a direct _tmux_wake on each fixture, with
    # capture k failed, for every k. No key after the failed read, never
    # True. Exempt: the dim veto's styled read in _cc_submit, reached only
    # after an exact-token match (ruling 108797's trade).
    pane = (_FIXTURES / name).read_text(encoding="utf-8", errors="replace")
    monkeypatch.setattr(mesh.time, "sleep", lambda _s: None)
    monkeypatch.setattr(mesh, "_WAKE_TOKENS", {})

    def wake(fail_k):
        calls, n = [], [0]

        def fake_run(argv, **kw):
            if argv[1] == "capture-pane":
                k = n[0]
                n[0] += 1
                calls.append(["capture", k, "-e" in argv, _wake_chain()])
                if k == fail_k:
                    if mode == "timeout":
                        raise subprocess.TimeoutExpired(argv, 5)
                    return subprocess.CompletedProcess(
                        argv, 1 if mode == "rc1" else 0, stdout="", stderr="")
                return subprocess.CompletedProcess(argv, 0, stdout=pane, stderr="")
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        monkeypatch.setattr(mesh.subprocess, "run", fake_run)
        return mesh._tmux_wake("probe-cell"), calls, n[0]

    _, _, captures = wake(None)
    assert captures
    for k in range(captures):
        result, calls, _ = wake(k)
        at = next(i for i, c in enumerate(calls) if c[:2] == ["capture", k])
        if calls[at][2] and "_cc_submit" in calls[at][3]:
            continue
        after = [c[-1] for c in calls[at + 1:]
                 if c[0] != "capture" and c[1] == "send-keys"]
        assert after == [] and result is not True, (k, calls[at][3][:3], result, after)
