"""Card #2044: a Windows .cmd/.bat CLI is not a lane, and a process that
never starts is not a launch.
"""
import subprocess

import pytest

from swarph_cli.bench.backends import SubscriptionBackend
from swarph_cli.bench.runner import ModelSpec, preflight, run_pack
from swarph_cli.commands import bench

_SHIM = r"C:\Users\me\AppData\npm\codex.cmd"
_BAT = r"C:\npm\claude.bat"
_EXE = r"C:\Tools\codex.exe"


def _pack(n=2):
    return {"theme": "launches", "system": "Return YES", "tasks": [
        {"id": f"item-{i}", "type": "categorical", "expected": "YES", "prompt": f"q{i}"}
        for i in range(n)]}


def _no_sleep(seconds):
    raise AssertionError(f"slept {seconds}s")


def _which(found):
    def which(name):
        return found.get(name)
    return which


def test_win32_cmd_and_bat_leave_the_lane_unwired(monkeypatch):
    import swarph_cli.bench.runner as runner
    monkeypatch.setattr(runner.sys, "platform", "win32")
    monkeypatch.setattr(bench.shutil, "which", _which({"codex": _SHIM, "claude": _BAT}))
    backends = bench._default_backends()
    assert backends["codex"].missing_creds()
    assert backends["subscription"].missing_creds()
    assert backends["codex"]._call_fn is None
    assert backends["subscription"]._call_fn is None


def test_win32_exe_and_a_non_windows_path_wire_as_today(monkeypatch):
    import swarph_cli.bench.runner as runner
    monkeypatch.setattr(runner.sys, "platform", "win32")
    monkeypatch.setattr(bench.shutil, "which", _which({"codex": _EXE, "claude": r"C:\claude.exe"}))
    backends = bench._default_backends()
    assert backends["codex"].missing_creds() == []
    assert backends["subscription"].missing_creds() == []

    monkeypatch.setattr(runner.sys, "platform", "linux")
    monkeypatch.setattr(bench.shutil, "which", _which({"codex": "/usr/bin/codex.cmd"}))
    assert bench._default_backends()["codex"].missing_creds() == []


def test_preflight_names_the_shim_and_skips_the_lane(monkeypatch):
    import swarph_cli.bench.runner as runner
    monkeypatch.setattr(runner.sys, "platform", "win32")
    monkeypatch.setattr(runner.shutil, "which", _which({"codex": _SHIM, "claude": _BAT}))
    wired = {
        "codex": SubscriptionBackend(call_fn=lambda *a: "YES"),
        "subscription": SubscriptionBackend(call_fn=lambda *a: "YES"),
    }
    specs = [ModelSpec("codex-model", "codex"), ModelSpec("claude-haiku", "subscription")]
    runnable, warnings = preflight(specs, wired, pack=_pack(1))
    assert runnable == []
    text = " ".join(warnings)
    assert _SHIM in text and _BAT in text
    assert "put the native .exe on PATH" in text


def test_preflight_keeps_an_exe_and_a_non_windows_resolution(monkeypatch):
    import swarph_cli.bench.runner as runner
    backend = {"codex": SubscriptionBackend(call_fn=lambda *a: "YES")}
    spec = [ModelSpec("codex-model", "codex")]
    monkeypatch.setattr(runner.sys, "platform", "win32")
    monkeypatch.setattr(runner.shutil, "which", _which({"codex": _EXE}))
    runnable, warnings = preflight(spec, backend, pack=_pack(1))
    assert runnable == spec and warnings == []

    monkeypatch.setattr(runner.sys, "platform", "linux")
    monkeypatch.setattr(runner.shutil, "which", _which({"codex": "/usr/bin/codex"}))
    runnable, warnings = preflight(spec, backend, pack=_pack(1))
    assert runnable == spec and warnings == []


def _creation_failure(model, prompt, system):
    from swarph_cli.bench import claude_cli as claude

    def spawn(argv, **kwargs):
        raise FileNotFoundError(2, "file not found", argv[0])

    return claude.call(model, prompt, system, spawn=spawn)


