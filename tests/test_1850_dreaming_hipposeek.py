"""Exercise the public Dreaming command with a synthetic corpus and HTTP double."""
import json
import os
import stat
from io import BytesIO
from urllib.error import HTTPError

import pytest

from swarph_cli.bench import backends
from swarph_cli.commands.dreaming import run_dreaming
from swarph_cli.dreaming import store


class _Reply(BytesIO):
    status = 200
    reason = "OK"


def _synthetic_setup(tmp_path, monkeypatch):
    corpus = tmp_path / "notes"
    corpus.mkdir()
    example = "Morgan Rivers stores notes under account@example.invalid.\n"
    (corpus / "a.md").write_text("---\ncell: fixture-peer\n---\n" + example)
    (corpus / "b.md").write_text("---\noriginSessionId: fixture-session\n---\n" + example)
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({
        "corpus": str(corpus), "owner": "fixture-owner", "egress_approved": True,
        "people": [["Morgan Rivers", "Morgan"]],
        "session_cells": {"fixture-session": "fixture-origin"},
    }))
    policy.chmod(0o600)
    requests = []
    responses = []

    class Transport:
        def open(self, request, **kwargs):
            requests.append(json.loads(request.data))
            if not responses:
                pytest.fail("unexpected synthetic provider request")
            response = responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return _Reply(json.dumps({
                "choices": [{"message": {"content": response}}],
                "usage": {"prompt_tokens": 90, "completion_tokens": 25, "total_tokens": 115},
            }).encode())

    monkeypatch.setattr(backends, "_AUTH_HTTP_OPENER", Transport())
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture-only")
    return corpus, policy, requests, responses


@pytest.fixture
def setup(tmp_path, monkeypatch):
    fixture = _synthetic_setup(tmp_path, monkeypatch)
    if os.name == "nt":
        # HippoSeek runs on Linux. These cases test the proposal protocol, not
        # NT ACL equivalence to 0700. Keep native locks, writes and fake HTTP;
        # stand in only for private-directory provisioning, only in this test.
        root = tmp_path.resolve(strict=True)

        def fixture_directory(path):
            target = path.resolve()
            if target == root or not target.is_relative_to(root):
                pytest.fail("fixture directory must stay under its temporary root")
            for entry in (path, *path.parents):
                if entry == tmp_path:
                    break
                if entry.exists() and entry.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    pytest.fail("fixture directory must not traverse a reparse point")
            path.mkdir(parents=True, exist_ok=True)
            return path

        monkeypatch.setattr(store, "private_dir", fixture_directory)
    return fixture


def _propose(setup, out, *args, cell="fixture-owner", state=None):
    corpus, policy, _, _ = setup
    return run_dreaming([
        "propose", "--cell", cell, "--corpus", str(corpus), "--out", str(out),
        "--state-root", str(state or out.parent / "state"), "--harness", "deepseek",
        "--model", "deepseek-flash", "--hipposeek-policy", str(policy), *args,
    ])


def _read(out, name="pairs.json"):
    return json.loads((out / name).read_text(encoding="utf-8"))


def test_native_private_store_refuses_before_judging(tmp_path, monkeypatch, capsys):
    # No directory double: an ordinary Windows directory is not proof of
    # 0700, and a mode-0755 directory on POSIX must also be refused.
    fixture = _synthetic_setup(tmp_path, monkeypatch)
    out = tmp_path / "out"
    out.mkdir()
    out.chmod(0o755)
    assert _propose(fixture, out, "--allow-deepseek-egress") == 2
    assert "state directory must be private" in capsys.readouterr().err
    assert list(out.iterdir()) == [] and fixture[2] == []


