import json
from datetime import datetime, timezone

import pytest

from swarph_cli.commands import dev_bibliography as bib


@pytest.mark.parametrize("matched_field", ["title", "body", "targets"])
def test_relevant_history_beats_newer_rows_before_cap(matched_field, monkeypatch, tmp_path):
    monkeypatch.setenv("SWARPH_TIMELINE_DIR", str(tmp_path))
    (tmp_path / "CLIENT-DATA").write_text("word: acme\n")

    def day(n):
        return datetime(2026, 11, n, tzinfo=timezone.utc)

    card = {"id": 7, "thread_uuid": "own", "project_id": 1, "created_at": day(12).isoformat(),
            "body_version": 7, "title": "", "body": "", "stage": "done",
            "stage_history": [{"stage": "done", "at": day(18).isoformat()}]}
    if matched_field != "targets":
        card[matched_field] = "wheel_manifest"
    targets = ["wheel_manifest"] if matched_field == "targets" else []
    monkeypatch.setattr(bib, "ROW_LIMIT", 1)
    monkeypatch.setattr(bib.timeline, "load_entries", lambda _: [
        bib.timeline.Entry(day(17), "bot", "newer unrelated note", ["new"]),
        bib.timeline.Entry(day(3), "bot", "wheel_manifest inspected", ["older"]),
    ])
    cards = [{"id": 8, "project_id": 1, "title": "new unrelated", "created_at": day(17).isoformat()},
             {"id": 9, "project_id": 1, "title": "past study", "body": "wheel_manifest inspected",
              "created_at": day(3).isoformat()},
             {"id": 10, "project_id": 2, "title": "wheel_manifest private"}]

    def read(path):
        return {"/thread": {"messages": []}, "/board/cards": {"cards": cards}}[path]

    result = bib.collect(card, read, "/thread", targets=targets, post_safe=True)
    sections = {s["name"]: s for s in result["sections"]}
    assert result["version"] == 7  # version is the committed body, not the number of posts
    assert [r["key"] for r in sections["timeline"]["entries"]] == ["tl:2026-11-03/older"]
    assert [r["key"] for r in sections["board"]["entries"]] == ["card:#9"]
    assert "private" not in str(result) and "withheld_count" not in sections["board"]
    automatic = bib.collect(card, read, "/thread", targets=targets, post_safe=True, automatic=True)
    history = next(s for s in automatic["sections"] if s["name"] == "timeline")
    assert history["entries"] == sections["timeline"]["entries"]
    assert history["omitted_count"] == 0  # unrelated in-window highlights never auto-publish


def test_only_card_thread_metadata_even_when_other_thread_mentions_card(monkeypatch):
    monkeypatch.setattr(bib.timeline, "load_entries", lambda _: [])
    card = {"id": 7, "thread_uuid": "T", "created_at": "2026-11-01T10:00:00Z",
            "stage": "done", "stage_history": [{"stage": "done", "at": "2026-11-02T00:00:00Z"}]}
    row = {"id": 18, "from_node": "peer", "kind": "fyi", "thread_id": "T",
           "created_at": "2026-11-01T12:05:00Z", "content": "do not reproduce me"}
    other = dict(row, thread_id="other", id=19,
                 annotations={"cards": [{"status": "resolved", "token": "#7"}]})

    def read(path):
        return {"/board/cards/7/thread": {"messages": [row, other]},
                "/board/cards": {"cards": []}}[path]

    result = bib.collect(card, read, "/board/cards/7/thread", post_safe=True)
    thread = next(s for s in result["sections"] if s["name"] == "thread")
    assert [r["key"] for r in thread["entries"]] == ["dm:18"]
    assert "do not reproduce me" not in str(result)


def test_unavailable_is_a_single_line_not_a_section():
    raw = {"version": 1, "sections": [{"name": "semantic", "as_of": "now",
                                        "unavailable": "missing", "entries": []}]}
    lines = bib.render("extract", raw).splitlines()
    assert "semantic" in lines[-1] and "unavailable: missing" in lines[-1]
    assert not any(line.startswith("## semantic") for line in lines)


