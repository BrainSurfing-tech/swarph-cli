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

The gate now re-reads the composer row with ``-e`` only when the plain read
says busy. It reads clear only when every visible character after the marker
is dim and the text matches the plain read. Anything else stays busy.
"""
from __future__ import annotations

import pytest

from swarph_cli.commands import mesh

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


def test_empty_and_wake_composers_never_need_the_ansi_read(monkeypatch):
    def boom(target):
        raise AssertionError("the -e read runs only for a busy plain read")
    plain, _ = _screens("❯")
    monkeypatch.setattr(mesh, "_capture_pane_lines", lambda target: plain)
    monkeypatch.setattr(mesh, "_capture_pane_ansi", boom)
    assert mesh._composer_state("some-cell") == "clear"
    plain, _ = _screens(f"❯ {mesh._MUSE_WAKE_PROMPT}")
    monkeypatch.setattr(mesh, "_capture_pane_lines", lambda target: plain)
    assert mesh._composer_state("some-cell") == "wake"


def test_dim_text_above_the_box_is_not_the_composer(monkeypatch):
    # A dim transcript row is not the composer; only the boxed row counts.
    plain, raw = _screens("\x1b[0m❯\xa0half-typed note\x1b[0m")
    raw = ["\x1b[2m❯ an old dim echo\x1b[0m"] + raw
    plain = [_plain(r) for r in raw]
    monkeypatch.setattr(mesh, "_capture_pane_lines", lambda target: plain)
    monkeypatch.setattr(mesh, "_capture_pane_ansi", lambda target: raw)
    assert mesh._composer_state("some-cell") == "busy"