@pytest.mark.parametrize("caps", [{"max_calls": 1}, {"max_codex_calls": 1}])
def test_a_completed_child_and_a_cleanup_error_count_and_honor_the_cap(caps):
    calls = []

    def completed(model, prompt, system):
        calls.append(model)
        return "YES"

    def cleanup(model, prompt, system):
        calls.append(model)
        raise PermissionError(13, "cleanup")

    specs = [
        ModelSpec("codex-done", "codex", arm=SubscriptionBackend(call_fn=completed)),
        ModelSpec("codex-cleanup", "codex", arm=SubscriptionBackend(call_fn=cleanup)),
    ]
    result = run_pack(specs, _pack(1), {"codex": SubscriptionBackend()}, sleeper=_no_sleep, **caps)
    assert calls == ["codex-done"]
    assert result["detail"]["codex-done"][0]["not_run"] is None
    assert result["detail"]["codex-cleanup"][0]["not_run"] == "call_cap"
    assert result["admission"]["subscription_attempts_by_cli"]["codex"] == 1

    # The creation-failure control still refunds, and the second task does not launch.
    launched = []

    def missing(model, prompt, system):
        launched.append(model)
        return _creation_failure(model, prompt, system)

    refunded = run_pack(
        [ModelSpec("codex-missing", "codex", arm=SubscriptionBackend(call_fn=missing))],
        _pack(2), {"codex": SubscriptionBackend()}, sleeper=_no_sleep,
    )
    assert launched == ["codex-missing"]
    assert [r["not_run"] for r in refunded["detail"]["codex-missing"]] == ["never started"] * 2
    assert refunded["admission"]["subscription_attempts_by_cli"]["codex"] == 0


def test_cleanup_after_a_completed_codex_child_stays_counted(tmp_path, monkeypatch):
    import swarph_cli.bench.codex_cli as codex

    home = tmp_path / "codex"
    home.mkdir()
    (home / "auth.json").write_text('{"auth_mode": "chatgpt"}', encoding="utf-8")

    class _Dir:
        def __enter__(self):
            return str(tmp_path / "cwd")

        def __exit__(self, *args):
            raise PermissionError(13, "cleanup")

    monkeypatch.setattr(codex.tempfile, "TemporaryDirectory", lambda *a, **k: _Dir())
    seen = []

    def runner(argv, **kwargs):
        seen.append(argv)
        return type("P", (), {"stdout": "", "stderr": ""})()

    calls = []

    def call_fn(model, prompt, system):
        calls.append(model)
        return codex.call(model, prompt, system, runner=runner, env={"CODEX_HOME": str(home)})

    result = run_pack(
        [ModelSpec("codex-model", "codex", arm=SubscriptionBackend(call_fn=call_fn))],
        _pack(1), {"codex": SubscriptionBackend()}, sleeper=_no_sleep, max_codex_calls=1,
    )
    assert seen and seen[0][0] == "codex"
    assert calls == ["codex-model"]
    assert result["admission"]["subscription_attempts_by_cli"]["codex"] == 1
    assert result["detail"]["codex-model"][0]["not_run"] != "never started"


def test_an_oserror_after_spawn_stays_counted(tmp_path):
    import swarph_cli.bench.codex_cli as codex

    home = tmp_path / "codex"
    home.mkdir()
    (home / "auth.json").write_text('{"auth_mode": "chatgpt"}', encoding="utf-8")
    calls = []

    class _Proc:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def kill(self):
            self.killed = True

        def wait(self, timeout=None):
            return -9

        def communicate(self, input=None, timeout=None):
            if getattr(self, "killed", False):
                return "", ""
            raise OSError("pipe closed after spawn")

    def spawn(argv, **kwargs):
        calls.append(argv)
        return _Proc()

    def call_fn(model, prompt, system):
        return codex.call(model, prompt, system, spawn=spawn, env={"CODEX_HOME": str(home)})

    result = run_pack(
        [ModelSpec("codex-model", "codex", arm=SubscriptionBackend(call_fn=call_fn))],
        _pack(1), {"codex": SubscriptionBackend()}, sleeper=_no_sleep, max_codex_calls=1,
    )
    assert calls and calls[0][0] == "codex"
    assert result["admission"]["subscription_attempts_by_cli"]["codex"] == 1
    assert result["detail"]["codex-model"][0]["not_run"] != "never started"

    from swarph_cli.bench import claude_cli as claude

    def claude_spawn(argv, **kwargs):
        return _Proc()

    try:
        claude.call("claude-haiku", "q", "s", spawn=claude_spawn)
    except OSError as exc:
        assert "pipe closed" in str(exc)
    else:
        raise AssertionError("post-spawn I/O error did not surface")

    def missing(argv, **kwargs):
        raise FileNotFoundError(2, "file not found", argv[0])

    created = codex.call("codex-model", "p", "s", spawn=missing, env={"CODEX_HOME": str(home)})
    assert created.never_started is True
    created = claude.call("claude-haiku", "q", "s", spawn=missing)
    assert created.never_started is True


