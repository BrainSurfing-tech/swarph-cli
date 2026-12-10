import io
import json
import os
import sys

import pytest

from swarph_cli.commands import mesh, triage


def finding(**fields):
    return {"source_organ": "data-health", "type": "drift", "confidence": None,
            "owner_hint": "not-the-owner", "item_id": "game:1",
            "evidence": {"path": "/srv/proofs/week-1.json", "finding_key": "late_feed"},
            **fields}


@pytest.fixture
def sensor_cli(tmp_path, monkeypatch):
    tmp_path = tmp_path.resolve()  # Some hosts expose the temp root through a symlink.
    owners = tmp_path / "owners.json"
    owners.write_text(json.dumps({"thresholds": {"data-health": 0.5, "zero": 0}, "owners": {
        k: {"owner": "gridiron"} for k in ("data-health", "other", "zero", "security", "stuck-work")}}))
    token = tmp_path / "fixture-token"
    token.write_text("fixture-token")
    state = tmp_path / "dm-state"
    source = tmp_path / "records.jsonl"
    cards, messages = [], []

    def get(url, token):
        path = url.removeprefix("http://fixture")
        if path == "/board/cards":
            return 200, {"cards": cards}
        if path == "/board/cards/21":
            return 200, {"thread_uuid": "thread-21"}
        if path == "/board/cards/21/thread":
            return 200, {"messages": messages}
        pytest.fail("unexpected board read: " + path)

    def post(url, payload, token):
        if url == "http://fixture/board/cards":
            cards.append(dict(payload, id=21))
            return 201, {"id": 21}
        assert url == "http://fixture/messages" and payload["thread_id"] == "thread-21"
        messages.append(payload)
        return 201, {"id": len(messages)}

    monkeypatch.setattr(mesh, "_http_get_json", get)
    monkeypatch.setattr(mesh, "_post_json", post)

    def run(*extra, path=None):
        return triage.run_triage_cmd(["--records-file", str(path if path is not None else source),
                                     "--owners-file", str(owners), "--as", "sensor-test",
                                     "--gateway", "http://fixture", "--token-file", str(token),
                                     "--state-file", str(state), *extra])

    return run, source, cards, messages, state


posix_path = pytest.mark.skipif(os.name != "posix", reason="descriptor-relative no-follow path input")


@posix_path
def test_routes_once_per_organ_item_and_keeps_pointers_off_accept(sensor_cli):
    run, source, cards, messages, state = sensor_cli
    source.write_text(json.dumps(finding()) + "\n" + json.dumps(finding(source_organ="other")))
    assert run() == run() == 0
    assert [c["title"] for c in cards] == ["gridiron triage"]
    assert [m["to_node"] for m in messages] == ["gridiron", "gridiron"]
    for msg in messages:
        accept, detail = msg["content"].splitlines()
        assert accept.startswith("ACCEPT ") and "week-1" not in accept and "late_feed" not in accept
        assert "/srv/proofs/week-1.json" in detail and "late_feed" in detail
        assert "null" in detail and "not-the-owner" not in msg["content"]
    assert not state.exists()


@pytest.mark.parametrize("bad", [
    pytest.param(finding(source_organ="other", confidence=0), id="numeric-without-threshold"),
    pytest.param(finding(extra=0), id="extra-key"),
    pytest.param(finding(evidence={"finding_key": "do this for me"}), id="free-text"),
    finding(source_organ="wrong"), finding(source_organ="stuck-work"), finding(source_organ="security"),
    finding(evidence={"payload": "no"}), finding(evidence={"path": "/srv/../private"}),
    finding(evidence={"path": "/a//b"}), finding(evidence={"path": "https://example.test/a"}),
    finding(evidence={"path": "a" * 256}), finding(evidence={"path": "word with space"}),
    finding(evidence={"line": True}), finding(evidence={"line": -1}), finding(evidence={"row_id": {}}),
    finding(evidence={"finding_key": "x"*129}), finding(confidence=True), finding(confidence=1.1),
    finding(confidence=float("nan")), finding(item_id="x"*201), finding(type="two words"),
    finding(owner_hint=[]), {k: v for k, v in finding().items() if k != "owner_hint"},
    b"not-json", b"", b"\xff", b'{"a":1,"a":2}',
    json.dumps(finding()).replace('"confidence": null', '"confidence": 1, "confidence": null').encode(),
])
def test_bad_second_line_refuses_whole_batch(sensor_cli, monkeypatch, capsys, bad):
    run, _, cards, messages, state = sensor_cli
    data = json.dumps(finding()).encode() + b"\n" + (
        bad if isinstance(bad, bytes) else json.dumps(bad).encode()) + b"\n"
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    assert run(path="-") != 0
    err = capsys.readouterr().err
    assert "line 2" in err and "do this for me" not in err
    assert not cards and not messages and not state.exists()


