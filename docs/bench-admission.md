# Bench hard limits

`swarph bench run` reserves the worst-case cost before each metered HTTP
attempt, including rate-limit retries (at most two). The reservation checks
both `--max-usd` and `--max-usd-per-arm`. `--max-tokens` also checks the
shared metered input-plus-generation allowance, and `--max-calls` counts
metered attempts plus subscription CLI launches. Unknown usage, bad responses,
timeouts and rate limits keep the entire reservation. Verified usage refunds
unused capacity, still charging input at the conservative cache-miss price.

Native DeepSeek Chat Completions is the first supported metered API. The gate
uses fixed, reviewed [peak prices](https://api-docs.deepseek.com/quick_start/pricing/)
instead of display prices or TOML overrides. Reverify them before a paid run;
the guard cannot enforce changes to the provider's prices or API contract. It
sends an explicit [`max_tokens` and thinking mode](https://api-docs.deepseek.com/api/create-chat-completion/),
without tools, attachments or additional choices. Its input bound is the UTF-8
byte length of the two redacted text messages plus 256 bytes for the published
[Flash](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1017/tree/main/encoding)
and [Pro](https://huggingface.co/deepseek-ai/DeepSeek-V4-Pro-0813/tree/main/encoding)
byte-level BPE chat framing. A response that reports usage beyond a reserved
bound stops further dispatch. [Provider examples](examples/bench_providers.toml)
show how to set the model ID, output cap and thinking mode independently.

Codex is a subscription comparison, not a metered arm. It uses the existing
ChatGPT-login guard, one launch per task without a bench retry, a 300-second
child timeout and at most 56 launches across Codex arms by default
(`--max-codex-calls`). The bench neither counts the CLI's internal HTTP requests
nor enforces a token ceiling on Codex. Verify the subscription's no-overage
settings before authorizing a spend-sensitive comparison.

A Claude `:subscription` arm (`claude -p`, #999) is counted the same way: one
launch per task without a bench retry, a 300-second child timeout and at most
56 launches across Claude arms by default (`--max-claude-calls`). Each launch is
one tool-less turn (`--max-turns 1`, no tools, no MCP servers, no setting
sources). The child environment drops every `ANTHROPIC_*` and
`CLAUDE_CODE_USE_*` name. Before each launch the arm runs `claude auth status
--json` in that environment and launches only when it reports a stored
claude.ai login (`authMethod` `claude.ai`) on the first-party API with a
subscription; anything else, or a status it cannot read, is
`billing:<method>/<provider>` or `billing:unknown`, and no launch runs. That
status is the CLI's own report: measured on 2.1.332, it does not move for a
custom base URL or the gateway switch, which is why those names are dropped.
A `setup-token` login reports `oauth_token` like any bearer token, so it is
refused. If a launch still reports an `apiKeySource` other than `none`, with
or without a result, the run aborts on every arm; that check runs after the
launch, so it limits a leak the status check missed to one launch and cannot
prevent that launch's spend. The report's `subscription_attempts_by_cli`
counts Claude and Codex launches separately.

Legacy Gemini/Mistral and typed/Decisions HTTP adapters have no proven
single-attempt cost bound. They remain available *without* hard limits and
are skipped with hard limits, even with `--allow-unpriced`. `--strict` refuses
the whole run on a preflight skip. Egress restrictions still apply.

With hard limits, use a new `--ledger` path in a private directory. The
JSON report lists each accepted reservation and whether it reconciled. The
path is claimed before dispatch, so a second process or a restart after a
crash cannot silently re-use its budget. A crash can leave an empty ledger;
do not treat that as proof of zero spend. The limits are for one invocation,
not for other clients sharing the API account.
