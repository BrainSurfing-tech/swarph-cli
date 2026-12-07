"""Fixture gateway only: the committed card response is the version authority."""
import json
from urllib.parse import urlsplit

import pytest

from swarph_cli.commands import board, dev_extract


class Gateway:
    """Keep actual card writes separate from keyed and unkeyed message attempts."""

    def __init__(self):
        self.card = dict(id=19, project_id=9, assignee="reader", thread_uuid="t-19",
                         stage="proposed", body_version=1, title="Example",
                         body="first_body", created_at="2026-10-12T08:00:00Z")
        self.committed = None
        self.next_body = None
        self.fail_post = None
        self.fail_write = False
        self.messages = {}
        self.keyed = []
        self.unkeyed = []
        self.extracted = []
        self.legacy_posts = []

    def get(self, url, *_args, **_kw):
        path = urlsplit(url).path
        if path == "/board/cards/19":
            return 200, self.card.copy()
        if path == "/board/cards/19/thread":
            # Empty read even after a successful insert: concurrent callers can
            # both see this state. Only the server's keyed insert arbitrates.
            return 200, {"messages": self.legacy_posts.copy()}
        if path == "/board/cards":
            return 200, {"cards": []}
        if path == "/board/projects":
            return 200, {"projects": [{"id": 9, "slug": "fixture"}]}
        if path == "/peers/elector/grants":
            return 200, {"peer": "elector", "groups": [], "grants": []}
        return 404, {"detail": "unknown fixture route"}

    def post(self, url, payload, *_args, **_kw):
        path = urlsplit(url).path
        if path == "/board/cards":
            if self.fail_write:
                return 403, {"detail": "card write refused"}
            self.card.update(title=payload["title"], body=payload["body"])
            self.committed = self.card.copy()
            return 200, self.committed.copy()
        if path == "/board/cards/19/posts":
            self.keyed.append(payload.copy())
            if self.fail_post:
                return self.fail_post, {"detail": "post unavailable"}
            key = payload["idempotency_key"]
            return 200, self.messages.setdefault(key, dict(payload, id=1 + len(self.messages)))
        # Older gateways can accept POST /messages and ignore an unknown field.
        self.unkeyed.append(path)
        return 200, {"id": 901}

    def patch(self, url, payload, *_args, **_kw):
        assert urlsplit(url).path == "/board/cards/19"
        if self.fail_write:
            return 403, {"detail": "card write refused"}
        changed = "body" in payload and self.card["body"] != payload["body"]
        if changed:
            self.card["body_version"] += 1
        self.card.update({k: v for k, v in payload.items() if k in self.card})
        self.committed = self.card.copy()
        if "body" in payload:
            self.committed["body_changed"] = changed
        if self.next_body is not None:  # someone else edits immediately after the write
            self.card.update(body_version=self.card["body_version"] + 1, body=self.next_body)
        return 200, self.committed.copy()


@pytest.fixture
def gw(monkeypatch, tmp_path):
    server = Gateway()
    monkeypatch.setattr(board, "_resolve_self_name", lambda *_a, **_k: "elector")
    monkeypatch.setattr(board, "_resolve_self_with_source", lambda *_a, **_k: ("elector", "--as"))
    monkeypatch.setattr(board, "_resolve_token", lambda *_a, **_k: "fixture")
    monkeypatch.setattr(board, "_post_json", server.post)
    monkeypatch.setattr(board, "_patch_json", server.patch)
    monkeypatch.setattr(board, "_http_get_json", server.get)
    monkeypatch.setenv("SWARPH_TIMELINE", str(tmp_path / "timeline.md"))
    original = dev_extract.build_extract

    def build(**kwargs):
        # Keep rendering, entitlement and the real extract path. Never inspect a
        # machine's index or private documentation, even on a developer's box.
        server.extracted.append(kwargs["card"].copy())
        kwargs.update(index_path=str(tmp_path / "no-index"), fed_docs_db=str(tmp_path / "no-docs"),
                      fed_report=str(tmp_path / "no-report"), structurizr_ws=str(tmp_path / "no-ws"),
                      card_allowlist={})
        return original(**kwargs)

    monkeypatch.setattr(dev_extract, "build_extract", build)
    return server