def test_opt_in_propose_keeps_draft_private_and_routes_to_origins(setup, tmp_path, capsys):
    corpus, _, requests, responses = setup
    original = {p.name: p.read_bytes() for p in corpus.iterdir()}
    responses.append('{"decision":"confirm","draft":"A concise draft preserving both sources."}')
    out = tmp_path / "one"
    assert _propose(setup, out, "--allow-deepseek-egress") == 0
    request, = requests
    assert request["model"] == "deepseek-flash"
    assert request["thinking"] == {"type": "enabled"}
    assert request["max_tokens"] == 4096
    prompt = request["messages"][1]["content"]
    assert prompt.count("PERSON_1") == 2
    assert "Morgan" not in prompt and "example.invalid" not in prompt
    assert "fixture-peer" not in prompt and "fixture-origin" not in prompt
    assert _read(out)["judge"]["status"] == "ok"
    pair, = _read(out)["awaiting_decision"]
    assert set(pair["route_to"]) == {"fixture-peer", "fixture-origin"}
    assert set(_read(out)["routes"]) == {"fixture-peer", "fixture-origin"}
    assert _read(out, "edits.json") == []
    assert "concise draft" not in capsys.readouterr().out
    assert {p.name: p.read_bytes() for p in corpus.iterdir()} == original


def test_model_reject_is_advice_not_a_human_decision(setup, tmp_path):
    _, _, requests, responses = setup
    responses.append('{"decision":"reject"}')
    first, second = tmp_path / "one", tmp_path / "two"
    assert _propose(setup, first, "--allow-deepseek-egress") == 0
    entry, = _read(first)["awaiting_decision"]
    assert _read(first)["judge"]["reviews"][entry["id"]] == {"decision": "reject"}
    assert _propose(setup, second, "--allow-deepseek-egress") == 0
    assert len(requests) == 1
    assert _read(second)["new"] == []
    assert _read(second)["awaiting_decision"] == [entry]


@pytest.mark.parametrize("reply", [
    '{"decision":"confirm","decision":"reject"}',
    '{"decision":"confirm","draft":"text","execute":true}',
    TimeoutError("synthetic timeout"),
])
def test_any_bad_reply_discards_earlier_drafts_and_keeps_rules(setup, tmp_path, reply):
    corpus, _, requests, responses = setup
    for name in ("c.md", "d.md"):
        (corpus / name).write_text("Use the other checklist for repairs.\n")
    responses.extend(['{"decision":"confirm","draft":"Draft cannot survive a failed batch."}', reply])
    out = tmp_path / "one"
    assert _propose(setup, out, "--allow-deepseek-egress") == 0
    assert len(requests) == 2
    proposal = _read(out)
    if isinstance(reply, TimeoutError):
        assert proposal["judge"]["status"] == "fallback"
        assert "reviews" not in proposal["judge"]
    else:
        good, bad = proposal["new"]
        assert (good["files"], bad["files"]) == (["a.md", "b.md"], ["c.md", "d.md"])
        assert proposal["judge"]["status"] == "partial"
        assert proposal["judge"]["reviews"] == {
            good["id"]: {"decision": "confirm", "draft": "Draft cannot survive a failed batch."}
        }
        assert all(pair["status"] == "proposed" for pair in proposal["awaiting_decision"])
    assert len(proposal["new"]) == len(proposal["awaiting_decision"]) == 2
    assert _read(out, "edits.json") == []


@pytest.mark.parametrize("control", ["token-cap", "key-unavailable", "opt-out", "no-egress"])
def test_rule_fallback_never_sends_when_a_gate_refuses(setup, tmp_path, monkeypatch, control):
    _, _, requests, _ = setup
    args = [] if control == "no-egress" else ["--allow-deepseek-egress"]
    if control == "key-unavailable":
        monkeypatch.delenv("DEEPSEEK_API_KEY")
    if control == "opt-out":
        monkeypatch.setenv("SWARPH_REDACT_OPTOUT", "true")
    if control == "token-cap":
        args.extend(["--token-cap", "1"])
    out = tmp_path / "one"
    assert _propose(setup, out, *args) == 0
    assert requests == []
    assert _read(out)["judge"]["status"] == "fallback"
    assert len(_read(out)["awaiting_decision"]) == 1


