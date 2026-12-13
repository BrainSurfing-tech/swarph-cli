"""Card #2044: a Windows .cmd/.bat CLI is not a lane, and a process that
never starts is not a launch.
"""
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


@pytest.mark.parametrize("exc", [
    FileNotFoundError(2, "file not found", "codex"),
    OSError(2, "file not found"),
    PermissionError(13, "access"),
])
def test_a_process_that_never_starts_stops_the_arm_and_is_not_counted(exc):
    calls = []

    def boom(model, prompt, system):
        calls.append(model)
        raise exc

    result = run_pack(
        [ModelSpec("codex-model", "codex")], _pack(2),
        {"codex": SubscriptionBackend(call_fn=boom)}, sleeper=_no_sleep,
    )
    assert calls == ["codex-model"]
    assert [r["not_run"] for r in result["detail"]["codex-model"]] == ["never started", "never started"]
    assert result["admission"]["subscription_attempts_by_cli"]["codex"] == 0
    assert result["admission"]["subscription_attempts"] == 0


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
