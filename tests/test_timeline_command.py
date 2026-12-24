import datetime as dt
from swarph_cli.commands import timeline

SAMPLE = (
    "# swarph timeline\n"
    "- 2026-07-10T21:02Z · **lab-ovh** · built tunnel-watch · → [[feedback_x]]\n"
    "- 2026-07-13T04:24Z · **lab-ovh** · credential isolation note [[reference_swairm_repo]]\n"
    "- 2026-07-15T08:51Z · **gridiron** · reaper operational · → [[feedback_y]]\n"
)


def _write(tmp_path):
    p = tmp_path / "TIMELINE.md"
    p.write_text(SAMPLE, encoding="utf-8")
    return str(p)


def test_load_entries_parses_ts_cell_links(tmp_path):
    entries = timeline.load_entries(_write(tmp_path))
    assert len(entries) == 3
    e = entries[0]
    assert e.ts == dt.datetime(2026, 7, 10, 21, 2, tzinfo=dt.timezone.utc)
    assert e.cell == "lab-ovh"
    assert e.links == ["feedback_x"]
    # inline [[link]] (not just the → pointer) is captured
    assert entries[1].links == ["reference_swairm_repo"]


def test_range_since_around(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SWARPH_TIMELINE", _write(tmp_path))
    assert timeline.run_timeline(["range", "2026-07-12", "2026-07-14"]) == 0
    out = capsys.readouterr().out
    assert "2026-07-13T04:24Z" in out and "2026-07-10" not in out and "2026-07-15" not in out
    assert timeline.run_timeline(["since", "2026-07-14"]) == 0
    assert "2026-07-15T08:51Z" in capsys.readouterr().out
    assert timeline.run_timeline(["around", "2026-07-13", "--window", "1d"]) == 0
    around = capsys.readouterr().out
    assert "2026-07-13T04:24Z" in around and "2026-07-15" not in around


def test_missing_file_is_fail_safe(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SWARPH_TIMELINE", str(tmp_path / "nope.md"))
    rc = timeline.run_timeline(["since", "2026-07-01"])
    assert rc == 1                       # non-zero, not a traceback
    assert "timeline" in capsys.readouterr().err.lower()


def test_range_full_iso_end_is_exact_bound_no_eod(tmp_path, monkeypatch, capsys):
    # entry exactly at the full-ISO end must be included; one minute later excluded.
    sample = (
        "# swarph timeline\n"
        "- 2026-07-12T00:00Z · **lab-ovh** · start of window\n"
        "- 2026-07-14T10:00Z · **lab-ovh** · exactly at end · [[a]]\n"
        "- 2026-07-14T10:01Z · **lab-ovh** · one minute past end · [[b]]\n"
    )
    p = tmp_path / "TIMELINE.md"
    p.write_text(sample, encoding="utf-8")
    monkeypatch.setenv("SWARPH_TIMELINE", str(p))
    assert timeline.run_timeline(["range", "2026-07-12", "2026-07-14T10:00Z"]) == 0
    out = capsys.readouterr().out
    assert "2026-07-14T10:00Z" in out
    assert "2026-07-14T10:01Z" not in out


def test_range_bare_date_end_still_gets_end_of_day(tmp_path, monkeypatch, capsys):
    # bare-date end must still include an entry late on that day (unchanged behavior).
    monkeypatch.setenv("SWARPH_TIMELINE", _write(tmp_path))
    assert timeline.run_timeline(["range", "2026-07-14", "2026-07-15"]) == 0
    out = capsys.readouterr().out
    assert "2026-07-15T08:51Z" in out


def test_around_full_iso_zero_window_is_exact_center(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SWARPH_TIMELINE", _write(tmp_path))
    assert timeline.run_timeline(["around", "2026-07-13T04:24Z", "--window", "0h"]) == 0
    out = capsys.readouterr().out
    assert "2026-07-13T04:24Z" in out
    assert "2026-07-15T08:51Z" not in out
    assert "2026-07-10T21:02Z" not in out


def test_json_emits_okf_node_edges(tmp_path, monkeypatch, capsys):
    import json
    monkeypatch.setenv("SWARPH_TIMELINE", _write(tmp_path))
    assert timeline.run_timeline(["since", "2026-07-14", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload) == 1
    rec = payload[0]
    assert rec["node"] == {"id": "2026-07-15T08:51Z", "hemisphere": "time",
                           "ts": "2026-07-15T08:51Z"}
    assert rec["edges"] == [{"type": "link", "to": "feedback_y",
                             "to_hemisphere": "knowledge", "direction": "out"}]
    assert rec["cell"] == "gridiron"
    assert rec["text"] == "reaper operational · → [[feedback_y]]"


def test_timeline_registered_in_dispatch():
    from swarph_cli import main as m
    assert m._VERB_HANDLERS["timeline"] == "swarph_cli.commands.timeline.run_timeline"


def test_timeline_navigate_failsafe(tmp_path, monkeypatch):
    from swarph_cli.commands import mcp_server
    monkeypatch.setenv("SWARPH_TIMELINE", _write(tmp_path))
    got = mcp_server._timeline_navigate("since", date="2026-07-14")
    assert got and got[0]["node"]["id"] == "2026-07-15T08:51Z"
    # fail-safe: unknown op / bad input NEVER raises
    assert mcp_server._timeline_navigate("bogus") == []
    monkeypatch.setenv("SWARPH_TIMELINE", str(tmp_path / "nope.md"))
    assert mcp_server._timeline_navigate("since", date="2026-07-01") == []


def test_human_output_link_appears_once(tmp_path, monkeypatch, capsys):
    # Regression test: verify human output shows memory pointer exactly once (not duplicated)
    monkeypatch.setenv("SWARPH_TIMELINE", _write(tmp_path))
    assert timeline.run_timeline(["since", "2026-07-14"]) == 0
    out = capsys.readouterr().out
    # Entry has embedded pointer "· → [[feedback_y]]" in text; should appear exactly once
    assert out.count("[[feedback_y]]") == 1


# ── #135(b): accept every form the shared timeline actually contains ─────────
# MEASURED on the live TIMELINE.md 2026-07-27, by shape:
#     274  NNNN-NN-NNTNN:NNZ      minute precision — the only form this parsed
#      65  NNNN-NN-NN             DATE ONLY — the OMEGA genesis entries
#       1  NNNN-NN-NNTNN:NN:NNZ   seconds
# The strict parser dropped 66 of 340 entries — the mesh's ENTIRE PRE-HISTORY, 2026-03
# to 2026-04 — and `swarph timeline since 2026-03-01` returned nothing and exited 0.
# Found only because the gateway's GET /highlights reported parse_skipped=67 on its
# first live call.
import pytest


@pytest.mark.parametrize("raw,expect", [
    ("2026-07-27T21:07Z",         "2026-07-27T21:07:00+00:00"),   # what we write
    ("2026-07-27T21:07:33Z",      "2026-07-27T21:07:33+00:00"),   # seconds
    ("2026-07-27T21:07:33.500Z",  "2026-07-27T21:07:33.500000+00:00"),
    ("2026-03-19",                "2026-03-19T00:00:00+00:00"),   # GENESIS: date only
    ("2026-07-27 21:07Z",         "2026-07-27T21:07:00+00:00"),   # space separator
    ("2026-07-27T21:07:00+00:00", "2026-07-27T21:07:00+00:00"),   # explicit offset
])
def test_every_timestamp_form_in_the_real_timeline_parses(raw, expect):
    got = timeline._parse_entry_ts(raw)
    assert got is not None, f"{raw!r} dropped — this is how 66 entries vanished"
    assert got.isoformat() == expect, (raw, got.isoformat())


@pytest.mark.parametrize("raw", ["garbage-timestamp", "", "2026-13-45", "not a date"])
def test_unparseable_timestamps_are_still_refused(raw):
    """Tolerance must not become guessing. A guessed timestamp files an entry under the
    wrong day, which is worse than admitting the line was not understood."""
    assert timeline._parse_entry_ts(raw) is None


def test_date_only_entries_are_reachable_by_a_since_query(tmp_path):
    """The end-to-end property: the genesis entries must actually come back.

    `since 2026-03-01` returning nothing WITH EXIT 0 was the defect — indistinguishable
    from a quiet period that in fact contains the mesh's founding events.
    """
    p = tmp_path / "TIMELINE.md"
    p.write_text(
        "- 2026-03-19 · **OMEGA · Genesis** · MCP-architecture orchestrator seeded\n"
        "- 2026-07-27T21:07Z · **droplet** · a recent entry\n", encoding="utf-8")
    entries = timeline.load_entries(str(p))
    assert len(entries) == 2, entries
    assert entries[0].cell == "OMEGA · Genesis"
    assert entries[0].ts == dt.datetime(2026, 3, 19, tzinfo=dt.timezone.utc)


# ── #135(a): "no entries" and "cannot see" are different answers ─────────────
import json
import subprocess

QUIET = ["range", "2026-07-11", "2026-07-12"]     # inside SAMPLE, no entry in it


def _run(argv, capsys):
    rc = timeline.run_timeline(argv)
    got = capsys.readouterr()
    return rc, got.out, got.err


@pytest.mark.parametrize("argv", [
    ["since", "2026-07-16"],
    ["range", "2026-07-16", "2026-07-20"],
    ["around", "2026-07-20", "--window", "2d"],
])
def test_135_range_after_the_newest_entry_is_blind(argv, tmp_path, monkeypatch, capsys):
    path = _write(tmp_path)
    monkeypatch.setenv("SWARPH_TIMELINE", path)
    rc, out, err = _run(argv, capsys)
    assert rc == 1 and out == ""
    assert path in err and "the newest entry is 2026-07-15T08:51Z" in err


def test_135_newest_entry_is_by_date_not_by_file_order(tmp_path, monkeypatch, capsys):
    """Backfilled highlights are appended, so the last line can be an old entry."""
    p = tmp_path / "TIMELINE.md"
    p.write_text(SAMPLE + "- 2026-07-01 · **lab-ovh** · backfilled\n", encoding="utf-8")
    monkeypatch.setenv("SWARPH_TIMELINE", str(p))
    rc, _, err = _run(["range", "2026-07-14", "2026-07-14"], capsys)
    assert rc == 0 and "4 entries read" in err


def test_135_file_without_entries_is_blind(tmp_path, monkeypatch, capsys):
    p = tmp_path / "TIMELINE.md"
    p.write_text("# swarph timeline\n", encoding="utf-8")
    monkeypatch.setenv("SWARPH_TIMELINE", str(p))
    rc, out, err = _run(["since", "2026-07-14"], capsys)
    assert rc == 1 and out == ""
    assert f"no entries in {p}" in err


def test_135_quiet_range_inside_the_file_says_how_much_it_read(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SWARPH_TIMELINE", _write(tmp_path))
    rc, out, err = _run(QUIET, capsys)
    assert rc == 0 and out == ""
    assert "3 entries read" in err


def test_135_repo_without_origin_is_named_on_stderr(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SWARPH_TIMELINE", _write(tmp_path))
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    rc, out, err = _run(["since", "2026-07-14"], capsys)
    assert rc == 0                                # a hit stays a hit
    assert out == "2026-07-15T08:51Z · gridiron · reaper operational · → [[feedback_y]]\n"
    assert f"no origin remote seen in {tmp_path.resolve()}" in err

    subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin", "x"], check=True)
    assert _run(["since", "2026-07-14"], capsys) == (0, out, "")


def test_135_timeline_still_reads_without_git(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SWARPH_TIMELINE", _write(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))
    rc, out, err = _run(["since", "2026-07-14"], capsys)
    assert rc == 0 and "gridiron" in out
    assert "no origin remote seen" in err


def test_135_unreadable_entries_are_counted(tmp_path, monkeypatch, capsys):
    """The gateway's parse_skipped rule: a heading or prose is not a lost entry."""
    p = tmp_path / "TIMELINE.md"
    p.write_text(SAMPLE + "\nprose\n- no cell, no date\n- 2026-13-45 · **c** · bad date\n",
                 encoding="utf-8")
    monkeypatch.setenv("SWARPH_TIMELINE", str(p))
    rc, out, err = _run(["since", "2026-07-14"], capsys)
    assert rc == 0 and len(out.splitlines()) == 1
    assert f"2 unreadable entry line(s) skipped in {p}" in err

    _write(tmp_path)
    assert "skipped in" not in _run(["since", "2026-07-14"], capsys)[2]


@pytest.mark.parametrize("name,argv,rc,count", [
    ("TIMELINE.md", ["since", "2026-07-14"], 0, 1),
    ("TIMELINE.md", QUIET, 0, 0),
    ("TIMELINE.md", ["since", "2026-07-16"], 1, 0),
    ("TIMELINE.md", ["since", "nonsense"], 1, 0),
    ("TIMELINE.md", ["around", "2026-07-14", "--window", "900000d"], 1, 0),
    ("TIMELINE.md", ["around", "2026-07-14", "--window", "9999999999d"], 1, 0),
    ("TIMELINE.md", ["around", "0001-01-02"], 1, 0),
    ("TIMELINE.md", ["around", "9999-12-30"], 1, 0),
    ("nope.md", ["since", "2026-07-14"], 1, 0),
])
def test_135_json_stdout_is_json_in_every_case(name, argv, rc, count, tmp_path,
                                               monkeypatch, capsys):
    _write(tmp_path)
    path = str(tmp_path / name)
    monkeypatch.setenv("SWARPH_TIMELINE", path)
    got_rc, out, err = _run([*argv, "--json"], capsys)
    assert got_rc == rc
    assert len(json.loads(out)) == count
    assert err.startswith("swarph timeline: ")
    if name == "nope.md":
        assert path in err


def test_135_bytes_that_are_not_utf8_cost_at_most_their_own_line(tmp_path, monkeypatch, capsys):
    """An entry with one bad byte is still shown; a last line cut inside a character is counted."""
    p = tmp_path / "TIMELINE.md"
    p.write_bytes((SAMPLE + "- 2026-07-16 · **c** · caf").encode() + b"\xe9\n- 2026-07-17 \xc2")
    monkeypatch.setenv("SWARPH_TIMELINE", str(p))
    rc, out, err = _run(["since", "2026-07-15", "--json"], capsys)
    assert rc == 0
    assert [e["text"] for e in json.loads(out)] == [
        "reaper operational · → [[feedback_y]]", "caf\ufffd"]
    assert f"1 unreadable entry line(s) skipped in {p}" in err


def test_135_newest_entry_without_a_utc_equivalent_is_still_named(tmp_path, monkeypatch, capsys):
    p = tmp_path / "TIMELINE.md"
    p.write_text("- 0001-01-01T00:00+05:00 · **c** · typo\n", encoding="utf-8")
    monkeypatch.setenv("SWARPH_TIMELINE", str(p))
    rc, out, err = _run(["since", "2026-07-14", "--json"], capsys)
    assert rc == 1 and json.loads(out) == []
    assert f"the newest entry is 0001-01-01T00:00+05:00 in {p}" in err
