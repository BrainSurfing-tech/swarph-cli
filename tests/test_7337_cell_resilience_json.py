"""The emitted idle marker remains valid and round-trips a quoted session ID."""

from test_hooks_stop_failure_payload import run_hook


def test_quoted_session_id_round_trips_in_idle_marker(run_hook):
    assert run_hook(session_id='quote " slash \\ comma, newline\n', error="billing_error") == {
        "reason": "billing_error",
        "error": "billing_error",
    }