def test_unavailable_code_index_preserves_as_of_on_its_status_line():
    from swarph_cli.commands.dev_extract import render

    lines = render({"index": {"status": "unavailable: not indexed"}},
                   as_of="2026-12-07", citations=True).splitlines()
    assert [line for line in lines if "not indexed" in line or "codegraph as of" in line] == [
        "index unavailable: not indexed (codegraph as of 2026-12-07, check time)"]


def test_legacy_heading_check_handles_missing_editions_and_refuses_incomplete_history():
    rows = [{"content": "# bibliography v4\nprior edition"}, {"content": "not bibliography v5"}]
    def read(_):
        return {"messages": rows}

    assert bib.has_edition(read, "/thread", 4)
    assert not bib.has_edition(read, "/thread", 6)
    rows.extend({"content": ""} for _ in range(bib.HISTORY_LIMIT))
    with pytest.raises(bib.Unavailable):
        bib.has_edition(read, "/thread", 4)


# ── #2094: no client data in a bibliography (every name here is invented) ──

def collect(monkeypatch, folder, rules, *entries, memories=(), post_safe=True):
    """Timeline and semantic sections; every timeline entry matches the card's title."""
    monkeypatch.setenv("SWARPH_TIMELINE", str(folder / "TIMELINE.md"))
    (folder / "TIMELINE.md").write_text("".join(
        f"- 2026-11-03T10:{i:02d}Z · **{cell}** · budget {text}\n"
        for i, (cell, text) in enumerate(entries)), encoding="utf-8")
    if isinstance(rules, bytes):
        (folder / "CLIENT-DATA").write_bytes(rules)
    elif rules is not None:
        (folder / "CLIENT-DATA").write_text(rules, encoding="utf-8")
    monkeypatch.setattr(bib, "_memory_results", lambda query: memories)
    card = {"id": 7, "title": "budget", "created_at": "2026-11-01T10:00:00Z", "body_version": 1}
    result = bib.collect(card, lambda path: {"messages": [], "cards": []}, "/thread",
                         post_safe=post_safe)
    return result, {s["name"]: s for s in result["sections"]}


@pytest.mark.parametrize("post_safe", [True, False], ids=["post", "screen"])
@pytest.mark.parametrize(("rule", "cell", "text"), [
    ("name: project_acme*", "bot", "figures → [[project_acme_q4]]"),
    ("name: project_acme*", "bot", "figures → [[plain]] [[project_acme_q4]]"),
    ("name: Project_acme*", "bot", "figures → [[project_ACME_q4]]"),
    ("name: project_acme_q4.md", "bot", "figures → [notes](memory/project_acme_q4.md)"),
    ("tag: rollout-data", "bot", "figures #Rollout-Data"),
    ("tag: Rollout-data", "bot", "[rollout-data] figures"),
    ("tag: rollout-data", "bot", "[q4, rollout-data] figures"),
    ("word: acme", "bot", "figures for ACME, final"),
    ("word: Acme", "bot", "figures for acme's launch"),
    ("word: acme", "bot", "acme-something figures"),
    ("word: acme", "bot", "figures in old_acme_new"),
    ("word: acme", "bot", "figures at q4/acme.example"),
    ("word: acme-labs", "bot", "figures for Acme Labs"),
    ("word: soci\u00e9t\u00e9", "bot", "figures for Socie\u0301te\u0301"),
    ("word: acme", "acme-bot", "figures"),
])
def test_client_entry_is_counted_and_never_named(monkeypatch, tmp_path, post_safe, rule, cell, text):
    result, sections = collect(monkeypatch, tmp_path, f"# list\n\n{rule}  # note\n",
                               (cell, text), ("bot", "harmless"), post_safe=post_safe)
    assert [e["description"] for e in sections["timeline"]["entries"]] == ["budget harmless"]
    assert sections["timeline"]["withheld_count"] == 1
    body = bib.render("extract", result)
    assert "timeline: 1 entry with client data withheld" in body.splitlines()
    for shown in (body.lower(), json.dumps(result).lower()):
        assert not any(word in shown for word in ("acme", "rollout", "figures", "soci"))


