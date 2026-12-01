"""V1 proposal ingestion through the public CLI and a synthetic HTTP transport."""
from datetime import datetime, timezone
from decimal import Decimal
from io import BytesIO
import json
from urllib.error import HTTPError

import pytest

from swarph_cli.bench import backends, runner
from swarph_cli.dreaming import hipposeek
from test_1850_dreaming_hipposeek import _propose, _read, setup


def _night(root, day, *pairs):
    directory = root / ("proposal-" + day)
    directory.mkdir()
    path = directory / "proposal.json"
    path.write_text(json.dumps({
        "merges": [{"files": pair, "evidence": "proposal text must not be sent"} for pair in pairs],
        "archive_moves": [{"files": ["b.md", "c.md"]}],
    }), encoding="utf-8")
    return path


def _feed(tmp_path, setup, *, newline="\n"):
    corpus, policy, _, _ = setup
    root = tmp_path / "v1"
    root.mkdir(mode=0o700)
    # Proposal identity is byte-based. Pick actual note bytes deliberately,
    # rather than changing both the hashes and the outbound text by host OS.
    for name, note in {
        "a.md": "---\ncell: fixture-peer\n---\nThe studio closes every Sunday.\n",
        "b.md": "Avoid planning a Sunday visit to the studio.\n",
        "c.md": "Keep one spare studio key in storage.\n",
    }.items():
        (corpus / name).write_text(note, encoding="utf-8", newline=newline)
    config = json.loads(policy.read_text())
    config["v1_proposals"] = str(root)
    policy.write_text(json.dumps(config))
    return root


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_seed_reads_all_v1_nights_and_never_sends_missing_or_proposal_text(setup, tmp_path, capsys, newline):
    corpus, _, requests, responses = setup
    root = _feed(tmp_path, setup, newline=newline)
    old = _night(root, "20251120", ("b.md", "a.md"))
    recent = _night(root, "20251121", ("a.md", "missing.md"))
    before = {p: p.read_bytes() for p in (old, recent, *corpus.iterdir())}
    responses.append('{"decision":"confirm"}')
    out = tmp_path / "first"
    assert _propose(setup, out, "--v1-proposals", str(root), "--allow-deepseek-egress") == 0
    proposal = _read(out)
    current, stale = proposal["awaiting_decision"]
    assert current["files"] == ["a.md", "b.md"] and current["first_seen"] == "2025-11-20"
    assert stale["files"] == ["a.md", "missing.md"] and stale["stale"] and not stale["current"]
    assert proposal["judge"]["reviews"] == {current["id"]: {"decision": "confirm"}}
    request, = requests
    sent = json.loads(request["messages"][1]["content"])
    assert sent == {"left": "The studio closes every Sunday." + newline,
                    "right": "Avoid planning a Sunday visit to the studio." + newline}
    units = 256 + sum(len(message["content"].encode()) for message in request["messages"]) + 4096
    assert (proposal["judge"]["max_calls"], proposal["judge"]["token_cap"]) == (3, 3 * units)
    assert "studio" not in capsys.readouterr().out
    assert {p: p.read_bytes() for p in before} == before


def _clock(monkeypatch, day):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2025, 11, day, 5, tzinfo=timezone.utc)

    monkeypatch.setattr(hipposeek, "datetime", Frozen)


