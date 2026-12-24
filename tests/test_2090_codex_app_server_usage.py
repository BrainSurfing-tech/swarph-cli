"""Card #2090 — offline tests for Codex app-server usage reader & fallback.

Every test executes a fake Python script in ``tmp_path``; real ``codex`` is
never invoked.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import textwrap
from datetime import datetime, timezone
from pathlib import Path

import pytest

from swarph_cli.usage import codex as codex_reader

NOW = datetime(2026, 12, 23, 22, 0, 0, tzinfo=timezone.utc)
STALE_ROLLOUT_TS = "2026-01-15T10:00:00Z"


def _make_fake_codex(tmp_path: Path, body: str, name: str = "fake-codex") -> Path:
    script = tmp_path / name
    source = f"#!{sys.executable}\n" + textwrap.dedent(body).lstrip("\n")
    script.write_text(source, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script


def _write_stale_rollout(sessions_dir: Path, ts: str = STALE_ROLLOUT_TS) -> Path:
    day_dir = sessions_dir / "2026" / "01" / "15"
    day_dir.mkdir(parents=True, exist_ok=True)
    rollout = day_dir / "rollout-2026-01-15T10-00-00-stale.jsonl"
    record = {
        "timestamp": ts,
        "type": "event_msg",
        "payload": {
            "rate_limits": {
                "primary": {
                    "used_percent": 11.5,
                    "window_minutes": 300,
                    "resets_at": 1768489200,
                },
                "secondary": {
                    "used_percent": 42.0,
                    "window_minutes": 10080,
                    "resets_at": 1769076000,
                },
            }
        },
    }
    rollout.write_text(json.dumps(record) + "\n", encoding="utf-8")
    return rollout


def _assert_pid_reaped(pidfile: Path) -> None:
    assert pidfile.exists(), "fake-codex did not record its pid"
    pid = int(pidfile.read_text(encoding="utf-8").strip())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.skipif(
    os.name != "posix", reason="direct app-server reading is POSIX-only"
)
def test_app_server_happy_path_privacy_and_protocol(tmp_path: Path, capsys) -> None:
    log_path = tmp_path / "rpc.log"
    pid_path = tmp_path / "codex.pid"
    usage_dir = tmp_path / "usage"
    sessions_dir = tmp_path / "sessions"
    _write_stale_rollout(sessions_dir)

    sentinels = (
        "planted-acct-sentinel-001",
        "planted-credit-id-sentinel-002",
        "planted-upsell-sentinel-003",
        "planted@example.invalid",
        "planted-access-sentinel-004",
    )

    fake_codex = _make_fake_codex(
        tmp_path,
        f"""
        import json, os, sys
        from pathlib import Path

        Path({str(pid_path)!r}).write_text(str(os.getpid()), encoding="utf-8")
        log = {{"argv": sys.argv[1:], "env_marker": os.environ.get("SWARPH_TEST_ENV"), "methods": []}}

        def record(msg):
            log["methods"].append(msg.get("method"))
            Path({str(log_path)!r}).write_text(json.dumps(log), encoding="utf-8")

        init_msg = json.loads(sys.stdin.readline())
        record(init_msg)
        # Emit an interleaved notification + unrelated id before id=1 response.
        sys.stdout.write(json.dumps({{"method": "server/notice", "params": {{"ok": True}}}}) + "\\n")
        sys.stdout.write(json.dumps({{"id": 99, "result": {{"ignored": True}}}}) + "\\n")
        sys.stdout.write(json.dumps({{"id": init_msg["id"], "result": {{"serverInfo": {{"name": "fake"}}}}}}) + "\\n")
        sys.stdout.flush()

        notif = json.loads(sys.stdin.readline())
        record(notif)

        read_msg = json.loads(sys.stdin.readline())
        record(read_msg)
        # Deliver notification + response in a single write to test buffer carryover.
        chunk = (
            json.dumps({{"method": "account/updated", "params": {{}}}}) + "\\n"
            + json.dumps({{
                "id": read_msg["id"],
                "result": {{
                    "accountId": {sentinels[0]!r},
                    "email": {sentinels[3]!r},
                    "access_token": {sentinels[4]!r},
                    "rateLimitResetCredits": [{{"id": {sentinels[1]!r}, "remaining": 2}}],
                    "rateLimitUpsell": {sentinels[2]!r},
                    "rateLimits": {{
                        "accountId": {sentinels[0]!r},
                        "planType": "pro",
                        "primary": {{
                            "usedPercent": 23.5,
                            "windowDurationMins": 300,
                            "resetsAt": 1798081200,
                        }},
                        "secondary": {{
                            "usedPercent": 61,
                            "windowDurationMins": 10080,
                            "resetsAt": 1798668000,
                        }},
                    }},
                }},
            }}) + "\\n"
        )
        sys.stdout.write(chunk)
        sys.stdout.flush()
        """,
    )

    result = codex_reader.write_openai_json_with_app_server_strict(
        sessions_dir=sessions_dir,
        usage_dir=usage_dir,
        codex_bin=fake_codex,
        timeout=5.0,
        now=NOW,
        env={**os.environ, "SWARPH_TEST_ENV": "passed-through"},
    )

    assert result is not None
    assert result["rollout"] is None
    assert result["source"] == codex_reader.SOURCE_APP_SERVER
    target = usage_dir / "openai.json"
    assert Path(result["path"]) == target
    assert list(usage_dir.iterdir()) == [target]

    raw_doc = target.read_text(encoding="utf-8")
    doc = json.loads(raw_doc)
    assert set(doc.keys()) == {"provider", "source", "plan", "read_at", "windows"}
    assert doc["provider"] == "openai"
    assert doc["source"] == codex_reader.SOURCE_APP_SERVER
    assert doc["plan"] == "pro"
    assert doc["read_at"] == "2026-12-23T22:00:00Z"
    assert doc["windows"] == {
        "5h": {"used_percentage": 23.5, "resets_at": "2026-12-24T03:00:00Z"},
        "week": {"used_percentage": 61.0, "resets_at": "2026-12-30T22:00:00Z"},
    }
    assert result["windows"] == doc["windows"]

    log = json.loads(log_path.read_text(encoding="utf-8"))
    assert log["argv"] == ["app-server", "--stdio"]
    assert log["env_marker"] == "passed-through"
    assert log["methods"] == ["initialize", "initialized", "account/rateLimits/read"]

    captured = capsys.readouterr()
    for sentinel in sentinels:
        assert sentinel not in raw_doc
        assert sentinel not in repr(result)
        assert sentinel not in captured.out
        assert sentinel not in captured.err

    _assert_pid_reaped(pid_path)


@pytest.mark.skipif(
    os.name != "posix", reason="direct app-server reading is POSIX-only"
)
def test_app_server_rate_limits_by_limit_id_codex_fallback(tmp_path: Path) -> None:
    fake_codex = _make_fake_codex(
        tmp_path,
        """
        import json, sys

        init_msg = json.loads(sys.stdin.readline())
        sys.stdout.write(json.dumps({"id": init_msg["id"], "result": {}}) + "\\n")
        sys.stdout.flush()
        _ = sys.stdin.readline()
        read_msg = json.loads(sys.stdin.readline())
        sys.stdout.write(json.dumps({
            "id": read_msg["id"],
            "result": {
                "rateLimits": {
                    "planType": "ignored-plan",
                    "primary": {
                        "usedPercent": 10,
                        "windowDurationMins": 300,
                        "resetsAt": 1798081200,
                    },
                },
                "rateLimitsByLimitId": {
                    "codex": {
                        "planType": "plus",
                        "primary": {
                            "usedPercent": 15.5,
                            "windowDurationMins": 300,
                            "resetsAt": 1798081200,
                        },
                        "secondary": {
                            "usedPercent": 44.25,
                            "windowDurationMins": 10080,
                            "resetsAt": 1798668000,
                        },
                    }
                },
            },
        }) + "\\n")
        sys.stdout.flush()
        """,
    )

    doc = codex_reader.read_app_server_rate_limits(
        codex_bin=fake_codex,
        timeout=5.0,
        now=NOW,
    )
    assert doc is not None
    assert set(doc.keys()) == {"provider", "source", "plan", "read_at", "windows"}
    assert doc["plan"] == "plus"
    assert doc["windows"]["week"]["used_percentage"] == 44.25
    assert doc["windows"]["5h"]["used_percentage"] == 15.5


def test_app_server_rejects_invalid_plan_type_to_none(tmp_path: Path) -> None:
    doc = codex_reader._document_from_app_server_result(
        {
            "rateLimits": {
                "planType": "pro with spaces!",
                "primary": {
                    "usedPercent": 5,
                    "windowDurationMins": 10080,
                    "resetsAt": 1798668000,
                },
            }
        },
        answer_at=NOW,
    )
    assert doc is not None
    assert doc["plan"] is None


def test_method_allowlist_enforcement() -> None:
    assert codex_reader.ALLOWED_APP_SERVER_METHODS == (
        "initialize",
        "initialized",
        "account/rateLimits/read",
    )
    assert (
        "account/rateLimitResetCredit/consume"
        not in codex_reader.ALLOWED_APP_SERVER_METHODS
    )

    for forbidden in (
        "account/rateLimitResetCredit/consume",
        "account/read",
        "account/logout",
        "thread/start",
        "",
    ):
        with pytest.raises(ValueError, match="disallowed codex app-server method"):
            codex_reader._encode_app_server_message(forbidden, request_id=1)

    init_bytes = codex_reader._encode_app_server_message(
        "initialize",
        request_id=1,
        params={"clientInfo": {"name": "swarph-cli", "version": "0.1.0"}},
    )
    assert init_bytes.endswith(b"\n")
    assert json.loads(init_bytes.decode("utf-8")) == {
        "id": 1,
        "method": "initialize",
        "params": {"clientInfo": {"name": "swarph-cli", "version": "0.1.0"}},
    }

    notif_bytes = codex_reader._encode_app_server_message("initialized")
    assert notif_bytes == b'{"method":"initialized"}\n'


@pytest.mark.skipif(
    os.name != "posix", reason="direct app-server reading is POSIX-only"
)
@pytest.mark.parametrize(
    ("mode", "timeout"),
    [
        ("missing_bin", 5.0),
        ("exit_before_init_sqlite14", 5.0),
        ("exit_after_init_sqlite14", 5.0),
        ("timeout_sleep", 0.2),
        ("timeout_partial_line", 0.2),
        ("malformed_json", 5.0),
        ("non_utf8", 5.0),
        ("non_dict_json", 5.0),
        ("line_limit_exceeded", 5.0),
        ("init_error", 5.0),
        ("read_error", 5.0),
        ("read_non_dict_result", 5.0),
        ("missing_week_window", 5.0),
        ("missing_used_percent", 5.0),
        ("null_resets_at", 5.0),
    ],
)
def test_app_server_failures_fall_back_preserving_stale_rollout(
    tmp_path: Path,
    capsys,
    mode: str,
    timeout: float,
) -> None:
    sessions_dir = tmp_path / "sessions"
    usage_dir = tmp_path / "usage"
    rollout = _write_stale_rollout(sessions_dir)
    stderr_sentinel = "SQLITE_CODE_14_STDERR_SENTINEL_UNABLE_TO_OPEN_DB"
    pid_path = tmp_path / f"{mode}.pid"

    if mode == "missing_bin":
        codex_bin = tmp_path / "nonexistent-codex-bin"
    elif mode == "exit_before_init_sqlite14":
        codex_bin = _make_fake_codex(
            tmp_path,
            f"""
            import sys
            sys.stderr.write({stderr_sentinel!r} + " code 14\\n")
            sys.stderr.flush()
            sys.exit(1)
            """,
            name=f"fake-{mode}",
        )
    elif mode == "exit_after_init_sqlite14":
        codex_bin = _make_fake_codex(
            tmp_path,
            f"""
            import json, sys
            init_msg = json.loads(sys.stdin.readline())
            sys.stdout.write(json.dumps({{"id": init_msg["id"], "result": {{}}}}) + "\\n")
            sys.stdout.flush()
            _ = sys.stdin.readline()
            _ = sys.stdin.readline()
            sys.stderr.write({stderr_sentinel!r} + " code 14\\n")
            sys.stderr.flush()
            sys.exit(1)
            """,
            name=f"fake-{mode}",
        )
    elif mode == "timeout_sleep":
        codex_bin = _make_fake_codex(
            tmp_path,
            f"""
            import os, time
            from pathlib import Path
            Path({str(pid_path)!r}).write_text(str(os.getpid()), encoding="utf-8")
            time.sleep(30)
            """,
            name=f"fake-{mode}",
        )
    elif mode == "timeout_partial_line":
        codex_bin = _make_fake_codex(
            tmp_path,
            f"""
            import os, sys, time
            from pathlib import Path
            Path({str(pid_path)!r}).write_text(str(os.getpid()), encoding="utf-8")
            sys.stdout.write('{{"id":1,"res')
            sys.stdout.flush()
            time.sleep(30)
            """,
            name=f"fake-{mode}",
        )
    elif mode == "malformed_json":
        codex_bin = _make_fake_codex(
            tmp_path,
            f"""
            import os, sys
            from pathlib import Path
            Path({str(pid_path)!r}).write_text(str(os.getpid()), encoding="utf-8")
            sys.stdout.write("{{not valid json\\n")
            sys.stdout.flush()
            """,
            name=f"fake-{mode}",
        )
    elif mode == "non_utf8":
        codex_bin = _make_fake_codex(
            tmp_path,
            """
            import sys
            sys.stdout.buffer.write(b"\\xff\\xfe\\n")
            sys.stdout.buffer.flush()
            """,
            name=f"fake-{mode}",
        )
    elif mode == "non_dict_json":
        codex_bin = _make_fake_codex(
            tmp_path,
            """
            import sys
            sys.stdout.write("[1, 2, 3]\\n")
            sys.stdout.flush()
            """,
            name=f"fake-{mode}",
        )
    elif mode == "line_limit_exceeded":
        codex_bin = _make_fake_codex(
            tmp_path,
            f"""
            import json, sys
            for i in range({codex_reader._MAX_APP_SERVER_LINES + 5}):
                sys.stdout.write(json.dumps({{"method": "spam", "i": i}}) + "\\n")
            sys.stdout.write(json.dumps({{"id": 1, "result": {{}}}}) + "\\n")
            sys.stdout.flush()
            """,
            name=f"fake-{mode}",
        )
    elif mode == "init_error":
        codex_bin = _make_fake_codex(
            tmp_path,
            """
            import json, sys
            init_msg = json.loads(sys.stdin.readline())
            sys.stdout.write(json.dumps({"id": init_msg["id"], "error": {"code": -32000, "message": "boom"}}) + "\\n")
            sys.stdout.flush()
            """,
            name=f"fake-{mode}",
        )
    elif mode == "read_error":
        codex_bin = _make_fake_codex(
            tmp_path,
            """
            import json, sys
            init_msg = json.loads(sys.stdin.readline())
            sys.stdout.write(json.dumps({"id": init_msg["id"], "result": {}}) + "\\n")
            sys.stdout.flush()
            _ = sys.stdin.readline()
            read_msg = json.loads(sys.stdin.readline())
            sys.stdout.write(json.dumps({"id": read_msg["id"], "error": {"code": -32001, "message": "nope"}}) + "\\n")
            sys.stdout.flush()
            """,
            name=f"fake-{mode}",
        )
    elif mode == "read_non_dict_result":
        codex_bin = _make_fake_codex(
            tmp_path,
            """
            import json, sys
            init_msg = json.loads(sys.stdin.readline())
            sys.stdout.write(json.dumps({"id": init_msg["id"], "result": {}}) + "\\n")
            sys.stdout.flush()
            _ = sys.stdin.readline()
            read_msg = json.loads(sys.stdin.readline())
            sys.stdout.write(json.dumps({"id": read_msg["id"], "result": "bad"}) + "\\n")
            sys.stdout.flush()
            """,
            name=f"fake-{mode}",
        )
    elif mode == "missing_week_window":
        codex_bin = _make_fake_codex(
            tmp_path,
            """
            import json, sys
            init_msg = json.loads(sys.stdin.readline())
            sys.stdout.write(json.dumps({"id": init_msg["id"], "result": {}}) + "\\n")
            sys.stdout.flush()
            _ = sys.stdin.readline()
            read_msg = json.loads(sys.stdin.readline())
            sys.stdout.write(json.dumps({
                "id": read_msg["id"],
                "result": {
                    "rateLimits": {
                        "primary": {"usedPercent": 12, "windowDurationMins": 300, "resetsAt": 1798081200}
                    }
                },
            }) + "\\n")
            sys.stdout.flush()
            """,
            name=f"fake-{mode}",
        )
    elif mode == "missing_used_percent":
        codex_bin = _make_fake_codex(
            tmp_path,
            """
            import json, sys
            init_msg = json.loads(sys.stdin.readline())
            sys.stdout.write(json.dumps({"id": init_msg["id"], "result": {}}) + "\\n")
            sys.stdout.flush()
            _ = sys.stdin.readline()
            read_msg = json.loads(sys.stdin.readline())
            sys.stdout.write(json.dumps({
                "id": read_msg["id"],
                "result": {
                    "rateLimits": {
                        "primary": {"windowDurationMins": 10080, "resetsAt": 1798668000}
                    }
                },
            }) + "\\n")
            sys.stdout.flush()
            """,
            name=f"fake-{mode}",
        )
    else:
        assert mode == "null_resets_at"
        codex_bin = _make_fake_codex(
            tmp_path,
            """
            import json, sys
            init_msg = json.loads(sys.stdin.readline())
            sys.stdout.write(json.dumps({"id": init_msg["id"], "result": {}}) + "\\n")
            sys.stdout.flush()
            _ = sys.stdin.readline()
            read_msg = json.loads(sys.stdin.readline())
            sys.stdout.write(json.dumps({
                "id": read_msg["id"],
                "result": {
                    "rateLimits": {
                        "primary": {"usedPercent": 50, "windowDurationMins": 10080, "resetsAt": None}
                    }
                },
            }) + "\\n")
            sys.stdout.flush()
            """,
            name=f"fake-{mode}",
        )

    result = codex_reader.write_openai_json_with_app_server_strict(
        sessions_dir=sessions_dir,
        usage_dir=usage_dir,
        codex_bin=codex_bin,
        timeout=timeout,
        now=NOW,
    )

    assert result is not None
    expected_source = codex_reader.SOURCE + codex_reader.SOURCE_FALLBACK_NOTE
    assert result["rollout"] == str(rollout)
    assert result["source"] == expected_source

    raw_doc = (usage_dir / "openai.json").read_text(encoding="utf-8")
    doc = json.loads(raw_doc)
    assert doc["read_at"] == STALE_ROLLOUT_TS
    assert doc["source"] == expected_source
    assert doc["windows"]["week"]["used_percentage"] == 42.0

    captured = capsys.readouterr()
    assert stderr_sentinel not in raw_doc
    assert stderr_sentinel not in repr(result)
    assert stderr_sentinel not in captured.out
    assert stderr_sentinel not in captured.err

    if pid_path.exists():
        _assert_pid_reaped(pid_path)


def test_app_server_failure_with_empty_sessions_writes_nothing(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "empty-sessions"
    sessions_dir.mkdir()
    usage_dir = tmp_path / "usage"

    result = codex_reader.write_openai_json_with_app_server_strict(
        sessions_dir=sessions_dir,
        usage_dir=usage_dir,
        codex_bin=tmp_path / "missing-codex",
        timeout=1.0,
        now=NOW,
    )
    assert result is None
    assert not usage_dir.exists()


@pytest.mark.skipif(
    os.name != "posix", reason="direct app-server reading is POSIX-only"
)
def test_child_reaped_when_sigterm_ignored_on_timeout(tmp_path: Path) -> None:
    pid_path = tmp_path / "stubborn.pid"
    fake_codex = _make_fake_codex(
        tmp_path,
        f"""
        import os, signal, time
        from pathlib import Path

        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        Path({str(pid_path)!r}).write_text(str(os.getpid()), encoding="utf-8")
        while True:
            time.sleep(10)
        """,
    )

    doc = codex_reader.read_app_server_rate_limits(
        codex_bin=fake_codex,
        timeout=0.2,
        now=NOW,
    )
    assert doc is None
    _assert_pid_reaped(pid_path)


@pytest.mark.skipif(
    os.name != "posix", reason="direct app-server reading is POSIX-only"
)
def test_child_reaped_on_malformed_json_even_if_sleeping(tmp_path: Path) -> None:
    pid_path = tmp_path / "bad-sleeper.pid"
    fake_codex = _make_fake_codex(
        tmp_path,
        f"""
        import os, signal, sys, time
        from pathlib import Path

        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        Path({str(pid_path)!r}).write_text(str(os.getpid()), encoding="utf-8")
        sys.stdout.write("not-json\\n")
        sys.stdout.flush()
        while True:
            time.sleep(10)
        """,
    )

    doc = codex_reader.read_app_server_rate_limits(
        codex_bin=fake_codex,
        timeout=5.0,
        now=NOW,
    )
    assert doc is None
    _assert_pid_reaped(pid_path)


@pytest.mark.skipif(
    os.name != "posix", reason="direct app-server reading is POSIX-only"
)
def test_oserror_strict_propagates_and_wrapper_returns_none(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    _write_stale_rollout(sessions_dir)
    # Regular file where a directory is expected -> mkdir/write raises OSError.
    blocked_usage_dir = tmp_path / "usage-file"
    blocked_usage_dir.write_text("not a directory", encoding="utf-8")

    fake_codex = _make_fake_codex(
        tmp_path,
        """
        import json, sys
        init_msg = json.loads(sys.stdin.readline())
        sys.stdout.write(json.dumps({"id": init_msg["id"], "result": {}}) + "\\n")
        sys.stdout.flush()
        _ = sys.stdin.readline()
        read_msg = json.loads(sys.stdin.readline())
        sys.stdout.write(json.dumps({
            "id": read_msg["id"],
            "result": {
                "rateLimits": {
                    "planType": "pro",
                    "primary": {"usedPercent": 20, "windowDurationMins": 10080, "resetsAt": 1798668000},
                }
            },
        }) + "\\n")
        sys.stdout.flush()
        """,
    )

    # App-server success path write error
    with pytest.raises(OSError):
        codex_reader.write_openai_json_with_app_server_strict(
            sessions_dir=sessions_dir,
            usage_dir=blocked_usage_dir,
            codex_bin=fake_codex,
            timeout=5.0,
            now=NOW,
        )
    assert (
        codex_reader.write_openai_json_with_app_server(
            sessions_dir=sessions_dir,
            usage_dir=blocked_usage_dir,
            codex_bin=fake_codex,
            timeout=5.0,
            now=NOW,
        )
        is None
    )

    # Fallback rollout write error
    missing_bin = tmp_path / "missing-codex"
    with pytest.raises(OSError):
        codex_reader.write_openai_json_with_app_server_strict(
            sessions_dir=sessions_dir,
            usage_dir=blocked_usage_dir,
            codex_bin=missing_bin,
            timeout=1.0,
            now=NOW,
        )
    assert (
        codex_reader.write_openai_json_with_app_server(
            sessions_dir=sessions_dir,
            usage_dir=blocked_usage_dir,
            codex_bin=missing_bin,
            timeout=1.0,
            now=NOW,
        )
        is None
    )


def test_app_server_reading_returns_none_without_spawn_off_posix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Off POSIX no process starts and the reading returns None at once.

    Runs everywhere: on POSIX the module under test alone sees a stand-in
    ``os`` with ``name == "nt"`` (the real ``os`` module is never mutated),
    while a tripwire ``subprocess`` stand-in fails the test if anything
    tries to spawn.
    """
    import subprocess as real_subprocess
    import types

    if os.name == "posix":
        fake_os = types.ModuleType("fake_os_for_codex_reader")
        fake_os.__dict__.update(os.__dict__)
        fake_os.name = "nt"
        monkeypatch.setattr(codex_reader, "os", fake_os)
    tripwire_subprocess = types.ModuleType("tripwire_subprocess_for_codex_reader")
    tripwire_subprocess.__dict__.update(real_subprocess.__dict__)

    def _must_not_spawn(*args, **kwargs):
        raise AssertionError("read_app_server_rate_limits must not spawn off POSIX")

    tripwire_subprocess.Popen = _must_not_spawn
    monkeypatch.setattr(codex_reader, "subprocess", tripwire_subprocess)

    assert (
        codex_reader.read_app_server_rate_limits(
            codex_bin=tmp_path / "unused-codex-bin",
            timeout=5.0,
            now=NOW,
        )
        is None
    )
