"""Exercise the bundled StopFailure hook with Claude Code-shaped input."""

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess

import pytest

from swarph_cli.commands.hooks import _find_windows_bash, install_hook, resolve_builtin


@pytest.fixture(params=["jq", "no-jq"])
def run_hook(tmp_path, request):
    windows = os.name == "nt"
    sh = _find_windows_bash() if windows else shutil.which("sh")
    if sh is None:
        pytest.skip("POSIX sh required")
    tools = ["cat", "date", "mkdir", "sed", "tr"]
    if request.param == "jq":
        tools.append("jq")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in tools:
        path = shutil.which(tool)
        if windows and tool != "jq":
            # Use coreutils from the same Git-for-Windows installation, not
            # another executable of that name somewhere on the machine.
            shell_dir = Path(sh).parent
            path = next((p for p in (shell_dir / (tool + ".exe"),
                        shell_dir.parent / "usr" / "bin" / (tool + ".exe")) if p.is_file()), None)
        if path is None:
            pytest.skip(f"{tool} unavailable")
        if windows:
            # Extensionless native symlinks to an .exe are not portable in
            # MSYS, and copying the .exe separates it from its supporting DLLs.
            # A POSIX wrapper invokes the actual binary, also for native jq.
            wrapper = bin_dir / tool
            wrapper.write_text(f'#!/bin/sh\nexec {shlex.quote(Path(path).as_posix())} "$@"\n',
                               encoding="utf-8", newline="\n")
            wrapper.chmod(0o755)
        else:
            (bin_dir / tool).symlink_to(path)

    bundle = resolve_builtin("cell-resilience")
    hooks = tmp_path / "hooks"
    assert install_hook(bundle, settings_path=tmp_path / "settings.json", hooks_home=hooks,
                        assume_yes=True, out=lambda _: None) == 0
    script = hooks / bundle.script_name
    assert b"\r\n" not in script.read_bytes()
    state = tmp_path / "state"

    def run(**fields):
        payload = {
            "session_id": "8e4ce6f9-122e-4ad7-990b-0aee58a5635a",
            "transcript_path": "/private/transcripts/example.jsonl",
            "cwd": "/private/projects/example",
            "permission_mode": "default",
            "hook_event_name": "StopFailure",
            **fields,
            "error_details": 'Private exception detail, including "error": "billing_error"',
            "last_assistant_message": "Private assistant response",
        }
        env = {"HOME": tmp_path.as_posix(), "XDG_STATE_HOME": state.as_posix(),
               "PATH": bin_dir.as_posix()}
        if windows and "SystemRoot" in os.environ:
            env["SystemRoot"] = os.environ["SystemRoot"]
        # Git's bin/bash.exe launcher *prepends* /usr/bin on native Windows.
        # Pin the allowlist inside the shell and verify which parser this case
        # actually exercises; fail rather than letting both arms use host jq.
        launch = ('PATH=./bin; export PATH; '
                  'if command -v jq >/dev/null 2>&1; then mode=jq; else mode=no-jq; fi; '
                  '[ "$mode" = "$1" ] || exit 78; . "$2"')
        proc = subprocess.run(
            [sh, "-c", launch, "stop-marker-test", request.param, script.as_posix()],
            cwd=tmp_path, env=env,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=15 if windows else 5,
        )
        assert (proc.returncode, proc.stdout, proc.stderr) == (0, "", "")
        marker = json.loads((state / "swarph" / "idle_since.json").read_text())
        assert marker.pop("ts") > 0
        assert marker.pop("session") == payload["session_id"]
        assert marker.pop("hook_event") == payload["hook_event_name"]
        return marker

    return run


def test_records_current_rate_limit_error(run_hook):
    assert run_hook(error="rate_limit") == {"reason": "throttle", "error": "rate_limit"}


@pytest.mark.parametrize(
    "error",
    [
        "authentication_failed",
        "oauth_org_not_allowed",
        "account_on_hold",
        "billing_error",
        "invalid_request",
        "model_not_found",
        "server_error",
        "max_output_tokens",
        "cloud_credential_error",
        "unknown",
    ],
)
def test_non_throttle_errors_keep_their_own_reason(run_hook, error):
    assert run_hook(error=error, error_type="rate_limit") == {"reason": error, "error": error}


@pytest.mark.parametrize("fields", [{}, {"error": ""}, {"error": None}, {"error": 42}])
def test_legacy_error_type_is_still_accepted(run_hook, fields):
    assert run_hook(**fields, error_type="rate_limit") == {
        "reason": "throttle",
        "error": "rate_limit",
    }


def test_error_details_are_not_copied_even_in_the_error_field(run_hook):
    assert run_hook(error='Private token: example, "error_type": "rate_limit"') == {
        "reason": "throttle",
    }


def test_stop_and_untyped_legacy_failure_keep_their_reasons(run_hook):
    assert run_hook(hook_event_name="Stop") == {"reason": "normal"}
    assert run_hook() == {"reason": "throttle"}
