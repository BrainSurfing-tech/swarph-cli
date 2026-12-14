"""Card #2050: an unreadable /peers skips the watchdog pass instead of guessing membership.

On 2026-12-14 the gateway stalled past the 5 s /peers timeout. The failed read made the
watched set every state directory, so mistral (retired, inbox from Sep 9) re-alerted on
each stall. Three cache designs failed plan-review (#9244, #9249, #9251). The bar agreed on
the card (post 124031, amended in DM 124007's successor 124034): with a gateway configured,
an inconclusive /peers read skips the pass (no scan, prune, write, or send); a valid
all-disabled listing is an authoritative set(); no gateway configured keeps the legacy
local behaviour."""
from __future__ import annotations

import io
import json
import urllib.error

import pytest

from swarph_cli.scripts import wake_watchdog as W


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _serve(monkeypatch, body=None, exc=None):
    def urlopen(req, timeout=None):
        if exc is not None:
            raise exc
        return _Resp(body if isinstance(body, bytes) else json.dumps(body).encode())
    monkeypatch.setattr(W.urllib.request, "urlopen", urlopen)


INCONCLUSIVE = [
    ("timeout", None, TimeoutError("timed out")),
    ("http", None, urllib.error.HTTPError("u", 502, "bad", {}, None)),
    ("urlerror", None, urllib.error.URLError("refused")),
    ("utf8", b"\xff\xfe", None),
    ("json", b"not json", None),
    ("shape", {"nope": 1}, None),
    ("raw-empty", [], None),
    ("empty-row", [{}], None),
    ("null-row", [None], None),
    ("partial", [{"name": "lab-ovh"}, {}], None),
    ("blank-name", [{"name": ""}], None),
    # plan-review #9256 F6
    ("whitespace-name", [{"name": "old"}, {"name": "  "}], None),
    ("padded-name", [{"name": " old"}], None),
    ("upper-name", [{"name": "Old"}], None),
    ("enabled-null", [{"name": "new", "enabled": None}], None),
    ("enabled-dict", [{"name": "new", "enabled": {}}], None),
    ("enabled-float", [{"name": "new", "enabled": 1.0}], None),
    ("enabled-word", [{"name": "new", "enabled": "yes"}], None),
    ("contradictory-duplicates", [{"name": "new", "enabled": 0}, {"name": "new", "enabled": 1}], None),
]


@pytest.mark.parametrize("label, body, exc", INCONCLUSIVE, ids=[c[0] for c in INCONCLUSIVE])
def test_an_inconclusive_read_raises_and_never_trims(monkeypatch, label, body, exc):
    _serve(monkeypatch, body, exc)
    with pytest.raises(W.PeersUnreadable):
        W.enabled_peer_names("http://gw", "")


def test_no_gateway_configured_keeps_the_legacy_local_behaviour():
    assert W.enabled_peer_names("", "") is None


def test_valid_rows_and_an_all_disabled_listing_are_authoritative(monkeypatch):
    _serve(monkeypatch, [{"name": "lab-ovh"}, {"name": "mistral", "enabled": 0}])
    assert W.enabled_peer_names("http://gw", "") == {"lab-ovh"}
    _serve(monkeypatch, {"peers": [{"name": "old", "enabled": False}]})
    assert W.enabled_peer_names("http://gw", "") == set()   # F2: a real answer, not a failure


def _cells(tmp_path, *names):
    for n in names:
        inbox = tmp_path / "state" / n / "mesh-sidecar" / "inbox.log"
        inbox.parent.mkdir(parents=True, exist_ok=True)
        inbox.write_text("")


