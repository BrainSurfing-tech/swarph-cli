from datetime import datetime, timezone

import pytest

from swarph_cli.commands import dev_bibliography as bib


@pytest.mark.parametrize("matched_field", ["title", "body", "targets"])
def test_relevant_history_beats_newer_rows_before_cap(matched_field, monkeypatch):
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
