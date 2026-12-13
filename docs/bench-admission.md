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

A Claude `:subscription` arm (`claude -p`, #999) carries a **launch bound,
not a spend bound**. Each task gets one launch with no bench retry and a
300-second child timeout, and at most 56 launches run across Claude arms by
default (`--max-claude-calls`), with or without hard limits. Each launch is one
tool-less turn (`--max-turns 1`, no tools, no MCP servers, no setting sources),
and the child environment drops every `ANTHROPIC_*` and `CLAUDE_CODE_USE_*`
name.

- Under `--max-usd`, `--max-usd-per-arm` or `--max-tokens`, at any value and
  alone or with a call cap, the Claude arm does not run. Preflight skips it,
  and the run marks its tasks `launch_cap_only`. A Claude launch has no proven
  dollar or token bound: the effective routing, and any usage credits on the
  account, cannot be verified from outside the CLI.
- Under `--max-calls`, or an explicit `--max-claude-calls`, each launch counts
  toward that cap. Before an arm's first launch, the bench checks two things:
  1. the file-based managed settings (`managed-settings.json` and
     `managed-settings.d/*.json` under `/etc/claude-code`,
     `/Library/Application Support/ClaudeCode` or
     `C:\Program Files\ClaudeCode`) set nothing beyond `channelsEnabled` and
     `allowedChannelPlugins`;
  2. `claude auth status --json` exits 0 and reports a stored claude.ai login on
     the first-party API with plan `max`.
  If either fails, the arm is marked `route_refused`, no launch runs, and the
  report lists it under `route_refusals`, apart from the launch counts. Under
  WSL, and on platforms other than Linux, macOS and Windows, the managed check
  refuses.
- These checks read local files and the CLI's own report. **They do not prove
  the effective routing.** Not checked: Windows registry policy (HKLM and the
  user-writable HKCU), macOS MDM profiles, server-managed settings, and extra
  usage or usage credits on the account. Verify the account's subscription and
  no-overage settings before a spend-sensitive comparison.
- After a launch, an `apiKeySource` other than `none`, with or without a
  result, aborts the run on every arm. That check runs after the launch, so it
  limits a leak to one launch and cannot prevent that launch's spend.
- Uncapped runs, where only the default ceiling of 56 applies, skip the route
  check and keep the post-launch abort.

The report's `subscription_attempts_by_cli` counts launches for Claude and
Codex separately; `subscription_attempts` stays the total.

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