@pytest.mark.parametrize(("rule", "text"), [
    ("word: acme", "acmeology"),
    ("word: acme", "pacme"),
    ("word: acme", "acme2"),
    ("tag: rollout", "rollout done → [[rollout]]"),
    ("tag: rollout", "#rollouts"),
    ("name: project_acme*", "project_acme_q4 in prose → [[my_project_acme]]"),
])
def test_entry_that_only_resembles_a_rule_stays(monkeypatch, tmp_path, rule, text):
    _, sections = collect(monkeypatch, tmp_path, rule, ("bot", text))
    assert [e["description"] for e in sections["timeline"]["entries"]] == [f"budget {text}"]
    assert "withheld_count" not in sections["timeline"]


def test_client_entries_take_no_place_and_no_other_count(monkeypatch, tmp_path):
    monkeypatch.setattr(bib, "ROW_LIMIT", 1)
    result, sections = collect(monkeypatch, tmp_path, "word: acme", ("bot", "harmless"),
                               *[("bot", "acme budget → [[same]]")] * 3)
    timeline = sections["timeline"]
    assert [e["description"] for e in timeline["entries"]] == ["budget harmless"]
    assert (timeline["merged_count"], timeline["omitted_count"], timeline["withheld_count"]) == (0, 0, 3)
    assert "timeline: 3 entries with client data withheld" in bib.render("extract", result)


@pytest.mark.parametrize(("rule", "memory"), [
    ("name: project_acme*", {"slug": "wiki/project_acme_q4"}),
    ("name: project_acme*", {"slug": "plan", "description": "see [[project_acme_q4]]"}),
    ("tag: rollout-data", {"slug": "plan", "tags": ["q4", "Rollout-Data"]}),
    ("word: acme", {"slug": "plan", "title": "Acme", "description": "figures"}),
    ("word: acme", {"slug": "plan", "title": "figures", "chunk_text": "for ACME"}),
])
def test_client_memory_is_counted_and_never_named(monkeypatch, tmp_path, rule, memory):
    result, sections = collect(monkeypatch, tmp_path, rule,
                               memories=[memory, {"slug": "open", "title": "harmless"}])
    assert sections["semantic"]["entries"] == [{"key": "mem:open", "description": "harmless"}]
    assert sections["semantic"]["withheld_count"] == 1
    assert "semantic: 1 entry with client data withheld" in bib.render("extract", result)
    assert not any(word in str(result).lower() for word in ("acme", "rollout", "figures", "plan"))


@pytest.mark.parametrize(("rules", "reason"), [
    (None, "CLIENT-DATA file is missing"),
    ("folder", "CLIENT-DATA file is unreadable"),
    (b"word: acme\n\xff\n", "CLIENT-DATA file is unreadable"),
    ("", "CLIENT-DATA file has no rule"),
    ("# word: acme\n\n", "CLIENT-DATA file has no rule"),
    ("word: acme\nwrod: beta\n", "CLIENT-DATA line 2 is not understood"),
    ("acme", "CLIENT-DATA line 1 is not understood"),
    ("word:", "CLIENT-DATA line 1 is not understood"),
    ("word: acme beta", "CLIENT-DATA line 1 is not understood"),
    ("word: acme*", "CLIENT-DATA line 1 is not understood"),
    ("tag: #rollout", "CLIENT-DATA line 1 is not understood"),
    ("name: [[project_acme]]", "CLIENT-DATA line 1 is not understood"),
])
def test_nothing_is_posted_without_complete_rules(monkeypatch, tmp_path, rules, reason):
    missing = rules is None
    if rules == "folder":
        (tmp_path / "CLIENT-DATA").mkdir()
        rules = None
    for post_safe in (True, False):
        result, sections = collect(monkeypatch, tmp_path, rules, ("bot", "harmless"),
                                   memories=[{"slug": "open", "title": "harmless"}], post_safe=post_safe)
        for name in ("timeline", "semantic"):
            section = sections[name]
            if missing and not post_safe:  # the one case that changes nothing
                assert "unavailable" not in section and len(section["entries"]) == 1
            else:
                assert section["unavailable"] == reason and not section["entries"]
                assert f"unavailable: {reason}" in bib.render("extract", result)
        assert not any(word in str(result) for word in ("acme", "beta", "rollout"))