ADD = ["cards", "add", "--title", "Example", "--body", "first_body", "--project", "9", "--json"]
EDIT = ["cards", "edit", "19"]


def test_add_then_respec_posts_once_per_committed_revision(gw, capsys):
    for args, version in ((ADD, 1), (EDIT + ["--body", "second_body", "--json"], 2)):
        assert board.run_board(args) == 0
        assert json.loads(capsys.readouterr().out) == gw.committed
        post = gw.messages[f"bibliography:v{version}"]
        assert post["content"].splitlines()[0] == f"bibliography v{version}"
        assert (post["to_node"], post["thread_id"]) == ("reader", "t-19")
    assert board.run_board(EDIT + ["--title", "Renamed"]) == 0
    assert board.run_board(EDIT + ["--body", "second_body"]) == 0
    assert [p["idempotency_key"] for p in gw.keyed] == ["bibliography:v1", "bibliography:v2"]
    assert not gw.unkeyed


def test_manual_and_auto_retry_use_same_atomic_key_when_both_read_empty_thread(gw):
    assert board.run_board(ADD) == 0
    assert board.run_board(["cards", "dev-extract", "--card", "19"]) == 0
    assert [p["idempotency_key"] for p in gw.keyed] == ["bibliography:v1"] * 2
    assert len(gw.messages) == 1
    assert not gw.unkeyed


def test_existing_unkeyed_heading_is_not_reposted_on_manual_run(gw):
    gw.legacy_posts.append({"content": "# bibliography v1\nLegacy record"})
    assert board.run_board(["cards", "dev-extract", "--card", "19"]) == 0
    assert not gw.keyed and not gw.unkeyed


@pytest.mark.parametrize("http_status", [404, 405, 503])
def test_card_write_succeeds_if_post_fails_with_no_unguarded_fallback(gw, capsys, http_status):
    gw.fail_post = http_status
    assert board.run_board(ADD) == 0
    output = capsys.readouterr()
    assert json.loads(output.out) == gw.committed
    assert len(output.err.strip().splitlines()) == 1
    assert "bibliograph" in output.err.lower()
    assert not gw.messages and not gw.unkeyed


def test_failed_card_write_does_not_attempt_a_bibliography(gw):
    gw.fail_write = True
    assert board.run_board(ADD) != 0
    assert not gw.extracted and not gw.keyed and not gw.unkeyed


def test_extract_error_keeps_card_and_retry_does_not_renumber_next_revision(
        gw, monkeypatch, capsys):
    def broken(**kwargs):
        raise OSError("broken fixture\nsecond detail line")

    with monkeypatch.context() as m:
        m.setattr(dev_extract, "build_extract", broken)
        assert board.run_board(ADD) == 0
    result = capsys.readouterr()
    assert json.loads(result.out) == gw.committed
    assert len(result.err.strip().splitlines()) == 1
    assert "bibliograph" in result.err.lower()
    assert not gw.messages and not gw.unkeyed
    assert board.run_board(EDIT + ["--body", "second_body"]) == 0
    assert list(gw.messages) == ["bibliography:v2"]


def test_later_edit_does_not_replace_committed_body_or_version(gw):
    gw.next_body = "third_body"
    assert board.run_board(EDIT + ["--body", "second_body"]) == 0
    assert gw.card["body_version"] == 3
    assert [c["body"] for c in gw.extracted] == ["second_body"]
    assert list(gw.messages) == ["bibliography:v2"]
    assert gw.messages["bibliography:v2"]["content"].splitlines()[0] == "bibliography v2"


def test_change_detection_uses_committed_patch_not_stale_preimage(gw, monkeypatch):
    def competing_edit(*args, **kwargs):
        gw.card.update(body="other_editor", body_version=2)
        return gw.patch(*args, **kwargs)

    monkeypatch.setattr(board, "_patch_json", competing_edit)
    # Looked identical at GET, but under the gateway's write lock this IS a change.
    assert board.run_board(EDIT + ["--body", "first_body"]) == 0
    assert list(gw.messages) == ["bibliography:v3"]
