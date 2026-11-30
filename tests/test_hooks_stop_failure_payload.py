"""Exercise the bundled StopFailure hook with Claude Code-shaped input."""

import json
import shutil
import subprocess

import pytest

from swarph_cli.commands.hooks import resolve_builtin


@pytest.fixture(params=["jq", "no-jq"])
def run_hook(tmp_path, request):
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("POSIX sh required")
    tools = ["cat", "date", "mkdir", "sed", "tr", "head"]
    if request.param == "jq":
        tools.append("jq")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in tools:
        path = shutil.which(tool)
        if path is None:
            pytest.skip(f"{tool} unavailable")
        (bin_dir / tool).symlink_to(path)

    script = tmp_path / "cell-resilience.sh"
    script.write_text(resolve_builtin("cell-resilience").script_body, encoding="utf-8")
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
        proc = subprocess.run(
            [sh, str(script)],
            env={"HOME": str(tmp_path), "XDG_STATE_HOME": str(state), "PATH": str(bin_dir)},
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=5,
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
