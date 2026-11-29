"""The tmux politeness gate reads a NAMED Claude Code session's composer (2026-11-29).

Claude Code draws its composer as a ``❯`` row between two ``─`` rules, with the
status footer under the lower rule. The muse reader (``_is_muse_composer_row``)
reads that box. But a named session writes its name into the UPPER rule
(``──── <name> ─``). ``_is_muse_rule`` accepted only a pure run of ``─``, so a
named session's box was not recognised. The gate then fell back to the
generic last-marker rule, which has no ``❯`` marker, and picked the last
``› Message from @agent`` transcript row. It read the composer as busy, or
as None when there was no such row. Either way every tmux wake was deferred
("composer holds human text"), and the cell never woke.

The rows below follow a live capture of a named Claude Code session on Windows
(psmux), with names and numbers made generic.
"""
from __future__ import annotations

import pytest

from swarph_cli.commands import mesh

PURE_RULE = "─" * 100
NAMED_RULE = "─" * 85 + " some-cell ─"

FOOTER = [
    "  Model 1M high │ ctx ██░░░░░░░░ 22% │ repo on some-branch",
    "  some-cell │ mesh ● │ chan stalled",
    "  ⏵⏵ auto mode on · 2 shells · esc to interrupt · ← 2 agents · ↓ to manage",
]


def _pane(composer: str, *, upper: str = NAMED_RULE, agent_row: bool = True) -> list[str]:
    history = ["❯ an earlier prompt from the operator", "● Ran a shell command"]
    if agent_row:
        history.append("› Message from @general-purpose (ctrl+o to expand)")
    history.append("· Wrangling… (3m 24s · ↓ 4.9k tokens)")
    return history + [upper, composer, PURE_RULE] + FOOTER


def _state(monkeypatch, lines):
    monkeypatch.setattr(mesh, "_capture_pane_lines", lambda target: lines)
    # The styled re-read (prompt-suggestion check) sees the same, undimmed rows.
    monkeypatch.setattr(mesh, "_capture_pane_ansi", lambda target: lines)
    return mesh._composer_state("some-cell")


@pytest.mark.parametrize("upper", [NAMED_RULE, PURE_RULE], ids=["named", "unnamed"])
@pytest.mark.parametrize("agent_row", [True, False], ids=["agent-row", "no-agent-row"])
def test_empty_claude_code_composer_reads_clear(monkeypatch, upper, agent_row):
    # Before the fix the named session read "busy" with the agent row (that row
    # was taken for the composer) and None without it.
    assert _state(monkeypatch, _pane("❯", upper=upper, agent_row=agent_row)) == "clear"


@pytest.mark.parametrize("upper", [NAMED_RULE, PURE_RULE], ids=["named", "unnamed"])
def test_unsubmitted_wake_reads_wake(monkeypatch, upper):
    assert _state(monkeypatch, _pane(f"❯ {mesh._MUSE_WAKE_PROMPT}", upper=upper)) == "wake"


@pytest.mark.parametrize("upper", [NAMED_RULE, PURE_RULE], ids=["named", "unnamed"])
def test_human_text_reads_busy(monkeypatch, upper):
    assert _state(monkeypatch, _pane("❯ half-typed note to the cell", upper=upper)) == "busy"


def test_named_pane_is_the_muse_box(monkeypatch):
    lines = _pane("❯")
    assert mesh._bottom_tui(lines) == "muse"
    assert mesh._is_muse_rule(NAMED_RULE) and mesh._is_muse_rule(PURE_RULE)


@pytest.mark.parametrize("row", [
    "─" * 6 + " x ─",            # too short a run before the label
    "─" * 40 + " label",          # does not close with a rule
    "── text ── more text ──",    # prose with dashes, not a rule
    "─" * 40 + "  ─",             # empty label
    "",
])
def test_rule_label_shape_is_strict(row):
    assert not mesh._is_muse_rule(row)


def test_transcript_box_without_status_footer_is_not_a_composer(monkeypatch):
    # A quoted box with a label in its upper rule but no status rows under it
    # stays history: the composer still needs the footer.
    lines = ["● output", NAMED_RULE, "❯ quoted", PURE_RULE, "● more output", "plain line"]
    assert mesh._bottom_tui(lines) is None
