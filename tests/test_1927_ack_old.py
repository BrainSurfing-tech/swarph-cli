"""Card #1927: the two public surfaces share an own-inbox, metadata-only operation."""
import asyncio
import json
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import pytest

from swarph_cli import local_proxy
from swarph_cli.commands import mesh, mcp_server
from swarph_cli.proxy_routes import route_for


def row(i, **updates):
    return dict(dict(id=i, from_node="sender", to_node="cell", channel=None, kind="fyi",
                     created_at="2026-12-01T10:00:00+00:00", read_at=None,
                     content="BODY-CANARY"), **updates)


@pytest.fixture(params=["cli", "mcp", "mcp-proxy", "cli-proxy"])
def client(request, monkeypatch, capsys, tmp_path):
    from swarph_cli import ack_old
    class Frozen(datetime):
        @classmethod
        def now(cls, tz):
            return datetime(2026, 12, 3, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(ack_old, "datetime", Frozen)
    state = {"rows": [], "who": {"peer": "cell", "is_root": False}, "posts": [], "gets": []}
    monkeypatch.setenv("SWARPH_SELF", "cell")
    monkeypatch.setenv("MESH_GATEWAY_URL", "http://fixture.invalid")
    monkeypatch.delenv("SWARPH_PROXY_SOCKET", raising=False)

    def wire(method, url, body=None):
        u = urlsplit(url)
        if method == "GET":
            state["gets"].append(u.path)
            if u.path == "/whoami":
                return 200, state["who"]
            assert u.path == "/messages"
            query = parse_qs(u.query)
            assert (query.get("to") or query.get("to_node")) == ["cell"]
            assert query["unread_only"][0].lower() == "true" and query["limit"] == ["1000"]
            return 200, {"messages": state["rows"]}
        assert (method, u.path) == ("POST", "/messages/read")
        ids = body["ids"]
        assert 0 < len(ids) <= 500
        state["posts"].append(ids)
        if "post" in state:
            return state["post"](ids)
        return 200, {"ids": ids, "skipped": []}

    monkeypatch.setattr(mesh, "_resolve_token", lambda *_: "test-placeholder")
    monkeypatch.setattr(mesh, "_http_get_json", lambda url, token: wire("GET", url))
    monkeypatch.setattr(mesh, "_post_json", lambda url, body, token: wire("POST", url, body))
    if "proxy" in request.param:
        monkeypatch.setenv("SWARPH_PROXY_SOCKET", str((tmp_path / "fake.sock").resolve()))
        monkeypatch.setattr(mesh, "_resolve_token", lambda *_: pytest.fail("direct credentials in proxy mode"))
        def proxy_call(path, verb, args):
            method, url, body = route_for(verb, args, "cell")
            status, payload = wire(method, url, body)
            return {"ok": status == 200, "status": status, "body": payload}
        monkeypatch.setattr(local_proxy, "call", proxy_call)

    def run(hours=None, *, live=False, questions=False):
        if request.param.startswith("cli"):
            args = ["ack", "--older-than", str(24 if hours is None else hours), "--json"]
            if live:
                args.append("--apply")
            if questions:
                args.append("--include-questions")
            rc = mesh.run_mesh(args)
            out = capsys.readouterr()
            assert "BODY-CANARY" not in out.err + out.out
            return json.loads(out.out) if out.out else {"error": out.err, "rc": rc}
        opts = {} if hours is None else dict(older_than_hours=hours)
        if live:
            opts["dry_run"] = False
        if questions:
            opts["include_questions"] = True
        if mcp_server.mcp is None:
            return mcp_server._dm_mark_read_old(**opts)
        response = asyncio.run(mcp_server.mcp.call_tool("swarph_dm_mark_read_old", opts))
        return response[1] if isinstance(response, tuple) else json.loads(response[0].text)
    return state, run


def test_preview_is_own_unread_dm_metadata_only(client):
    state, run = client
    state["rows"] = [row(1), row(2, kind="question"), row(3, to_node="other"),
                     row(4, channel="room"), row(5, read_at="yesterday"),
                     row(6, created_at="2999-01-01T00:00:00Z")]
    result = run()
    assert state["posts"] == []
    assert result["count"] == 1 and result["ids"] == [1]
    assert result["by_sender"] == {"sender": 1} and result["by_kind"] == {"fyi": 1}
    assert result["oldest"] == result["newest"] == "2026-12-01T10:00:00+00:00"
    assert result["partial"] is False
    assert "BODY-CANARY" not in json.dumps(result)


def test_strict_cutoff_question_opt_in_and_bad_metadata(client):
    state, run = client
    state["rows"] = [row(1, created_at="2026-12-03T09:00:00Z"),
                     row(2, created_at="2026-12-03T09:00:00.000001Z"),
                     row(3, kind="question", from_node="other", created_at="2026-12-03T09:59:59.999999+01:00"),
                     row(4, created_at="not a date"), row(5, created_at="2020-01-01T00:00:00"),
                     row(6), row(7, kind=None), row(True), row(9)]
    del state["rows"][-1]["read_at"]
    result = run(1, live=True, questions=True)
    assert state["posts"] == [[3, 6]]
    assert result["marked"] == [3, 6] and result["skipped"] == []
    assert result["oldest"] == "2026-12-01T10:00:00+00:00"
    assert result["newest"] == "2026-12-03T08:59:59.999999+00:00"
    assert result["by_kind"] == {"question": 1, "fyi": 1}
    assert result["by_sender"] == {"other": 1, "sender": 1}


def test_full_page_is_partial_in_both_modes_and_only_visible_ids_posted(client, capsys):
    state, run = client
    state["rows"] = [row(i) for i in range(1, 1000)] + [row(1000, kind="question")]
    preview = run()
    assert preview["partial"] and state["posts"] == []
    def post(ids):
        # A fresh delivery after the snapshot is never swept into its batches.
        state["rows"].append(row(2000, created_at="2026-12-03T10:00:00Z"))
        return 200, {"ids": ids[:-1], "skipped": ids[-1:]}
    state["post"] = post
    result = run(live=True)
    assert state["posts"] == [list(range(1, 501)), list(range(501, 1000))]
    assert preview["note"] == result["note"] == "page full: older unread may remain, run again"
    assert result["partial"] is True and result["count"] == 999
    assert result["skipped"] == [500, 999]
    assert result["marked"] == list(range(1, 500)) + list(range(501, 999))
    assert "BODY-CANARY" not in json.dumps(result) + capsys.readouterr().err


@pytest.mark.parametrize("hours", [0.99, -1])
def test_reject_floor_before_read_or_write(client, hours):
    state, run = client
    state["rows"] = [row(1)]
    assert "error" in run(hours, live=True)
    assert state["gets"] == state["posts"] == []


@pytest.mark.parametrize("who", [{"peer": "somebody-else", "is_root": False},
                                 {"peer": "cell", "is_root": True}, {"peer": "cell"}])
def test_identity_must_be_verified_before_read_or_write(client, who):
    state, run = client
    state.update(rows=[row(1)], who=who)
    assert "error" in run(live=True)
    assert state["gets"] == ["/whoami"] and state["posts"] == []


@pytest.mark.parametrize("bad_reply", [({"ids": [501], "skipped": [501]}, 200),
                                      ({"ids": [999], "skipped": []}, 200),
                                      ({"ids": [], "skipped": []}, 200),
                                      ({"detail": "BODY-CANARY"}, 503)])
def test_unconfirmed_batch_stops_without_retry_or_body(client, bad_reply):
    state, run = client
    state["rows"] = [row(i) for i in range(1, 502)]
    payload, status = bad_reply
    state["post"] = lambda ids: ((status, payload) if ids == [501]
                                 else (200, {"ids": ids, "skipped": []}))
    result = run(live=True)
    assert result["marked"] == list(range(1, 501)) and result["skipped"] == []
    assert "error" in result and "BODY-CANARY" not in json.dumps(result)
    assert state["posts"] == [list(range(1, 501)), [501]]


def test_age_must_be_finite_and_live_must_be_explicit_boolean():
    from swarph_cli.ack_old import mark_read_old
    for hours in (float("nan"), float("inf"), True, "1"):
        assert "error" in mark_read_old(hours)
    assert "error" in mark_read_old(dry_run=0)


def test_single_id_cannot_be_combined_with_bulk_flags():
    with pytest.raises(SystemExit):
        mesh.run_mesh(["ack", "4", "--older-than", "24", "--apply"])
    assert mesh.run_mesh(["ack", "4", "--apply"]) == 2
    assert mesh.run_mesh(["ack", "4", "--dry-run"]) == 2


def test_full_page_of_questions_does_not_claim_completion(client):
    state, run = client
    state["rows"] = [row(i, kind="question") for i in range(1, 1001)]
    result = run(live=True)
    assert result["count"] == 0 and result["ids"] == []
    assert result["oldest"] is result["newest"] is None
    assert result["partial"] and "older unread may remain" in result["note"]
    assert state["posts"] == []


def test_conflicting_duplicate_ids_abort_before_any_write(client):
    state, run = client
    state["rows"] = [row(1), row(1, to_node="someone-else")]
    assert "error" in run(live=True)
    assert state["posts"] == []
