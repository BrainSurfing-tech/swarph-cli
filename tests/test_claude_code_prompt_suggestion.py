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
"""
from __future__ import annotations

import subprocess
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


def _screens(composer_raw: str, *, upper: str = NAMED_RULE):
    raw = ["● Ran a shell command", "› Message from @general-purpose (ctrl+o to expand)",
           upper, composer_raw, PURE_RULE] + FOOTER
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


def _fake_tmux(monkeypatch, *, lands: bool, suggestion: str = SUGGESTION_ROW,
               enter_submits: bool = True):
    calls: list[list[str]] = []
    typed: list[str] = []

    def screen():
        row = f"\x1b[0m❯\xa0{typed[-1]}\x1b[0m" if typed else suggestion
        return _screens(row)[1]

    def fake_run(argv, **kw):
        calls.append(list(argv))
        if argv[1] == "capture-pane":
            raw = screen()
            out = raw if "-e" in argv else [_plain(r) for r in raw]
            return subprocess.CompletedProcess(argv, 0, stdout="\n".join(out), stderr="")
        if argv[1] == "send-keys":
            if "-l" in argv:
                if lands:
                    typed.append(argv[-1])
            elif argv[-1] == "Enter" and enter_submits:
                typed.clear()
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(mesh.subprocess, "run", fake_run)
    monkeypatch.setattr(mesh.time, "sleep", lambda _s: None)
    return calls


def _enters(calls):
    return [c for c in calls if c[1] == "send-keys" and c[-1] == "Enter"]


def _keys(calls):
    return [c[-1] for c in calls if c[1] == "send-keys"]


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
    assert _keys(calls) == [mesh._MUSE_WAKE_PROMPT, "Enter"]


def test_enter_that_does_not_submit_is_not_repeated(monkeypatch):
    # At most one Enter per delivery on a Claude Code pane: the wake stays owed.
    calls = _fake_tmux(monkeypatch, lands=True, enter_submits=False)
    assert mesh._tmux_wake("some-cell") is False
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


def test_deliver_dim_wake_suggestion_with_a_landed_literal(monkeypatch):
    calls = _fake_tmux(monkeypatch, lands=True, suggestion=WAKE_SUGGESTION_ROW)
    assert mesh.TmuxSink("some-cell").deliver(_State({}), [], 1) is True
    assert _keys(calls) == [mesh._MUSE_WAKE_PROMPT, "Enter"]


def test_deliver_sends_no_enter_on_wake_text_it_never_sent(monkeypatch):
    # Typed wake text in a Claude Code composer, fresh ledger: no literal was
    # sent, so no Enter and no delivery. The wake stays owed.
    calls = _fake_tmux(monkeypatch, lands=False, suggestion=WAKE_TYPED_ROW)
    sink = mesh.TmuxSink("some-cell")
    assert sink.deliver(_State({}), [], 1) is None
    assert _keys(calls) == []
    assert "no Enter without a sent literal" in sink.deferred_reason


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


def _standing(monkeypatch):
    from swarph_cli.commands import watchdog
    monkeypatch.setattr(watchdog, "_gateway_unread_count", lambda *a, **k: 1)
    return _State({"wake_outstanding": True,
                   "last_wake_injected_at": mesh.time.time()})


@COLOUR_FORMS
def test_standing_wake_withholds_enter_on_a_faint_suggestion(monkeypatch, form):
    # The #7144 trace: a standing wake (this ledger sent the literal earlier)
    # must not nudge Enter onto a dim suggestion equal to the wake prompt.
    calls = _fake_tmux(monkeypatch, lands=False, suggestion=_coloured_wake(form, True))
    mesh.TmuxSink("some-cell").deliver(_standing(monkeypatch), [], 2)
    assert _enters(calls) == []


@COLOUR_FORMS
def test_standing_wake_nudges_proven_typed_wake_text_once(monkeypatch, form):
    # Ruling 108758 kept the standing nudge for text this ledger's literal
    # left; coloured but not faint is typed, so it gets exactly one Enter.
    calls = _fake_tmux(monkeypatch, lands=False, suggestion=_coloured_wake(form, False))
    assert mesh.TmuxSink("some-cell").deliver(_standing(monkeypatch), [], 2) is True
    assert _keys(calls) == ["Enter"]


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