def test_nightly_seeded_discovery_and_human_decisions(setup, tmp_path):
    corpus, _, requests, _ = setup
    for name, amount in [("c.md", 49), ("d.md", 52)]:
        (corpus / name).write_text(f"Project Lumen valuation was {amount}B on reporting day.\n")
    (corpus / "negative.md").write_text("Project Lumen valuation was 52M on reporting day.\n")
    one = tmp_path / "one"
    assert _propose(setup, one) == 0
    first = _read(one)
    assert {(tuple(x["files"]), x["kind"]) for x in first["new"]} == {
        (("a.md", "b.md"), "duplicate"), (("c.md", "d.md"), "contradiction")}
    by_kind = {x["kind"]: x["id"] for x in first["new"]}
    two = tmp_path / "two"
    assert _propose(setup, two) == 0
    assert _read(two)["new"] == []
    assert _read(two)["awaiting_decision"] == first["awaiting_decision"]
    decisions = tmp_path / "decisions.json"
    decisions.write_text(json.dumps({by_kind["duplicate"]: "accepted", by_kind["contradiction"]: "rejected"}))
    decisions.chmod(0o600)
    three = tmp_path / "three"
    assert _propose(setup, three, "--pair-decisions", str(decisions)) == 0
    assert _read(three)["awaiting_decision"] == []
    # Change a file's byte hash without altering the duplicate body.
    partner = corpus / "b.md"
    partner.write_text(partner.read_text().replace("originSessionId:", "description: updated\noriginSessionId:"))
    four = tmp_path / "four"
    assert _propose(setup, four) == 0
    reopened, = _read(four)["new"]
    assert reopened["files"] == ["a.md", "b.md"] and reopened["id"] != by_kind["duplicate"]
    assert reopened["status"] == "proposed"
    assert requests == []


def test_pinned_owner_cannot_be_replaced_by_another_caller(setup, tmp_path, monkeypatch):
    corpus, policy, requests, _ = setup
    assert _propose(setup, tmp_path / "other", cell="fixture-other") == 2
    assert not (tmp_path / "other").exists()
    assert _propose(setup, tmp_path / "one") == 0
    alternative = json.loads(policy.read_text())
    alternative["owner"] = "fixture-other"
    policy.write_text(json.dumps(alternative))
    assert _propose(setup, tmp_path / "other", cell="fixture-other") == 2
    # A legacy CLI invocation can't sidestep the pin after registration.
    assert run_dreaming(["propose", "--cell", "fixture-other", "--corpus", str(corpus),
                         "--harness", "claude", "--model", "fake", "--out", str(tmp_path / "old")]) == 2
    assert not (tmp_path / "old").exists()
    assert requests == []


def test_ambient_owner_is_normalized_but_cannot_be_overridden_by_cell_flag(setup, tmp_path, monkeypatch):
    monkeypatch.setenv("SWARPH_SELF", " fixture-owner ")
    assert _propose(setup, tmp_path / "owner") == 0
    monkeypatch.setenv("SWARPH_SELF", "fixture-other")
    assert _propose(setup, tmp_path / "other") == 2
    assert not (tmp_path / "other").exists()


def test_casefolded_alias_and_plain_contact_shapes_never_reach_provider(setup, tmp_path):
    corpus, policy, requests, responses = setup
    cfg = json.loads(policy.read_text())
    cfg["people"] = [["Groß Example"]]
    policy.write_text(json.dumps(cfg))
    raw = "Groß Example called +14155550123 and used https://example.invalid/a?note=private.\n"
    (corpus / "a.md").write_text(raw, encoding="utf-8")
    (corpus / "b.md").write_text(raw, encoding="utf-8")
    responses.append('{"decision":"reject"}')
    out = tmp_path / "one"
    assert _propose(setup, out, "--allow-deepseek-egress") == 0
    prompt = requests[0]["messages"][1]["content"]
    assert prompt.count("PERSON_1") == 2
    assert all(v not in prompt for v in ["Groß", "14155550123", "note=private"])