def test_call_ceiling_defers_oldest_remaining_pair_until_next_night(setup, tmp_path, monkeypatch):
    _, policy, requests, responses = setup
    root = _feed(tmp_path, setup)
    config = json.loads(policy.read_text())
    policy.write_text(json.dumps({**config, "max_calls": 2}))
    old = _night(root, "20251120", ("a.md", "b.md"))
    _night(root, "20251121", ("a.md", "c.md"))
    _night(root, "20251122", ("b.md", "c.md"))
    args = "--v1-proposals", str(root), "--allow-deepseek-egress"
    responses.extend(['{"decision":"reject"}'] * 3)
    _clock(monkeypatch, 23)
    first = tmp_path / "first"
    assert _propose(setup, first, *args) == 0
    plan = _read(first)
    a, b, c = plan["awaiting_decision"]
    assert set(plan["judge"]["reviews"]) == {a["id"], b["id"]}
    assert plan["judge"]["max_calls"] == 2 and plan["judge"]["selected_pairs"] == 2
    assert c["files"] == ["b.md", "c.md"] and not c.get("judge_attempted")

    same = tmp_path / "same-night"
    assert _propose(setup, same, *args) == 0
    assert _read(same)["judge"]["reason"] == "nightly_run_already_attempted"
    assert len(requests) == 2

    old.write_text("not valid JSON")  # Seeding already completed; never reread this.
    _night(root, "20251123", ("b.md", "a.md"), ("a.md", "c.md"))
    _clock(monkeypatch, 24)
    next_night = tmp_path / "next"
    assert _propose(setup, next_night, *args) == 0
    assert len(requests) == 3
    assert _read(next_night)["new"] == []
    assert _read(next_night)["judge"]["reviews"] == {c["id"]: {"decision": "reject"}}
    assert all(pair["status"] == "proposed" for pair in _read(next_night)["awaiting_decision"])


def test_reproposal_does_not_repeat_an_invalid_reply_but_a_new_hash_reopens(setup, tmp_path, monkeypatch):
    corpus, _, requests, responses = setup
    root = _feed(tmp_path, setup)
    _night(root, "20251120", ("a.md", "b.md"))
    args = "--v1-proposals", str(root), "--allow-deepseek-egress"
    responses.extend(["", '{"decision":"reject"}'])
    _clock(monkeypatch, 23)
    first = tmp_path / "first"
    assert _propose(setup, first, *args) == 0
    first_pair, = _read(first)["awaiting_decision"]
    assert first_pair["judge_attempted"] and "reviews" not in _read(first)["judge"]
    _clock(monkeypatch, 24)
    _night(root, "20251123", ("b.md", "a.md"))
    again = tmp_path / "again"
    assert _propose(setup, again, *args) == 0 and len(requests) == 1
    assert _read(again)["judge"]["status"] == "not_needed"

    _clock(monkeypatch, 25)
    (corpus / "b.md").write_text("The Sunday rule now has a holiday exception.\n")
    changed = tmp_path / "changed"
    assert _propose(setup, changed, *args) == 0 and len(requests) == 2
    old, new = _read(changed)["awaiting_decision"]
    assert (old["id"], old["stale"]) == (first_pair["id"], True)
    assert new["id"] != old["id"] and not new["stale"]
    assert new["judge_attempted"]


def test_nightly_usd_ceiling_uses_real_reservations_not_a_fixed_pair_estimate(setup, tmp_path):
    corpus, _, requests, responses = setup
    root = _feed(tmp_path, setup)
    pairs = []
    for i in range(90):
        names = f"left-{i:02}.md", f"right-{i:02}.md"
        (corpus / names[0]).write_text(f"Pair {i:02}: " + "x" * 1700)
        (corpus / names[1]).write_text(f"Pair {i:02}: " + "y" * 1700)
        pairs.append(names)
    _night(root, "20251120", *pairs)
    responses.extend(['{"decision":"reject"}'] * 90)
    out = tmp_path / "cost"
    assert _propose(setup, out, "--v1-proposals", str(root), "--allow-deepseek-egress") == 0
    plan, report = _read(out), _read(out, "report.json")
    request = requests[0]
    bound = 256 + sum(len(message["content"].encode()) for message in request["messages"])
    dollars = Decimal("0.00000030") * bound + Decimal("0.00000120") * 4096
    assert request["max_tokens"] == 4096
    assert len(requests) == int(Decimal("0.40") / dollars) < 90
    assert plan["judge"]["status"] == "ok" and plan["judge"]["max_usd"] == 0.40
    assert len(plan["judge"]["reviews"]) == len(requests)
    assert report["counts"]["v1_deferred"] == 90 - len(requests)
    assert report["judge"]["accounted_usd"] <= 0.40
    assert all(not pair.get("judge_attempted") for pair in plan["awaiting_decision"][len(requests):])


