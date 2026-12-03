"""#562's CLI HALF — the explicit close act had no verb. Post-#562 the ONLY
way to close an obligation is POST /board/obligations/{id}/close with an
outcome and evidence; a holder doing that raw with curl is the journey the
board verbs exist to carry. `swarph board obligations close` is that act.

The verb's honesty rules, inherited from the endpoint:
- outcome is one of pass|fail|cannot_evaluate — argparse choices, so a typo
  refuses before the network.
- evidence must be non-empty AFTER stripping — the gateway's min_length=1
  accepts "   "; the CLI refuses it, because whitespace evidence is the
  vibe-close the endpoint exists to kill.
- the gateway's refusals (403 not-your-obligation, 409 already-closed,
  404 unknown) propagate with their detail and a non-zero exit — a refusal
  rendered as success is #319's class, one verb over.
"""
from __future__ import annotations

import pytest

from swarph_cli.commands import board


def _harness(monkeypatch, tmp_path, *, status=200, payload=None):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setenv("MESH_GATEWAY_TOKEN", "shared-auth")
    monkeypatch.delenv("SWARPH_USAGE_TAKEN_AT", raising=False)
    captured = {}

    def fake_post(url, body, token, *, timeout=10.0):
        captured["url"] = url
        captured["body"] = body
        return status, payload if payload is not None else {
            "id": 22, "status": "closed", "closed_by": "cursor-lin",
            "close_outcome": body["outcome"],
        }

    def fake_get(url, token, *, timeout=10.0):
        return 200, {"obligations": []}

    monkeypatch.setattr(board, "_post_json", fake_post)
    monkeypatch.setattr(board, "_http_get_json", fake_get)
    return captured


def test_close_posts_the_explicit_act(monkeypatch, tmp_path, capsys):
    captured = _harness(monkeypatch, tmp_path)
    rc = board.run_board(["obligations", "close", "22", "--as", "cursor-lin",
                          "--outcome", "pass",
                          "--evidence", "ran the check: A and B hold"])
    assert rc == 0
    assert captured["url"].endswith("/board/obligations/22/close")
    assert captured["body"]["outcome"] == "pass"
    assert captured["body"]["evidence"] == "ran the check: A and B hold"
    assert captured["body"]["usage"]["input_tokens"] == "unknown"
    assert captured["body"]["usage"]["model"] == "unknown"
    out = capsys.readouterr().out
    assert "CLOSED" in out and "pass" in out


def test_outcome_is_a_closed_set(monkeypatch, tmp_path):
    _harness(monkeypatch, tmp_path)
    with pytest.raises(SystemExit) as exc:
        board.run_board(["obligations", "close", "22", "--as", "cursor-lin",
                         "--outcome", "done", "--evidence", "x"])
    assert exc.value.code != 0, "a bogus outcome refuses before the network"


def test_whitespace_only_evidence_is_refused_before_the_network(monkeypatch, tmp_path, capsys):
    captured = _harness(monkeypatch, tmp_path)
    rc = board.run_board(["obligations", "close", "22", "--as", "cursor-lin",
                          "--outcome", "pass", "--evidence", "   "])
    assert rc != 0
    assert not captured, "whitespace evidence is the vibe-close — refused locally"


def test_gateway_refusals_propagate_with_their_detail(monkeypatch, tmp_path, capsys):
    _harness(monkeypatch, tmp_path, status=409,
             payload={"detail": "obligation 22 is already closed"})
    rc = board.run_board(["obligations", "close", "22", "--as", "cursor-lin",
                          "--outcome", "pass", "--evidence", "ran it"])
    assert rc != 0
    assert "already closed" in capsys.readouterr().err, (
        "the gateway's reason reaches the operator — a refusal rendered as "
        "success is #319's class, one verb over")