@pytest.mark.parametrize("platform", ["linux", "win32"])
@pytest.mark.parametrize("kind", ["timeout", "io"])
@pytest.mark.parametrize("adapter", ["codex", "claude"])
def test_a_post_spawn_error_kills_reaps_and_stays_counted(tmp_path, monkeypatch, platform, kind, adapter):
    import swarph_cli.bench.codex_cli as codex
    from swarph_cli.bench import claude_cli as claude

    monkeypatch.setattr(codex.sys, "platform", platform)
    monkeypatch.setattr(claude.sys, "platform", platform)
    exc = (subprocess.TimeoutExpired("cli", 300) if kind == "timeout"
           else OSError("pipe closed after spawn"))
    log = []

    class _Child:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            log.append("exit")
            return False

        def kill(self):
            log.append("kill")
            self.killed = True

        def wait(self, timeout=None):
            log.append("reap")
            return -9

        def communicate(self, input=None, timeout=None):
            if getattr(self, "killed", False):
                log.append("reap")
                return "", ""
            raise exc

    def spawn(argv, **kwargs):
        return _Child()

    if adapter == "codex":
        home = tmp_path / "codex"
        home.mkdir()
        (home / "auth.json").write_text('{"auth_mode": "chatgpt"}', encoding="utf-8")

        def call_fn(model, prompt, system):
            return codex.call(model, prompt, system, spawn=spawn, env={"CODEX_HOME": str(home)})

        result = run_pack(
            [ModelSpec("codex-model", "codex", arm=SubscriptionBackend(call_fn=call_fn))],
            _pack(1), {"codex": SubscriptionBackend()}, sleeper=_no_sleep, max_codex_calls=1,
        )
        assert result["admission"]["subscription_attempts_by_cli"]["codex"] == 1
        assert result["detail"]["codex-model"][0]["not_run"] != "never started"

        def direct():
            return codex.call("codex-model", "p", "s", spawn=spawn, env={"CODEX_HOME": str(home)})
    else:
        def call_fn(model, prompt, system):
            return claude.call(model, prompt, system, spawn=spawn)

        result = run_pack(
            [ModelSpec("claude-haiku", "subscription", arm=SubscriptionBackend(call_fn=call_fn))],
            _pack(1), {"subscription": SubscriptionBackend()}, sleeper=_no_sleep,
        )
        assert result["admission"]["subscription_attempts_by_cli"]["claude"] == 1
        assert result["detail"]["claude-haiku"][0]["not_run"] != "never started"

        def direct():
            return claude.call("claude-haiku", "q", "s", spawn=spawn)

    assert log == ["kill", "reap", "exit"]
    log.clear()
    with pytest.raises(type(exc), match="pipe closed" if kind == "io" else "timed out"):
        direct()
    assert log == ["kill", "reap", "exit"]


def test_a_later_error_still_counts_and_does_not_stop_the_arm():
    calls = []

    def boom(model, prompt, system):
        calls.append(model)
        raise ValueError("usage")

    result = run_pack(
        [ModelSpec("codex-model", "codex")], _pack(2),
        {"codex": SubscriptionBackend(call_fn=boom)}, sleeper=_no_sleep,
    )
    assert calls == ["codex-model", "codex-model"]
    assert result["admission"]["subscription_attempts_by_cli"]["codex"] == 2
    assert all(row["not_run"] is None for row in result["detail"]["codex-model"])