def test_conflicting_origin_fields_do_not_route_to_either_cell(setup, tmp_path):
    corpus, _, _, _ = setup
    path = corpus / "a.md"
    path.write_text(path.read_text().replace("cell: fixture-peer", "cell: fixture-peer\norigin_cell: other"))
    out = tmp_path / "one"
    assert _propose(setup, out) == 0
    pair, = _read(out)["awaiting_decision"]
    assert pair["origins"]["a.md"] == "unknown"
    assert set(_read(out)["routes"]) == {"fixture-origin"}


@pytest.mark.parametrize("draft", [
    "é" * 401,
    "Morgan Rivers uses account@example.invalid.",
    "Line one\nLine two",
    "\ud800",
], ids=["oversized-utf8", "contact-information", "multiline", "surrogate"])
def test_unusable_draft_does_not_invalidate_confirmation(setup, tmp_path, draft):
    _, _, _, responses = setup
    responses.append(json.dumps({"decision": "confirm", "draft": draft}))
    out = tmp_path / "draft"
    assert _propose(setup, out, "--allow-deepseek-egress") == 0
    proposal = _read(out)
    pair, = proposal["awaiting_decision"]
    assert proposal["judge"]["reviews"][pair["id"]] == {"decision": "confirm"}
    assert pair["status"] == "proposed"


@pytest.mark.parametrize("reply", [
    "",
    None,
    '{"draft":"wrong order","decision":"confirm"}',
    "[" * 2000 + "]" * 2000,
    ["not a text reply"],
    HTTPError("https://example.invalid", 503, "fixture unavailable", None, BytesIO(b"private provider body")),
], ids=["empty", "null", "decision-not-first", "excessive-nesting", "non-text", "provider-http-error"])
def test_failed_pair_keeps_other_reviews_private_and_stays_undecided(setup, tmp_path, capsys, reply):
    corpus, _, requests, responses = setup
    for name in ("c.md", "d.md"):
        (corpus / name).write_text("Use the other checklist for repairs.\n")
    for name in ("e.md", "f.md"):
        (corpus / name).write_text("Use the third checklist for archives.\n")
    draft = "é" * 400  # Exactly 800 UTF-8 bytes.
    responses.extend([json.dumps({"decision": "confirm", "draft": draft}), reply,
                      '{"decision":"confirm"}'])
    first, second = tmp_path / "first", tmp_path / "second"
    assert _propose(setup, first, "--allow-deepseek-egress") == 0
    proposal = _read(first)
    review_ids = {tuple(p["files"]): p["id"] for p in proposal["new"]}
    assert proposal["judge"]["status"] == "partial"
    assert proposal["judge"]["fallback_pairs"] == 1
    assert proposal["judge"]["reviews"] == {
        review_ids[("a.md", "b.md")]: {"decision": "confirm", "draft": draft},
        review_ids[("e.md", "f.md")]: {"decision": "confirm"},
    }
    assert "private provider body" not in (first / "pairs.json").read_text()
    assert "reviews" not in _read(first, "report.json")["judge"]
    assert draft not in capsys.readouterr().out
    assert _propose(setup, second, "--allow-deepseek-egress") == 0
    assert len(requests) == 3
    backlog = {p["id"]: p["status"] for p in _read(second)["awaiting_decision"]}
    assert backlog[review_ids[("c.md", "d.md")]] == "proposed"


def test_generation_cap_reserves_reasoning_and_reply_before_dispatch(setup, tmp_path):
    _, _, requests, _ = setup
    out = tmp_path / "cap"
    assert _propose(setup, out, "--allow-deepseek-egress", "--token-cap", "4096") == 0
    assert requests == []
    assert _read(out)["judge"]["reason"] == "token_cap"