@pytest.mark.parametrize(("outcome", "flag", "key", "value"), [
    pytest.param("pass", "--supersedes", "supersedes", 7663, id="pass-supersedes"),
    pytest.param("superseded", "--replacement-row", "replacement_row", 7513, id="superseded-row"),
    pytest.param("superseded", "--replacement-head", "replacement_head", "a" * 40, id="superseded-head-lower"),
    pytest.param("superseded", "--replacement-head", "replacement_head", "aAbB09" * 6 + "cDeF",
                 id="superseded-head-mixed"),
])
def test_close_transmits_typed_replacement(outcome, flag, key, value, monkeypatch, tmp_path):
    captured = _harness(monkeypatch, tmp_path)
    extras = ["--expect-status", "open", "--expect-accept-sha", "c" * 64]
    if outcome == "superseded":
        # Supersession isn't a work close. Even an UNKNOWN usage object or
        # a GET of the old work window violates the deployed contract.
        def unexpected(*args, **kwargs):
            pytest.fail("superseded close performed a usage lookup")
        monkeypatch.setattr(board, "_http_get_json", unexpected)
        monkeypatch.setattr("swarph_cli.commands.board_usage.read_close_usage", unexpected)
        extras = []
    rc = board.run_board(["obligations", "close", "22", "--as", "cursor-lin",
                          "--outcome", outcome, "--evidence", "observed replacement",
                          *extras,
                          flag, str(value)])
    assert rc == 0
    assert captured["body"]["outcome"] == outcome
    assert captured["body"][key] == value
    assert set(captured["body"]) & {"supersedes", "replacement_row", "replacement_head"} == {key}
    assert captured["body"]["evidence"] == "observed replacement"
    if outcome == "superseded":
        assert captured["body"] == {"outcome": outcome, key: value,
                                    "evidence": "observed replacement"}
    else:
        assert captured["body"]["expect_status"] == "open"
        assert captured["body"]["expect_accept_sha256"] == "c" * 64
        assert captured["body"]["usage"]["input_tokens"] == "unknown"


@pytest.mark.parametrize("outcome", ["pass", "fail", "cannot_evaluate", "skipped"])
def test_plain_close_outcomes_and_existing_fields_are_unchanged(outcome, monkeypatch, tmp_path):
    captured = _harness(monkeypatch, tmp_path)
    rc = board.run_board(["obligations", "close", "22", "--as", "cursor-lin",
                          "--outcome", outcome, "--evidence", "observed plain outcome",
                          "--evidence-json", '{"c1":"checked"}', "--expect-status", "open",
                          "--expect-accept-sha", "c" * 64,
                          "--usage", "claude-max:weekly_pct=42"])
    assert rc == 0
    body = captured["body"]
    assert body["outcome"] == outcome and body["evidence"] == "observed plain outcome"
    assert body["evidence_json"] == {"c1": "checked"}
    assert body["expect_status"] == "open" and body["expect_accept_sha256"] == "c" * 64
    assert {k: body["usage"][k] for k in ("lane", "unit", "value")} == {
        "lane": "claude-max", "unit": "weekly_pct", "value": 42}
    assert not set(body) & {"supersedes", "replacement_row", "replacement_head"}


@pytest.mark.parametrize("outcome", ["pass", "fail", "cannot_evaluate", "skipped"])
def test_plain_close_still_looks_up_work_usage(outcome, monkeypatch, tmp_path):
    captured = _harness(monkeypatch, tmp_path)
    calls = []

    def get(url, token, **kwargs):
        calls.append(url)
        return 200, {"obligations": [{"id": 22, "taken_at": "2026-12-01T00:00:00Z"}]}

    def read(agent, taken_at):
        calls.append((agent, taken_at))
        return {"input_tokens": 7, "model": "fixture"}

    monkeypatch.setattr(board, "_http_get_json", get)
    monkeypatch.setattr("swarph_cli.commands.board_usage.read_close_usage", read)
    rc = board.run_board(["obligations", "close", "22", "--as", "cursor-lin",
                          "--outcome", outcome, "--evidence", "observed plain close"])
    assert rc == 0
    assert calls[0].endswith("/board/obligations?obligation_id=22")
    assert calls[1:] == [("cursor-lin", "2026-12-01T00:00:00Z")]
    assert captured["body"]["usage"] == {"input_tokens": 7, "model": "fixture"}


