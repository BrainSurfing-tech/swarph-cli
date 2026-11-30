"""Deterministic pair discovery and human decisions on synthetic notes."""
import hashlib

import pytest

from swarph_cli.dreaming.hipposeek_pairs import discover
from swarph_cli.dreaming.store import Refused


def pairs(notes, origins=None):
    manifest = {"files": {
        name: {"sha256": hashlib.sha256(body.encode()).hexdigest()}
        for name, body in notes.items()
    }}
    return discover(notes, manifest, origins or {})


def test_duplicate_ignores_frontmatter_and_preserves_known_origin():
    notes = {"z.md": "---\norigin: anonymized\n---\n# Runbook\nUse the approved update.\n",
             "a.md": "# Runbook\n\nUse   the approved update.\n", "b.md": "Unrelated."}
    pair, = pairs(notes, {"z.md": "cell-z"})
    assert pair["files"] == ["a.md", "z.md"]
    assert pair["kind"] == "duplicate"
    assert pair["origins"] == {"a.md": "unknown", "z.md": "cell-z"}
    assert pair["route_to"] == ["cell-z"]
    assert pairs(dict(reversed(list(notes.items()))), {"z.md": "another"})[0]["id"] == pair["id"]


def test_only_one_asserted_amount_differs_in_same_scope():
    notes = {
        "a.md": "# Quarterly data\n\nFY2026 global inventory was 49B units.",
        "b.md": "# Quarterly data\n\nFY2026 global inventory was 52B units.",
        "year.md": "# Quarterly data\n\nFY2027 global inventory was 49B units.",
        "year_plain.md": "# Quarterly data\n\nIn 2027, global inventory was 49B units.",
        "a_plain.md": "# Quarterly data\n\nIn 2026, global inventory was 49B units.",
        "region.md": "# Quarterly data\n\nFY2026 European inventory was 49B units.",
        "unit.md": "# Quarterly data\n\nFY2026 global inventory was 52B dollars.",
        "scope.md": "# Forecast\n\nFY2026 global inventory was 49B units.",
        "multi.md": "# Quarterly data\n\nFY2026 global inventory was 52M units.",
        "question-a.md": "Was there 49B inventory?",
        "question-b.md": "Was there 52B inventory?",
        "code-a.md": "```\nCapacity was 49B.\n```",
        "code-b.md": "```\nCapacity was 52B.\n```",
        "indent-a.md": "    Storage was 49B.\n",
        "indent-b.md": "    Storage was 52B.\n",
        "week-a.md": "Week 1 inventory was 49B units.",
        "week-b.md": "Week 2 inventory was 49B units.",
        "option-a.md": "The size could be 49B or 52B.",
        "option-b.md": "The size could be 53B or 52B.",
        "numbering-a.md": "1. Open the runbook.",
        "numbering-b.md": "2. Open the runbook.",
    }
    pair, = pairs(notes, {"a.md": "cell-a", "b.md": "cell-b"})
    assert pair["files"] == ["a.md", "b.md"]
    assert pair["kind"] == "contradiction"
    assert pair["route_to"] == ["cell-a", "cell-b"]


def test_ledger_keeps_stale_proposals_and_remembers_exact_decisions():
    from swarph_cli.dreaming.hipposeek_pairs import update_ledger

    notes = {"a.md": "Inventory was 49B.", "b.md": "Inventory was 52B."}
    old, = pairs(notes)
    ledger, new, backlog = update_ledger({}, [old], {}, "2026-01-01")
    assert [entry["status"] for entry in new] == ["proposed"]
    assert new == backlog
    ledger, new, backlog = update_ledger(ledger, [old], {}, "2026-01-02")
    assert new == []
    assert backlog[0]["first_seen"] == "2026-01-01"
    notes["b.md"] = "Inventory was 53B."
    changed, = pairs(notes)
    ledger, new, backlog = update_ledger(ledger, [changed], {}, "2026-01-03")
    assert [entry["id"] for entry in new] == [changed["id"]]
    assert [(entry["id"], entry["current"]) for entry in backlog] == [
        (old["id"], False), (changed["id"], True),
    ]
    decisions = {old["id"]: "rejected", changed["id"]: "accepted"}
    ledger, new, backlog = update_ledger(ledger, [changed], decisions, "2026-01-04")
    assert new == backlog == []
    assert {entry["id"]: entry["status"] for entry in ledger.values()} == decisions
    _, new, backlog = update_ledger(ledger, [old], {}, "2026-01-05")
    assert new == backlog == []
    notes["a.md"] = "Inventory was 50B."
    _, new, _ = update_ledger(ledger, pairs(notes), {}, "2026-01-06")
    assert len(new) == 1
    assert new[0]["id"] not in decisions


def test_ledger_refuses_unknown_ids_invalid_decisions_and_reversals():
    from swarph_cli.dreaming.hipposeek_pairs import update_ledger

    candidates = pairs({"a.md": "Inventory was 49B.", "b.md": "Inventory was 52B."})
    pair_id = candidates[0]["id"]
    with pytest.raises(Refused):
        update_ledger({}, candidates, {pair_id: "accepted"}, "2026-01-01")
    ledger, _, _ = update_ledger({}, candidates, {}, "2026-01-01")
    with pytest.raises(Refused):
        update_ledger(ledger, candidates, {pair_id: "proposed"}, "2026-01-02")
    accepted, _, _ = update_ledger(ledger, candidates, {pair_id: "accepted"}, "2026-01-02")
    with pytest.raises(Refused):
        update_ledger(accepted, candidates, {pair_id: "rejected"}, "2026-01-03")
    assert ledger[pair_id]["status"] == "proposed"
