"""Subscription bench transport: isolated claude -p, billing guard, no live call."""
import json
import types

from swarph_cli.bench import backends as B
from swarph_cli.bench import claude_cli as C


def lines(key="none", result='{"action": "BUY"}', is_error=False, subtype="success", usage=None):
    u = usage or {"input_tokens": 400, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 21, "output_tokens": 12}
    return [json.dumps({"type": "system", "subtype": "init", "apiKeySource": key, "tools": []}),
            json.dumps({"type": "result", "subtype": subtype, "is_error": is_error, "result": result,
                        "total_cost_usd": 0.001, "usage": u})]


def test_argv_isolation_flags():
    """Card #1090. Each isolation flag is one token.

    --mcp-config is variadic. Passing the JSON as the next token is safe only
    while whatever follows happens to be a flag. --tools and --setting-sources
    with a separate empty token have the same shape. The one-token form is
    --tools= --mcp-config={"mcpServers":{}} --setting-sources=.
    """
    a = C.build_argv("claude-sonnet-5-5", "SYS")
    assert "--tools=" in a
    assert "--strict-mcp-config" in a
    assert '--mcp-config={"mcpServers":{}}' in a
    assert "--setting-sources=" in a
    assert "--mcp-config" not in a
    assert "--tools" not in a
    assert "--setting-sources" not in a
    assert "--max-turns" in a and "--system-prompt" in a
    assert "SYS" in a and not any("prompt text" in x for x in a)  # prompt goes to stdin, never argv


def test_clean_env_strips_keys():
    e = C.clean_env({"ANTHROPIC_API_KEY": "k", "ANTHROPIC_AUTH_TOKEN": "t", "SWARPH_CHANNEL": "dev",
                     "SWARPH_CHANNEL_CELL": "droplet", "PATH": "/usr/bin"})
    assert set(e) == {"PATH"}


def test_clean_env_strips_unseen_swarph_channel_prefix():
    e = C.clean_env({"SWARPH_CHANNEL_X": "secret", "PATH": "/usr/bin", "HOME": "/root"})
    assert "SWARPH_CHANNEL_X" not in e
    assert e == {"PATH": "/usr/bin", "HOME": "/root"}


def test_parse_ok():
    r = C.parse_stream(lines())
    assert r.text == '{"action": "BUY"}' and r.tokens_in == 421 and r.tokens_out == 12 and r.error is None


def test_billing_guard_rejects_api_key_source():
    r = C.parse_stream(lines(key="ANTHROPIC_API_KEY"))
    assert r.error == "billing:ANTHROPIC_API_KEY" and r.text == ""


def test_rate_limit_is_retryable_not_abstain():
    r = C.parse_stream(lines(result="Claude usage limit reached", is_error=True, subtype="error_during_execution"))
    assert r.error == "rate_limit"


def test_call_passes_prompt_on_stdin(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "_managed_root", lambda: tmp_path)  # this box's real managed settings vary
    seen = {}

    def runner(argv, input, capture_output, text, env, timeout):
        seen.update(argv=argv, input=input, env=env)
        return types.SimpleNamespace(returncode=0, stdout="\n".join(lines()), stderr="")

    def status_runner(argv, **kwargs):
        return types.SimpleNamespace(returncode=0, stdout=json.dumps(
            {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "max"}))

    C.call("claude-sonnet-5-5", "PROMPT TEXT", "SYS", runner=runner, status_runner=status_runner)
    assert seen["input"] == "PROMPT TEXT" and "PROMPT TEXT" not in seen["argv"]
    assert "ANTHROPIC_API_KEY" not in seen["env"]


def test_parse_action_normalization():
    assert B.normalize_judge_action('{"action": " buy "}') == "BUY"
    assert B.normalize_judge_action('{"action": "hold"}') == "ABSTAIN"
    assert B.normalize_judge_action("not json") == "ABSTAIN"
