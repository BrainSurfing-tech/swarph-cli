"""Opt-in, offline CLI contract against the pinned deployed gateway checkout.

The reference is not installed or modified. All services are in-process and
use freshly created fixture state and fixture credentials only.
"""
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlparse

import pytest


REFERENCE_HEAD = "ebdc9e43c9fec86921c30d1068e410997ac789dc"
REFERENCE_ENV = "SWARPH_CLI_GATEWAY_CONTRACT_REF"


def test_supersession_matches_deployed_gateway(tmp_path):
    checkout = os.environ.get(REFERENCE_ENV)
    if checkout is None:
        pytest.skip(f"set {REFERENCE_ENV} to the pinned local gateway checkout")
    ref = Path(checkout).resolve(strict=True)
    assert subprocess.check_output(
        ["git", "-C", str(ref), "rev-parse", "HEAD"], text=True
    ).strip() == REFERENCE_HEAD
    status_cmd = ["git", "-C", str(ref), "status", "--porcelain"]
    assert not subprocess.check_output(status_cmd, text=True).strip()

    # Do not inherit service URLs, credential variables or live path overrides.
    env = {k: v for k, v in os.environ.items()
           if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT",
                            "LANG", "LC_ALL", "TEMP", "TMP"}}
    env.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1",
               MESH_GATEWAY_TOKEN="test-token", MESH_SCHEMA_PATH=str(ref / "schema.sql"))
    for name, filename in {
        "MESH_DB_PATH": "mesh.db", "LANES_DB_PATH": "lanes.db",
        "LANE_AUDIT_PATH": "lane-audit.jsonl", "LANE_RESULTS_DIR": "lane-results",
        "LANE_CONTEXT_ROOT": "lane-context", "FLEET_AUDIT_PATH": "fleet-audit.jsonl",
        "GATEWAY_TIMELINE_DIR": "timeline", "MERCURY_ALERT_SPOOL": "mercury.log",
    }.items():
        env[name] = str(tmp_path / filename)
    try:
        result = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).resolve()), str(ref), str(tmp_path)],
            env=env, cwd=tmp_path, capture_output=True, text=True, timeout=90,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "HTTP 200; supersession_recorded=true" in result.stdout
    finally:
        assert not subprocess.check_output(status_cmd, text=True).strip()


def _run_fixture(ref, scratch):
    from unittest.mock import patch
    import urllib.request

    # All imports and configuration discovery are isolated from host/user state.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    sys.path.insert(0, str(ref))

    def unexpected(*args, **kwargs):
        raise AssertionError("the contract fixture must not perform external I/O")

    with patch.object(Path, "home", return_value=scratch), patch.object(
        urllib.request, "urlopen", unexpected
    ):
        import server
        from fastapi.testclient import TestClient
        from tests._591_helpers import card
        from tests.test_1475_card_read_grants import _peer_headers
        from swarph_cli.commands import board, board_usage

        # Do not enter the lifespan; no persistent server or background workers.
        with patch.object(server, "_github_current_pr_head", lambda _: None):
            client = TestClient(server.app, base_url="http://testserver")
            _, cid = card(client)
            asker = _peer_headers("science-claude")
            holder = _peer_headers("drop-on-meta-edge")

            def work_row(task):
                result = client.post(f"/board/cards/{cid}/ask", headers=asker, json={
                    "what": "fixture work", "accept": "PASS = checked | FAIL = missing",
                    "created_by": "science-claude", "step": "build",
                    "task": task, "holder": "drop-on-meta-edge",
                })
                assert result.status_code == 200, result.text
                oid = result.json()["id"]
                taken = client.post(f"/board/obligations/{oid}/take", headers=holder)
                assert taken.status_code == 200, taken.text
                return oid

            old = work_row("task:original")
            close = client.post(f"/board/obligations/{old}/close", headers=holder,
                                json={"outcome": "fail", "evidence": "fixture check failed"})
            assert close.status_code == 200, close.text
            replacement = work_row("task:rework")
            token_file = scratch / "fixture-token"
            token_file.write_text(asker["Authorization"].removeprefix("Bearer "), encoding="utf-8")
            seen = []

            def post(url, body, token, **kwargs):
                assert urlparse(url).path == f"/board/obligations/{old}/close"
                assert body == {"outcome": "superseded", "replacement_row": replacement,
                                "evidence": "record observed replacement"}
                response = client.post(urlparse(url).path, json=body,
                                       headers={"Authorization": f"Bearer {token}"})
                seen.append(response)
                return response.status_code, response.json()

            with patch.object(board, "_post_json", post), patch.object(
                board, "_http_get_json", unexpected
            ), patch.object(board_usage, "read_close_usage", unexpected):
                rc = board.run_board([
                    "obligations", "close", str(old), "--as", "science-claude",
                    "--gateway", "http://testserver", "--token-file", str(token_file),
                    "--outcome", "superseded", "--replacement-row", str(replacement),
                    "--evidence", "record observed replacement",
                ])
            assert rc == 0
            assert len(seen) == 1 and seen[0].status_code == 200, seen[0].text
            assert seen[0].json()["supersession_recorded"] is True
            assert seen[0].json()["close_outcome"] == "fail"
            print("HTTP 200; supersession_recorded=true")


if __name__ == "__main__":
    _run_fixture(Path(sys.argv[1]), Path(sys.argv[2]))