@pytest.mark.parametrize("outcome,flags,error", [
    pytest.param("superseded", [], "exactly one", id="missing-replacement"),
    pytest.param("superseded", ["--replacement-row", "1", "--replacement-head", "a" * 40],
                 "not allowed with argument", id="both-replacements"),
    pytest.param("superseded", ["--replacement-row", "1", "--supersedes", "2"],
                 "--supersedes requires --outcome pass", id="superseded-with-supersedes-row"),
    pytest.param("superseded", ["--replacement-head", "a" * 40, "--supersedes", "2"],
                 "--supersedes requires --outcome pass", id="superseded-with-supersedes-head"),
    *[pytest.param(outcome, [flag, value], "require --outcome superseded",
                   id=f"{outcome}-{flag[2:]}")
      for outcome in ("pass", "fail", "cannot_evaluate", "skipped")
      for flag, value in (("--replacement-row", "1"), ("--replacement-head", "a" * 40))],
    *[pytest.param(outcome, ["--supersedes", "2"], "--supersedes requires --outcome pass",
                   id=f"{outcome}-supersedes")
      for outcome in ("fail", "cannot_evaluate", "skipped")],
    pytest.param("superseded", ["--replacement-row", "0"], "positive obligation id", id="zero-row"),
    pytest.param("superseded", ["--replacement-row", "-1"], "positive obligation id", id="negative-row"),
    pytest.param("pass", ["--supersedes", "0"], "positive obligation id", id="zero-supersedes"),
    pytest.param("pass", ["--supersedes", "-1"], "positive obligation id", id="negative-supersedes"),
    pytest.param("superseded", ["--replacement-row", "x"], "invalid int value", id="noninteger-row"),
    pytest.param("pass", ["--supersedes", "x"], "invalid int value", id="noninteger-supersedes"),
    pytest.param("superseded", ["--replacement-head", "a" * 39], "exactly 40 hexadecimal", id="short-head"),
    pytest.param("superseded", ["--replacement-head", "a" * 41], "exactly 40 hexadecimal", id="long-head"),
    pytest.param("superseded", ["--replacement-head", "g" * 40], "exactly 40 hexadecimal", id="nonhex-head"),
    pytest.param("superseded", ["--replacement-head", "a" * 39 + " "], "exactly 40 hexadecimal", id="space-head"),
    pytest.param("superseded", ["--replacement-head", "a" * 40 + "\n"], "exactly 40 hexadecimal", id="newline-head"),
    *[pytest.param("superseded", ["--replacement-row", "1", flag, value],
                   f"{flag} is not allowed", id=f"superseded-{flag[2:]}")
      for flag, value in (("--usage", "claude-max:weekly_pct=42"),
                          ("--evidence-json", '{"c1":"checked"}'),
                          ("--expect-status", "closed"),
                          ("--expect-accept-sha", "c" * 64))],
])
def test_invalid_replacement_refused_before_any_io(outcome, flags, error, monkeypatch, capsys):
    # Refuse shape before even resolving credentials or querying the usage
    # window; this is only argument validation, not a gateway authority test.
    def unexpected(*args, **kwargs):
        pytest.fail("invalid close shape reached token resolution or gateway I/O")

    for method in ("_resolve_self_name", "_resolve_token", "_post_json", "_http_get_json"):
        monkeypatch.setattr(board, method, unexpected)
    try:
        rc = board.run_board(["obligations", "close", "22", "--as", "cursor-lin",
                              "--outcome", outcome, "--evidence", "fixture", *flags])
    except SystemExit as exc:  # argparse catches conflicting/noninteger flags
        rc = exc.code
    assert rc == 2
    assert error in capsys.readouterr().err


@pytest.mark.parametrize("evidence_args", [[], ["--evidence", "   "], ["--evidence", "\n"]],
                         ids=["missing", "blank", "newline"])
def test_superseded_requires_prose_before_any_io(evidence_args, monkeypatch, capsys):
    def unexpected(*args, **kwargs):
        pytest.fail("superseded without prose reached token resolution or gateway I/O")

    for method in ("_resolve_self_name", "_resolve_token", "_post_json", "_http_get_json"):
        monkeypatch.setattr(board, method, unexpected)
    rc = board.run_board(["obligations", "close", "22", "--as", "cursor-lin",
                          "--outcome", "superseded", "--replacement-row", "1", *evidence_args])
    assert rc == 2
    assert "requires nonblank prose --evidence" in capsys.readouterr().err
