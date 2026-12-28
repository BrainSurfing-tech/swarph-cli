"""Tests for ``swarph ratify --insider`` (card #1447, obligation #10586)."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request

import pytest

from swarph_cli.commands import ratify
from swarph_cli.redact import encode_outbound_json


class _FakeResponse:
    def __init__(self, status: int, body: dict):
        self.status = status
        self._raw = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def _urlopen_factory(scripted: list[tuple[int, dict]]):
    """Return a fake ``urllib.request.urlopen`` that records every Request."""
    captured: list[urllib.request.Request] = []
    it = iter(scripted)

    def fake_urlopen(req, timeout=10):
        captured.append(req)
        status, body = next(it)
        if status >= 400:
            raise urllib.error.HTTPError(
                req.full_url,
                status,
                f"HTTP {status}",
                hdrs=None,
                fp=io.BytesIO(json.dumps(body).encode("utf-8")),
            )
        return _FakeResponse(status, body)

    return fake_urlopen, captured


def _setup_env(monkeypatch) -> None:
    monkeypatch.setenv("MESH_GATEWAY_TOKEN", "tok")
    monkeypatch.setenv("SWARPH_WITNESS", "lab-ovh")


def _audit_ok(peer: str = "test-peer", reason: str = "r") -> tuple[int, dict]:
    return (
        200,
        {
            "peer": peer,
            "ratifications": [
                {"id": 99, "ratified_by": "lab-ovh", "reason": reason}
            ],
        },
    )


def test_ratify_insider_sends_true_and_reports_insider(monkeypatch, capsys):
    _setup_env(monkeypatch)
    fake_urlopen, captured = _urlopen_factory(
        [
            (200, {"name": "lab-ovh", "ratified": True}),
            (200, {"name": "test-peer", "ratified": False}),
            (
                200,
                {
                    "name": "test-peer",
                    "ratified": True,
                    "ratified_at": "2026-12-28T10:00:00Z",
                    "ratified_by": "lab-ovh",
                    "insider": True,
                },
            ),
            _audit_ok(),
        ]
    )
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    rc = ratify.run_ratify(
        [
            "test-peer",
            "--reason",
            "r",
            "--insider",
            "--gateway",
            "http://gw.test:8788",
        ]
    )
    assert rc == 0

    patch_req = next(r for r in captured if r.get_method() == "PATCH")
    expected_bytes = encode_outbound_json(
        {
            "ratified": True,
            "ratified_by": "lab-ovh",
            "reason": "r",
            "insider": True,
        },
        caller="ratify._http_json",
    )
    assert patch_req.data == expected_bytes
    assert json.loads(patch_req.data.decode("utf-8"))["insider"] is True

    out = capsys.readouterr().out
    assert "insider=true" in out
    assert "ratification complete" in out


def test_ratify_without_insider_outbound_bytes_unchanged_and_reports_false(
    monkeypatch, capsys
):
    _setup_env(monkeypatch)
    fake_urlopen, captured = _urlopen_factory(
        [
            (200, {"name": "lab-ovh", "ratified": True}),
            (200, {"name": "test-peer", "ratified": False}),
            (
                200,
                {
                    "name": "test-peer",
                    "ratified": True,
                    "ratified_at": "2026-12-28T10:00:00Z",
                    "ratified_by": "lab-ovh",
                    "insider": False,
                },
            ),
            _audit_ok(),
        ]
    )
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    rc = ratify.run_ratify(
        ["test-peer", "--reason", "r", "--gateway", "http://gw.test:8788"]
    )
    assert rc == 0

    patch_req = next(r for r in captured if r.get_method() == "PATCH")
    expected_bytes = encode_outbound_json(
        {"ratified": True, "ratified_by": "lab-ovh", "reason": "r"},
        caller="ratify._http_json",
    )
    assert patch_req.data == expected_bytes
    assert "insider" not in json.loads(patch_req.data.decode("utf-8"))

    out = capsys.readouterr().out
    assert "insider=false" in out
    assert "ratification complete" in out


def test_ratify_without_insider_reports_gateway_insider_true(
    monkeypatch, capsys
):
    _setup_env(monkeypatch)
    fake_urlopen, captured = _urlopen_factory(
        [
            (200, {"name": "lab-ovh", "ratified": True}),
            (200, {"name": "test-peer", "ratified": False}),
            (
                200,
                {
                    "name": "test-peer",
                    "ratified": True,
                    "ratified_at": "2026-12-28T10:00:00Z",
                    "ratified_by": "lab-ovh",
                    "insider": True,
                },
            ),
            _audit_ok(),
        ]
    )
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    rc = ratify.run_ratify(
        ["test-peer", "--reason", "r", "--gateway", "http://gw.test:8788"]
    )
    assert rc == 0

    patch_req = next(r for r in captured if r.get_method() == "PATCH")
    expected_bytes = encode_outbound_json(
        {"ratified": True, "ratified_by": "lab-ovh", "reason": "r"},
        caller="ratify._http_json",
    )
    assert patch_req.data == expected_bytes

    out = capsys.readouterr().out
    assert "insider=true" in out
    assert "ratification complete" in out


def test_ratify_without_insider_old_gateway_omits_key_succeeds(
    monkeypatch, capsys
):
    _setup_env(monkeypatch)
    fake_urlopen, _ = _urlopen_factory(
        [
            (200, {"name": "lab-ovh", "ratified": True}),
            (200, {"name": "test-peer", "ratified": False}),
            (
                200,
                {
                    "name": "test-peer",
                    "ratified": True,
                    "ratified_at": "2026-12-28T10:00:00Z",
                    "ratified_by": "lab-ovh",
                },
            ),
            _audit_ok(),
        ]
    )
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    rc = ratify.run_ratify(
        ["test-peer", "--reason", "r", "--gateway", "http://gw.test:8788"]
    )
    assert rc == 0

    out = capsys.readouterr().out
    assert "insider=false (not reported by gateway)" in out
    assert "ratification complete" in out


def test_ratify_insider_old_gateway_missing_key_fails(monkeypatch, capsys):
    _setup_env(monkeypatch)
    fake_urlopen, _ = _urlopen_factory(
        [
            (200, {"name": "lab-ovh", "ratified": True}),
            (200, {"name": "test-peer", "ratified": False}),
            (
                200,
                {
                    "name": "test-peer",
                    "ratified": True,
                    "ratified_at": "2026-12-28T10:00:00Z",
                    "ratified_by": "lab-ovh",
                },
            ),
        ]
    )
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    rc = ratify.run_ratify(
        [
            "test-peer",
            "--reason",
            "r",
            "--insider",
            "--gateway",
            "http://gw.test:8788",
        ]
    )
    assert rc != 0

    cap = capsys.readouterr()
    assert "not an insider: this gateway does not know the option" in cap.err
    assert "ratification complete" not in cap.out
    assert "ratification complete" not in cap.err


@pytest.mark.parametrize("insider_value", [False, 1, "true", None])
def test_ratify_insider_gateway_returns_non_true_fails(
    monkeypatch, capsys, insider_value
):
    _setup_env(monkeypatch)
    fake_urlopen, _ = _urlopen_factory(
        [
            (200, {"name": "lab-ovh", "ratified": True}),
            (200, {"name": "test-peer", "ratified": False}),
            (
                200,
                {
                    "name": "test-peer",
                    "ratified": True,
                    "ratified_at": "2026-12-28T10:00:00Z",
                    "ratified_by": "lab-ovh",
                    "insider": insider_value,
                },
            ),
        ]
    )
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    rc = ratify.run_ratify(
        [
            "test-peer",
            "--reason",
            "r",
            "--insider",
            "--gateway",
            "http://gw.test:8788",
        ]
    )
    assert rc != 0

    cap = capsys.readouterr()
    assert "not an insider" in cap.err
    assert "ratification complete" not in cap.out
    assert "ratification complete" not in cap.err


def test_ratify_insider_gateway_403_fails(monkeypatch, capsys):
    _setup_env(monkeypatch)
    fake_urlopen, _ = _urlopen_factory(
        [
            (200, {"name": "lab-ovh", "ratified": True}),
            (200, {"name": "test-peer", "ratified": False}),
            (403, {"detail": "group-admin authority required"}),
        ]
    )
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    rc = ratify.run_ratify(
        [
            "test-peer",
            "--reason",
            "r",
            "--insider",
            "--gateway",
            "http://gw.test:8788",
        ]
    )
    assert rc != 0

    cap = capsys.readouterr()
    assert "403" in cap.err
    assert "ratification complete" not in cap.out
    assert "ratification complete" not in cap.err