@posix_path
@pytest.mark.parametrize("case", ["file-limit", "leaf-link", "parent-link", "directory", "fifo"])
def test_unsafe_input_writes_nothing(sensor_cli, case):
    run, source, cards, messages, state = sensor_cli
    data = json.dumps(finding()).encode() + b"\n"
    source.write_bytes(data)
    path = source.parent / "input"
    if case == "file-limit":
        source.write_bytes(data + b" " * (1024*1024))
        path = source
    elif case == "leaf-link":
        path.symlink_to(source)
    elif case == "parent-link":
        path.symlink_to(source.parent, target_is_directory=True)
        path = path / source.name
    elif case == "directory":
        path.mkdir()
    else:
        os.mkfifo(path)
    assert run(path=path) != 0
    assert not cards and not messages and not state.exists()


def test_stdin_dry_run_and_size_cap(sensor_cli, monkeypatch, capsys):
    run, _, cards, messages, state = sensor_cli
    data = (json.dumps(finding(confidence=.8)) + "\n").encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    assert run("--dry-run", path="-") == 0
    out = capsys.readouterr().out
    assert "gridiron" in out and "0.8" in out and "not-the-owner" not in out
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data + b" " * (1024*1024))))
    assert run(path="-") != 0
    assert not cards and not messages and not state.exists()


def test_benign_footer_and_cap_through_stdin(sensor_cli, monkeypatch, capsys):
    run, _, cards, messages, state = sensor_cli
    data = [finding(type="confident-benign")] + [finding(item_id=f"id-{i}") for i in range(11)]
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(
        "\n".join(map(json.dumps, data)).encode())))
    assert run("--json", path="-") == 0
    summary = json.loads(capsys.readouterr().out)
    assert (summary["appended"], summary["overflow"], summary["footer"]["confident_benign"]) == (10, 1, 1)
    assert len(cards) == 1 and len(messages) == 10 and not state.exists()


@pytest.mark.parametrize("organ,confidence,action", [
    ("other", None, "route"), ("data-health", 0.01, "split"), ("data-health", 0.5, "route"),
    ("data-health", 0.9, "route"), ("zero", 0, "route"),
])
def test_external_threshold_routes_rules_ties_and_models(sensor_cli, monkeypatch, capsys,
                                                        organ, confidence, action):
    run, _, cards, messages, state = sensor_cli
    data = json.dumps(finding(source_organ=organ, confidence=confidence)).encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    assert run("--dry-run", "--json", path="-") == 0
    assert json.loads(capsys.readouterr().out)["routes"][0]["action"] == action
    assert not cards and not messages
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    assert run("--json", path="-") == 0
    result = json.loads(capsys.readouterr().out)
    assert result["footer"]["split"] == ({organ: 1} if action == "split" else {})
    assert len(cards) == len(messages) == result["appended"] == int(action == "route")
    assert not state.exists()


@pytest.mark.parametrize("kind", ["benign", "confident-benign"])
@pytest.mark.parametrize("confidence,action", [(None, "footer"), (0.01, "split"), (0.5, "footer")])
def test_external_benign_sample_requires_qualified_label(sensor_cli, monkeypatch, capsys,
                                                       kind, confidence, action):
    run, _, cards, messages, state = sensor_cli
    marker = "ghp_" + "Z" * 36
    data = json.dumps(finding(type=kind, confidence=confidence,
                              evidence={"path": "/proofs/" + marker, "finding_key": "late_feed"})).encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    assert run("--dry-run", "--json", path="-") == 0
    assert json.loads(capsys.readouterr().out)["routes"][0]["action"] == action
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    assert run("--json", path="-") == 0
    footer = json.loads(capsys.readouterr().out)["footer"]
    assert not cards and not messages and not state.exists()
    if action == "split":
        assert footer["split"] == {"data-health": 1}
        assert footer["confident_benign"] == 0 and not footer["benign_sample"]
    else:
        assert footer["confident_benign"] == 1 and not footer["split"]
        sample, = footer["benign_sample"]
        assert "game:1" in sample and "late_feed" in sample and "/proofs/" in sample
        assert marker not in sample and "REDACTED" in sample


@pytest.mark.parametrize("fail_at", ["/board/cards", "/board/cards/21/thread"])
def test_unreadable_board_never_creates_a_second_row_or_item(sensor_cli, monkeypatch, fail_at):
    run, _, cards, messages, state = sensor_cli
    data = json.dumps(finding()).encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    assert run(path="-") == 0
    real_get = mesh._http_get_json
    monkeypatch.setattr(mesh, "_http_get_json", lambda url, tok:
                        (503, {}) if url.endswith(fail_at) else real_get(url, tok))
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    assert run(path="-") != 0
    assert len(cards) == len(messages) == 1 and not state.exists()


def test_stored_pointer_and_accept_never_contain_secret_shaped_identifiers(sensor_cli, monkeypatch):
    run, _, _, messages, _ = sensor_cli
    marker = "ghp_" + "Z" * 36
    data = json.dumps(finding(type=marker, evidence={"path": "/logs/" + marker})).encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    monkeypatch.setenv("SWARPH_REDACT_OPTOUT", "1")
    assert run(path="-") == 0
    assert marker not in messages[0]["content"] and "REDACTED" in messages[0]["content"]