def test_retry_consumes_call_budget_and_only_sent_pairs_are_marked(setup, tmp_path, monkeypatch):
    _, policy, requests, responses = setup
    root = _feed(tmp_path, setup)
    policy.write_text(json.dumps({**json.loads(policy.read_text()), "max_calls": 2}))
    _night(root, "20251120", ("a.md", "b.md"))
    _night(root, "20251121", ("a.md", "c.md"))
    _clock(monkeypatch, 23)
    monkeypatch.setattr(runner.time, "sleep", lambda _: None)
    responses.extend([
        HTTPError("https://example.invalid", 429, "fixture rate limit", None, BytesIO(b"")),
        '{"decision":"reject"}',
        '{"decision":"reject"}',
    ])
    args = "--v1-proposals", str(root), "--allow-deepseek-egress"
    first = tmp_path / "first"
    assert _propose(setup, first, *args) == 0
    plan = _read(first)
    older, deferred = plan["awaiting_decision"]
    assert requests[0] == requests[1] and len(requests) == 2
    assert plan["judge"]["reason"] == "call_cap" and "reviews" not in plan["judge"]
    assert older["judge_attempted"] and not deferred.get("judge_attempted")

    _clock(monkeypatch, 24)
    next_night = tmp_path / "next"
    assert _propose(setup, next_night, *args) == 0
    assert len(requests) == 3 and requests[-1] != requests[0]
    assert _read(next_night)["judge"]["reviews"] == {deferred["id"]: {"decision": "reject"}}


def test_interrupted_dispatch_cannot_replay_or_reset_the_nightly_limit(setup, tmp_path, monkeypatch):
    _, _, requests, _ = setup
    root = _feed(tmp_path, setup)
    _night(root, "20251120", ("a.md", "b.md"))
    args = "--v1-proposals", str(root), "--allow-deepseek-egress"
    _clock(monkeypatch, 23)

    def interrupted(request, **_):
        requests.append(json.loads(request.data))
        raise KeyboardInterrupt

    with monkeypatch.context() as scoped:
        scoped.setattr(backends._AUTH_HTTP_OPENER, "open", interrupted)
        with pytest.raises(KeyboardInterrupt):
            _propose(setup, tmp_path / "interrupted", *args)
    _clock(monkeypatch, 24)
    out = tmp_path / "recovery"
    assert _propose(setup, out, *args) == 0 and len(requests) == 1
    pair, = _read(out)["awaiting_decision"]
    assert pair["judge_attempted"] and pair["status"] == "proposed"
    assert _read(out)["judge"]["status"] == "not_needed"


@pytest.mark.parametrize("control", ["old-policy", "tiny-token-limit", "traversal", "source-output"])
def test_v1_feed_refuses_without_scope_headroom_or_safe_paths(setup, tmp_path, control, capsys):
    _, policy, requests, _ = setup
    root = _feed(tmp_path, setup)
    args = ["--v1-proposals", str(root), "--allow-deepseek-egress"]
    pair = ("../a.md", "b.md") if control == "traversal" else ("a.md", "b.md")
    _night(root, "20251120", pair)
    out = root / "not-allowed" if control == "source-output" else tmp_path / "first"
    if control == "old-policy":
        config = json.loads(policy.read_text())
        config.pop("v1_proposals")
        policy.write_text(json.dumps(config))
    if control == "tiny-token-limit":
        args.extend(["--token-cap", "4096"])
    assert _propose(setup, out, *args) == (2 if control in {"traversal", "source-output"} else 0)
    assert requests == []
    if control == "old-policy":
        assert _read(out)["judge"]["reason"] == "v1_egress_not_approved"
    if control == "tiny-token-limit":
        assert _read(out)["judge"]["reason"] == "nightly_cap"
    if control == "traversal":
        assert "v1 candidate requires two distinct Markdown basenames" in capsys.readouterr().err
    if control == "source-output":
        assert "state must be outside the v1 proposal directory" in capsys.readouterr().err
        assert not out.exists()