def _main_env(monkeypatch, tmp_path):
    monkeypatch.setenv("SWARPH_STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(tmp_path / "wd.json"))
    monkeypatch.setenv("MESH_GATEWAY_URL", "http://gw")


def _forbid_effects(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a skipped pass reached a state write, scan or send")
    for name in ("save_state", "scan", "retain_registered", "enforce_writers", "mesh_send", "_unread_leg"):
        monkeypatch.setattr(W, name, refuse)


@pytest.mark.parametrize("label, body, exc", INCONCLUSIVE[:4], ids=[c[0] for c in INCONCLUSIVE[:4]])
def test_main_skips_the_pass_and_creates_nothing(monkeypatch, tmp_path, capsys, label, body, exc):
    _main_env(monkeypatch, tmp_path)
    _cells(tmp_path, "lab-ovh", "mistral")
    _serve(monkeypatch, body, exc)
    _forbid_effects(monkeypatch)
    assert W.main(["--as", "lab-ovh", "--escalate", "drop-on-meta-edge"]) == 0
    assert "wake_watchdog: peers unreadable; pass skipped" in capsys.readouterr().out
    assert not (tmp_path / "wd.json").exists()


def test_a_failed_reader_after_a_good_writer_leaves_its_state(monkeypatch, tmp_path):
    """(2)-(3): the failed pass finishes after the good one and must not touch its state."""
    _main_env(monkeypatch, tmp_path)
    _cells(tmp_path, "lab-ovh", "new")
    good = {"new": {"missing_since": 100.0}}
    (tmp_path / "wd.json").write_text(json.dumps(good))
    before = (tmp_path / "wd.json").stat()
    _serve(monkeypatch, None, TimeoutError("timed out"))
    _forbid_effects(monkeypatch)
    assert W.main(["--as", "lab-ovh", "--escalate", "drop-on-meta-edge"]) == 0
    after = (tmp_path / "wd.json").stat()
    assert json.loads((tmp_path / "wd.json").read_text()) == good
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_mistral_never_comes_back_on_a_stall(tmp_path):
    """A good read excludes and prunes it; a stall pass does nothing at all."""
    _cells(tmp_path, "lab-ovh", "mistral")
    cells = W.cells_under(tmp_path / "state")
    state = {"mistral": {"missing_since": 1.0}}
    assert set(W.retain_registered(cells, state, {"lab-ovh"})) == {"lab-ovh"}
    assert "mistral" not in state


def test_recovery_alerts_on_the_first_good_pass_after_the_stall(tmp_path):
    """(4): a still-enabled, still-unwatched cell that had a timer alerts once elapsed > GAP_SECONDS."""
    _cells(tmp_path, "new")
    cells = W.cells_under(tmp_path / "state")
    state = {}
    assert W.scan(W.retain_registered(cells, state, {"new"}), [], state, 100.0) == []
    # passes at 130 and 150 were skipped (stall): no state change at all
    assert "new" in W.scan(W.retain_registered(cells, state, {"new"}), [], state, 100.0 + W.GAP_SECONDS + 1)


def test_a_first_observation_after_the_stall_starts_its_own_timer(tmp_path):
    _cells(tmp_path, "late")
    cells = W.cells_under(tmp_path / "state")
    state = {}
    assert W.scan(W.retain_registered(cells, state, {"late"}), [], state, 500.0) == []  # no backdating


def test_supported_enabled_forms_and_identical_duplicates_still_parse(monkeypatch):
    rows = [{"name": "a-1"}, {"name": "b-2", "enabled": True}, {"name": "c-3", "enabled": 1},
            {"name": "d-4", "enabled": "true"}, {"name": "e-5", "enabled": "0"},
            {"name": "f-6", "enabled": False}, {"name": "a-1"}]
    _serve(monkeypatch, rows)
    assert W.enabled_peer_names("http://gw", "") == {"a-1", "b-2", "c-3", "d-4"}


def test_f7_an_incomplete_http_body_is_unreadable_and_main_skips(monkeypatch, tmp_path, capsys):
    """A real HTTPResponse: Content-Length 160, one body byte, then EOF (plan-review #9256 F7)."""
    import http.client
    import socket as _socket

    class _Sock:
        def __init__(self, data):
            self._f = io.BytesIO(data)

        def makefile(self, *a, **k):
            return self._f

    raw = b"HTTP/1.1 200 OK\r\nContent-Length: 160\r\nContent-Type: application/json\r\n\r\n["

    def urlopen(req, timeout=None):
        resp = http.client.HTTPResponse(_Sock(raw))
        resp.begin()
        return resp
    monkeypatch.setattr(W.urllib.request, "urlopen", urlopen)
    with pytest.raises(W.PeersUnreadable):
        W.enabled_peer_names("http://gw", "")
    _main_env(monkeypatch, tmp_path)
    _cells(tmp_path, "lab-ovh")
    _forbid_effects(monkeypatch)
    assert W.main(["--as", "lab-ovh", "--escalate", "drop-on-meta-edge"]) == 0
    assert "wake_watchdog: peers unreadable; pass skipped" in capsys.readouterr().out
    assert not (tmp_path / "wd.json").exists()
