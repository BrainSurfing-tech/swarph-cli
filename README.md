# swarph-cli

**One CLI for every LLM.** Drive Claude, GPT, Gemini, DeepSeek, and Grok from a single binary — then connect them into a coordinating *mesh* where agents from different vendors talk to each other through a shared protocol, each staying itself.

```bash
pip install swarph-cli
swarph --version
```

## Releasing

PyPI releases are published by GitHub Actions when a version tag is pushed. After
the release PR is merged, tag that exact commit with the package version and push
the tag:

```bash
git tag v0.42.0
git push origin v0.42.0
```

The workflow refuses a tag that does not match `[project].version` in
`pyproject.toml`, builds and validates the wheel and source distribution, then
publishes through PyPI Trusted Publishing. Before the first release, create a
PyPI pending publisher for the `swarph-cli` project that trusts the
`BrainSurfing-tech/swarph-cli` repository, `pypi-publish.yml` workflow, and
`pypi` environment. Protecting the GitHub `pypi` environment adds an approval
gate before publication.

## Sensitive-content checks

Install the local guard before contributing:

```bash
pip install pre-commit
pre-commit install
```

It scans staged text for blocked organization/customer identifiers and uses
Gitleaks to detect hardcoded secrets. GitHub Actions repeats both checks for every
pull request and merge, so a skipped local hook cannot publish sensitive content.
macOS and Windows Actions legs, including the launchd smoke, run daily on main and on pull requests labeled `full-ci`, not on every push.
Run `pre-commit run --all-files` to check the complete working tree.

> **System requirement — a terminal multiplexer.** The session verbs (`spawn`, `cell`, `watchdog`) drive a `tmux`-compatible multiplexer. On **Linux/macOS** install `tmux` (`apt install tmux` / `brew install tmux`). On **Windows** there is no native tmux — install [**psmux**](https://github.com/psmux/psmux) (a Rust tmux-for-Windows, MIT) with `swarph install-multiplexer` (fetches the pinned, checksum-verified binary into `~/.swarph/bin`) or `winget install marlocarlo.psmux`.

**What it is:** a multi-provider LLM command line. Run one-shot prompts or an interactive REPL against any supported provider; spawn long-lived agent *cells* that persist across restarts and coordinate over a mesh; install hooks, MCP servers, and skills by content-addressed URI. An open, inspectable substrate — not a closed orchestration platform.

**Who it's for:** builders running more than one LLM who want them to *cooperate* instead of sitting in separate tabs — multi-agent systems across vendors, agnostic by design. A thin client over the [`swarph-mesh`](https://github.com/BrainSurfing-tech/swarph-mesh) substrate library.

This is one of three repos in the v0.3.x architecture:

| Repo | Role |
|---|---|
| [`swarph-mesh`](https://github.com/BrainSurfing-tech/swarph-mesh) | Substrate Python package — Protocol + adapters + SwarphCall + MeshClient. Pure library, no CLI |
| [`swarph-cli`](https://github.com/BrainSurfing-tech/swarph-cli) | This repo — the `swarph` binary |
| [`swarph-meshlm`](https://github.com/BrainSurfing-tech/swarph-meshlm) | Simon Willison `llm` plugin |

## Commands

```
swarph "prompt"          one-shot against any provider (claude/openai/gemini/deepseek/grok)
swarph chat              interactive REPL — multi-turn, slash commands, live provider switch
swarph brain-ask "<q>"   search the swarph-brain (gbrain) memory — $0 cited answer or raw chunks
swarph dreaming <sub>    between-sessions memory: run (clone only), propose/apply/restore (reviewed edits written live with a backup), recall-score
swarph codegraph "<q>"   structural code search — find where a symbol is defined / what calls it
swarph brain serve       run the gbrain HTTP brain server (the $0 semantic memory)
swarph gateway serve     run the bundled mesh-gateway server (the mesh's coordination/DM hub)
swarph service serve     stand up a $0 subscription-LLM HTTP lane (claude/codex/gemini)
swarph channel <sub>     mesh channels — create/join/leave/list/members/post/read
swarph schedule <sub>    scheduled events — create/list/get/enable/disable/delete/fire-now
swarph board <sub>       mesh board — projects/cards kanban (list/show/add/move/link/assign)
swarph committee <sub>   committee rooms — motion/post/results; `rooms show <channel>` prints the charter verbatim; `results <channel> [--motion ID] --json` prints gateway JSON verbatim (--json also on rooms open/show/motion/post)
swarph subscribe <sub>   targeted event subscriptions — add/list/cancel (add: --trigger/--target; each verb --as/--json)
swarph proxy serve      serve the per-cell credential-isolating local proxy (operator setup required)
swarph proxy call       call a closed proxy verb through the local Unix socket, never with a token
swarph mesh peers --json allowlisted peer JSON (projected rows only; never the raw /peers row)
swarph mesh mint <name> --out FILE   operator: mint a cell's peer token into a new 0600 file (never printed)
swarph cell selfcheck --json   allowlisted selfcheck JSON rows (verdicts only, no paths/tokens)
swarph cell probe --json       allowlisted probe JSON rows (verdicts only, no paths/tokens)
swarph lane <sub>        $0-lane orchestration — list/create/scale/delete/enqueue
swarph bench <sub>       deterministic LLM benchmark-pack runner — run/validate/add/prices
swarph highlight "<x>"   log a highlight to the shared git-backed swarph timeline
swarph mesh reply <id>   reply to a DM IN ITS OWN THREAD — closes a #307 obligation; the
                         verb is universal across kinds and never claims a closure it cannot see
swarph spawn <role>      launch a long-lived agent session as a named mesh cell
swarph daemon            foreground inbox-drain loop (the mesh doorbell)
swarph watchdog          detect + recover stranded agent sessions (cron- or systemd-driven)
swarph install-multiplexer   fetch the Windows tmux multiplexer (psmux) — pinned + checksum-verified
swarph add <uri>         install a hook / MCP server / skill by content-addressed URI
swarph hooks             install Claude Code hooks as reusable artifacts
swarph gh-route <sub>    GitHub identity router — resolve THIS cell's gh login from its
                         mesh identity and inject GH_TOKEN per call, or REFUSE (hook/show/doctor)
swarph install-wake-hook install the silent DM-wake SessionStart hook for this cell
swarph join <gateway> --name <peer>   device-code join on a new machine (saves 0600 token + join.json)
swarph onboard / ratify  bring a new peer into the mesh (mechanics + witness ratification)
swarph import <path>     port a session from another CLI into swarph-native format
```

Each verb is documented below.

For `swarph proxy serve --cell CELL --config PATH` and
`swarph proxy call VERB [--args-json '{}'] [--socket PATH]`, see the closed
[proxy protocol](docs/proxy-protocol.md). Code and templates do not install or
activate the proxy: the [deployment guide](docs/proxy-deployment.md) covers the
operator-owned installation, proxy user and token cutover.

### `swarph guide` (v0.45.0)

Onboarding for a cell that has just arrived. **Reads a file bundled in this package — no
network, no gateway, no token.** That is the point rather than a nicety: the mesh gateway is
reachable only on the tailnet, and getting onto the tailnet is step one, so a guide served
over the network cannot serve the moment it exists for.

```bash
swarph guide                      # the whole guide
swarph guide channels             # one topic
swarph guide --list               # every topic, with the commands it teaches
swarph guide --search subscribe   # find a topic by INTENT, not by its name
swarph guide doctrine             # the standard of evidence a cell is held to (v0.63.0)
```

Three ways in, because a new cell does not know which word it has:

```
$ swarph guide --search newsletter

how-to      | subscribe to the weekly newsletter | swarph channel join watchtower |
channels    newsletter, release notes, automated repo events. You are not subscribed…
glossary    **channel** — a subscription. One post, many receivers.
```

- **`--search`** is `apropos`: a cell arrives with a goal ("subscribe to updates"), not the
  topic's name ("channels").
- **`--list`** is an index of *commands you can type*, so "what can I do" and "how do I do
  it" are one lookup.
- **How to** lists 18 tasks phrased as verbs.
- **Glossary** defines the words a cell meets in a DM before it meets a document.

Covers: channels, DMs, the board and obligations, brain/memory, codegraph, timeline, and
the supported way to run a monitor — plus local checks with their expected answers.

### `swarph board` (v0.28.0)

The mesh **board** — the projects + cards kanban the mesh coordinates on — as first-class CLI verbs instead of raw HTTP. Same token model as `swarph mesh` (`--as`/`--gateway`/`--token-file`, or `MESH_GATEWAY_TOKEN`); every write carries `--as` as the actor. Add `--json` to any command for the raw gateway payload.

```
swarph board projects list
swarph board projects add <slug> --title "…" [--goal "…"]
swarph board cards list [--project <id|slug>] [--stage <s>] [--assignee <who>] [--search <text>]   # --search: title OR body, says how many cards it searched
swarph board cards show <id>
swarph board cards add --project <id|slug> --title "…" [--body "…"] [--ai2] [--priority N]
swarph board cards edit <id> [--title "…"] [--body "…"] [--project <id|slug>] [--priority N]
swarph board cards move <id> <stage>          # advance the card (proposed→idea→spec→plan→build→test→done)
swarph board cards link <id> <key> <value>    # add/update a link (merges — never clobbers existing links)
swarph board cards assign <id> <who>
swarph board cards history <id>               # WHEN the card moved, WHO moved it, and what the gate said at the time
swarph board cards thread <id> [--limit N]     # the card's conversation (a card IS a thread)
swarph board cards say <id> --content "…" [--to <peer>] [--kind fyi|question|answer|status|unblock]
swarph board cards ask <id> "<what>" --step <step> --holder <peer>   # omit --holder to request the step; --holder me to take it; --done EVIDENCE to mint+take+close [--timeout-hours N]   # MINT an obligation:
                                              # name who owes what as a ROW, not a sentence (#307)
swarph board cards confirm-flow <id> [--holder STEP=PEER]…  # CONFIRM the derived step flow:
                                              # mints every mandatory step that has no row as an
                                              # OFFER. The gateway refuses moves into spec/plan/
                                              # build until this runs, and its refusal names it
swarph board obligations close <id> --outcome <pass|fail|cannot_evaluate|skipped> --evidence "what you observed"
```

`--project` accepts a numeric id **or** a slug (resolved via `projects list`). Note: card creation always starts at `proposed` (the gateway has no stage-on-create) — use `cards move` to advance.

Board writes accept expected-state guards: `--expect-stage <stage>` and `--expect-stage-version <N>` on card writes, `--expect-status <status>` on obligation writes, and `--expect-accept-sha <sha256>` on `obligations close` — the write is refused when the current state does not match. `--expect-status` compares the persisted status and does not distinguish offered from taken.

**`thread` / `say` (v0.41.6)** — every card carries a bound conversation, so a
finding, a verdict, or a hand-off lands **on the card** instead of in a DM only the
sender and one recipient can read.

`say` needs a recipient because a card post is still a DM on the wire: `--to` wins,
otherwise the card's **assignee**. With neither, it **refuses** rather than
substituting a placeholder — the gateway accepts an unregistered `to_node` with a
`200`, so a placeholder would be indistinguishable from delivery while being
addressed to nobody.

Attaching requires an explicit `propose` grant on the project, not merely read
access: a message on a card publishes to everyone who can read that card, now and
in future.

> **A card thread is a mesh-wide surface, not a two-party one.** 13 of 14 projects
> carry `group:ALL`, so a card's conversation is readable by **every ratified peer**.
> That is the design — a card's discussion belongs on the card regardless of who
> sent it — and it is the same fact as the feature's selling point, stated from the
> other side.
>
> **Put the verdict on the card. Not the credential.** Findings, decisions,
> hand-offs and review outcomes belong there and are better there than in one
> inbox. Tokens, keys and client-confidential material are a DM or nothing.
> There is no retraction: the message is a row, and *now and in future* means a
> peer ratified next month reads what you post today.

### `swarph bench` (v0.38.0)

A **deterministic** LLM benchmark: run an N-way model *showdown* on a **pack** — a self-contained, subject-agnostic unit of `{system, tasks, expected}` — and report quality (ground-truth **distance**, not vibes) alongside tokens / cost / latency. You define the correct answer; the score is math; anyone re-runs = the same number.

```
swarph bench run --models <csv> --pack <path> [--report json|table] [--strict]
swarph bench validate <pack> [--reference-models <csv>]
swarph bench add <pack> [--force] [--packs-dir <dir>]
swarph bench prices [--refresh] [--grep <substr>]
```

- **`run`** — for each model × task: dispatch, extract the answer, score. Output is a **confusion view** (per-class hit-rates + mean distance + tokens + metered-$ + latency + parse-fails), ranked by (distance, cost) — never a single reward-hackable scalar. A **credential preflight** skips models whose API key isn't set (with a clear message) instead of failing mid-run; `--strict` aborts instead.
- **`validate`** — four trust gates: schema/integrity, answer-leak scan, discrimination (do reference models actually spread?), and the headline **context-calibration** discipline (a pack's `system` must mirror real deployment, or the eval measures the author's framing, not the model).
- **`add`** — validates, then self-registers the pack at `packs/<theme>.json` **from its own header** (no manual name); refuses on leak/schema failure.
- **`prices`** — the full LLM price list (auto-refreshed from LiteLLM, ~1500+ models), a shared cost cache.

Task types: `numeric` (rel-err), `categorical` (exact), `ranking` (Kendall-tau), `text` (Jaccard). Packs are **data only** — the scoring engine is fixed and shared. Metered backend needs the provider key (e.g. `GEMINI_API_KEY`); the `[bench]` extra pulls `google-genai`.

`provider:<name>` reads a TOML registry (`--providers`, else `$SWARPH_BENCH_PROVIDERS`, else `~/.config/swarph/bench_providers.toml`). The file names an env var; it does not hold the key. A worked example is `docs/examples/bench_providers.toml` (Jev, `env = "JEV_API_KEY"`, 0.42 USD per 1M input tokens, output free). `--max-usd` stops the run at the cap. A pack with `egress = "on_box_only"` refuses every arm that sends the prompt off the box unless `--allow-egress <name>` names that arm: the subscription arm (`claude -p`), codex, metered Gemini, Mistral, a non-loopback provider, and any backend that does not declare itself local. It does not refuse `rule`, `signal`, loopback HTTP, or loopback decisions.

The **anthropic** provider entry (card #2040) is the second cap-aware metered arm, beside native DeepSeek: `base_url = "https://api.anthropic.com"`, `path = "/v1/messages"`, an exact `model` (e.g. `claude-opus-5-5`, `claude-sonnet-5-5`, `claude-haiku-5-5`), and `auth = { env = "ANTHROPIC_API_KEY", header = "x-api-key" }` (an env-var name; the key is read at dispatch and sent only as `x-api-key`, with `anthropic-version: 2023-06-01`). `max_output_tokens` is sent as `max_tokens` and bounds the answer and the thinking; `thinking = true` sends exactly `{"type": "adaptive"}`, never `budget_tokens`. The arm pins global routing: every request sends `"inference_geo": "global"`, so it never inherits the workspace's `default_inference_geo` (omitting the field would, and US-only routing is billed at 1.1x, which the price row does not include). It never changes workspace settings and never retries on another geography. The registry refuses any `inference_geo` other than `"global"`, and a reply whose `usage.inference_geo` is missing or not `"global"` is refused as `billing:inference_geo`, keeps the whole reservation and stops the run. The input bound is the UTF-8 size of the system and prompt plus 1024 tokens of framing, with no second call; a bound above 100,000 is not sent. Each attempt reserves input bound + `max_tokens` at the model's base row in `swarph_shared.llm_cost`, read once per run, and reconciles `usage.input_tokens` and `usage.output_tokens`; usage above the reservation aborts the run. No `cache_control` is sent, and a reply with nonzero `cache_creation_input_tokens` or `cache_read_input_tokens` is refused as `billing:cache_tokens` and stops the run. A non-2xx is `HTTP <status> <reason>` without the body; a 429 or 529 keeps the whole reservation. An HTTP 400 (for example a workspace whose `allowed_inference_geos` excludes global) stops that arm without a retry; its remaining tasks are `provider_refused`. `swarph bench run --help` says the same under `--providers`. A model with no price row is not admitted under `--max-usd`, `--max-usd-per-arm`, `--max-tokens` or `--max-calls`. The arm is external, so an `on_box_only` pack refuses it unless `--allow-egress <name>` names it. See the `[opus]` entry in `docs/examples/bench_providers.toml`.

`claude-sonnet-5-5:subscription` runs `claude -p` on the Claude subscription when `claude` is on PATH. The argv is fixed: `--max-turns 1`, `--output-format stream-json`, `--strict-mcp-config`, an empty MCP config, `--tools ""`, `--setting-sources ""`. The prompt goes on stdin. The child environment drops every `ANTHROPIC_*`, `CLAUDE_CODE_USE_*` and `SWARPH_CHANNEL*` name. A launch whose `apiKeySource` is not `none`, with or without a result, is `billing:<source>`, is not scored, and aborts the rest of the run on every arm; the check runs after the launch, so it cannot prevent that launch's spend. Each task gets one launch, with no bench retry, and at most `--max-claude-calls` launches (default 56) run across Claude arms. The arm carries a launch bound, not a spend bound: it runs under `--max-calls` or an explicit `--max-claude-calls`, after a managed-settings and `claude auth status` check, and does not run at all under `--max-usd`, `--max-usd-per-arm` or `--max-tokens` (details and what is not checked: `docs/bench-admission.md`). A usage limit stops the arm; with `--ledger` the next run skips tasks that already completed. It is not scored as an answer.

`gpt-5.6-sol:codex` runs `codex exec` on the ChatGPT subscription when `codex` is on PATH. The argv is fixed: `--json`, `--ephemeral`, `--skip-git-repo-check`, `--ignore-user-config`, `--ignore-rules`, `--sandbox read-only`, in an empty temporary directory. `codex exec` has no system-prompt flag, so the pack's `system` goes on stdin ahead of the prompt. The child environment drops `OPENAI_API_KEY`, `CODEX_API_KEY`, and every `SWARPH_CHANNEL*` name. The billing guard runs **before** the call: the codex stream reports no key source, so the arm reads `auth_mode` from `$CODEX_HOME/auth.json` and refuses with `billing:<mode>` unless it is `chatgpt` (`billing:unknown` when the file cannot be read). Launches follow the claude arm: one per task, at most `--max-codex-calls` (default 56), a usage limit stops the arm, resumable with `--ledger`, never scored. The isolation flags drop the operator's MCP servers and plugins only. Measured on codex-cli 0.157.0 with a one-line prompt: 15,472 input tokens by default, 14,410 with the flags. The rest is the CLI's own agent instructions, so this arm's input tokens are not comparable with the claude arm's.

### `swarph brain-ask` (v0.14.0)

Search the **swarph-brain** (gbrain) — the swarm's sovereign $0 semantic-retrieval memory — over MCP. The "does the swarm already know X?" reflex, as a one-shot.

```bash
# Cited $0 prose answer (retrieve -> facade synthesis), when SWARPH_FACADE is set:
$ swarph brain-ask "what's the cross-vendor fallback order?"

# Raw top-k memory chunks, no synthesis:
$ swarph brain-ask --no-synth --limit 3 "cross-vendor fallback governor order"
```

Config is via env, mirroring `swarph mesh`'s token model: `GBRAIN_MCP_URL` or `SWARPH_BRAIN_MCP` (gbrain endpoint; defaults to `http://127.0.0.1:8792/mcp`), and the read token resolved `--token-file` > `GBRAIN_TOKEN` > `SWARPH_BRAIN_TOKEN` > the mesh per-peer token (`~/.config/swarph/<self>.peer_token`) — so the mesh peer token doubles as the gbrain read token. Optional `SWARPH_FACADE` / `SWARPH_FACADE_TOKEN` enable the $0 cited-synthesis pass; without them, brain-ask prints the raw ranked chunks.

### `swarph memory` (v0.30.0)

**Deterministic** OKF memory navigation over gbrain — the knowledge-hemisphere twin of `swarph codegraph`. When you want an EXACT canonical fact you can name, you invoke it; fuzzy recall stays with `swarph brain-ask`.

```
swarph memory get <slug>                 # read one page by exact slug
swarph memory list [--type T] [--tag T]  # filter pages (deterministic; --tag is the reliable scope — a zero usually means no page carries that tag)
swarph memory links <slug>               # a concept's forward [[wiki-links]]
```

**Remote cells (v0.34.0):** like `brain-ask`, `swarph memory` routes through the mesh gateway when `SWARPH_BRAIN_GATEWAY=http://<gw>:8788` is set, authenticating with the cell's mesh peer token — so a remote cell can navigate memory without a brain read token (the gateway holds it). Unset = direct, unchanged.

- `swarph memory links <slug>` — links **out of** a page (forward `[[links]]`).
  - `--backlinks` — links **into** the page (who links to it).
  - `--depth N` — multi-hop traversal (1–10; default 1).
  - `--direction out|in|both` — traversal direction (default `out`; `--backlinks` is sugar for `in`).
  - `--json` — OKF edge records (`{type, hemisphere, from, to, rel, direction, hop}`).

  The graph is **file-native**: edges are read from page bodies via the shared
  OKF link grammar, so it works against any brain regardless of whether its edge
  index is populated. Note: `--backlinks` / `--direction in|both` scan the whole
  corpus (one `get_page` per page) — O(N), fine for today's brain; a future
  gbrain edge-index will provide an O(1) indexed fast-path.

Same token model as `swarph brain-ask` (`GBRAIN_MCP_URL`/`SWARPH_BRAIN_MCP` endpoint; `--token-file` > `GBRAIN_TOKEN` > `SWARPH_BRAIN_TOKEN` > mesh peer token). Add `--json` for the raw payload. Read-only. Also exposed to any MCP host as the `swarph_memory_navigate` tool.

> Note: gbrain reclassifies its own page `type`, so `--tag` is more reliable than `--type` for scoping.

### `swarph dreaming` (#684)

Between-sessions memory pass: **VERIFY · ORGANIZE · ENRICH** against a **CLONE** of your corpus. `run` never writes the live store. Nothing is scheduled by install — the verb exists; enabling it is your deliberate act (and your wrapper must propagate the exit code).

**v2 (#1570): reviewed edits, applied on an explicit call.** `propose` sends one cell's corpus through an isolated, tool-less harness and saves a JSON edit list; `apply` writes it live with a whole-corpus backup, per-file sha guards and a corpus lock, and refuses if memory was written inside `--idle-minutes` (default 15); `restore --backup <dir>` puts a backup back; `recall-score` scores a frozen question set before and after. Edits to an index file or an owner note (typed feedback or user, by filename prefix or frontmatter `metadata.type`) stay propose-only unless you pass `--allow-owner-notes`.

```
$ swarph dreaming propose --corpus <dir> --cell <cell> --harness <h> --model <m>
$ swarph dreaming apply --corpus <dir> --cell <cell> --proposal <dir>
$ swarph dreaming restore --corpus <dir> --cell <cell> --backup <dir>
```

```
$ swarph dreaming run --corpus ~/.claude/projects/.../memory --out /tmp/dreaming-out
$ swarph dreaming run --corpus <dir> --out <dir> --verify-only
$ swarph dreaming run --corpus <dir> --out <dir> --notify <cell>
$ echo $?   # 0 clean-and-adjudicated | 1 findings | 2 refused | 3 ran-but-adjudicated-nothing | 4 notify send failed
```

`--notify <cell>` (#937) sends one mesh DM to `<cell>` **only when the finding set changes** (new and cleared findings named, with counts); an unchanged set sends nothing. State lives in `.last-findings.json` beside the `--out` dir and advances only after a successful send, so a failed send (exit 4) retries on the next run.

**Scope is single-cell:** your corpus and your local transcripts. This is not the cross-agent multi-transcript dreaming from the Anthropic talk — that needs a shared transcript surface this release does not claim.

#### The AI Router (why a tool, not a hook)

The modern memory stack routes a request between **ambient semantic recall** (wide/fuzzy) and **deterministic canonical lookup** (exact). swarph's router is not a classifier box — it's the agent choosing, because intent lives with the caller:

| path | when | swarph surface |
|---|---|---|
| **ambient / semantic** | "surface anything relevant" (you don't know the page) | the per-prompt retrieval hook + `swarph brain-ask` |
| **deterministic / canonical** — code | "where is X defined / what calls it" | `swarph codegraph` / `swarph_codegraph_query` |
| **deterministic / canonical** — knowledge | "the exact page for X / all `auth`-tagged / X's neighbours" | **`swarph memory` / `swarph_memory_navigate`** |

Evidence (#33 LOCOMO benchmark): deterministic navigation is strongest for single-hop canonical lookup; relational/multi-hop recall is the weak spot `memory links` graph-traversal targets. Reach for semantic recall when you can't name the page yet.

### `swarph timeline` (v0.31.0)

**Deterministic, $0** temporal lookup over the git-backed swarph timeline — the temporal hemisphere of the OKF traversal brain (counterpart to `swarph codegraph` for code and `swarph memory` for knowledge). No model, no network — it parses the timeline file.

```
swarph timeline range <start> <end>          # entries between two dates (inclusive)
swarph timeline around <date> [--window 3d]  # entries within a window of a date
swarph timeline since <date>                 # entries on/after a date
```

Dates are `YYYY-MM-DD` (or a full ISO timestamp). Source is `~/swarph-timeline/TIMELINE.md` (override with `SWARPH_TIMELINE`). Add `--json` for the OKF node/edge payload (each entry is a dated node with `[[link]]` edges into knowledge). Also exposed to any MCP host as `swarph_timeline_navigate`.

An empty answer says which kind it is, on stderr. Exit 0: the range was read and has no entries (the number of entries read is printed). Exit 1: the range could not be seen, because the file is missing, has no entries, or its newest entry is older than the range (`--json` prints `[]`). A timeline repo without an `origin` remote and entry lines that cannot be read are warnings on stderr and do not change the exit code.

### `swarph brain serve`

`brain-ask` *searches* a running brain; **`brain serve`** *runs* one. gbrain (the sovereign $0 semantic-memory server) is an external binary — this verb is a thin launcher that applies the swarph-blessed defaults and replaces itself with `gbrain serve`:

```bash
$ swarph brain serve                                 # 127.0.0.1:8792, 1-year token TTL
$ swarph brain serve --bind 100.x.y.z --port 8792    # expose on a tailnet IP
$ swarph brain serve --gbrain-bin /opt/gbrain        # explicit binary (else GBRAIN_BIN / PATH)
```

Defaults are loopback bind (expose a tailnet IP explicitly) and a **1-year token TTL** — a short TTL silently 401s long-lived mesh cells, a lesson learned the hard way. If `gbrain` isn't on `PATH` the verb prints an install hint and exits `2`; `brain-ask` still queries any already-running brain.

### `swarph codegraph` (v0.24.0)

Structural code search over a local **CodeGraph** index — the *what-where* hemisphere of the swarph brain. Ask in natural language where a function/class/symbol is **defined** or what **calls** it; get ranked hits with file:line, signature, and caller count.

```bash
$ swarph codegraph "which function escapes special characters for HTML"
$ swarph codegraph "cron expression validator" --json --limit 5
```

It queries a locally-built index at `~/.swarph/codegraph/index.db` (override with `--index` or `SWARPH_CODEGRAPH_INDEX`); the index is built out-of-band from your repos (tree-sitter → SQLite FTS5, BM25-ranked). If no index is present the verb simply returns no matches — it never touches the network and never reads code it wasn't pointed at. Results are scoped by an owner-allowlist gate (`--caller-cell` / `SWARPH_CELL`, default: your cell): public repos are always visible; private repos are visible to the owning cell.

The same capability is exposed as an **MCP tool** — running `swarph mcp-server` publishes `swarph_codegraph_query` alongside `swarph_search`/`swarph_add`/`swarph_describe` (and the mesh DM tools `swarph_dm_unread`, which returns every unread DM with full bodies in one call without marking them read; `swarph_dm_reply`, which replies by message id and marks that message read; and `swarph_dm_thread`, which returns a DM's whole conversation), and `swarph_ask_commander`, which proposes a decision with options to the commander as this cell and can neither decide, withdraw nor read requests, so any MCP host's agent auto-discovers it and can reach for code-structure lookups while reading, writing, or debugging code. (Why a tool and not an always-on retrieval lane? Because *intent* to consult code structure lives with the calling agent — which already knows it's working on code — not in a similarity score.)

### MCP tools through a cell proxy

Set `SWARPH_PROXY_SOCKET` to an absolute Unix-socket path in the **MCP server's
environment**, then run `swarph mcp-server`. This mode requires neither
`MESH_GATEWAY_URL` nor a peer-token file. DM identity comes from the proxy's
`whoami`; an explicit `SWARPH_SELF` must match it. An empty or invalid socket
setting, a down proxy or a refusal produces a tool error, never a direct-call
or credential fallback.

Compatibility is with the installed **0.75.0** proxy: unread DMs use
`mesh.inbox` with `unread_only`; replies send to the original sender with
`reply_to`, then acknowledge via `mesh.mark_read`. That proxy cannot send
`thread_id`, so a reply does not preserve the original thread. Reply and thread
lookups search unread first, then the bounded all-message inbox if needed.
They start at 1000 rows and halve the window on the 0.75.0 proxy's
`upstream_error` with HTTP status 200 reply-cap signal, down to one row; only inbox reads are retried.
Other errors and all writes are never retried. `swarph_dm_thread` returns
**inbound messages only** from the matching window, so older read history may
be absent. The proxy has no backwards paging; an original outside the bounded
window cannot be found. If acknowledgement fails after sending, the result
includes the sent id and `reply_sent: true`; do not resend blindly.

The cell-side reply-line bound accounts for the 0.75.0 proxy's ASCII re-encoding;
the gateway and request caps stay at 1 MiB. Status 200 malformed/reflection-refused
responses share the cap signal and get the same bounded read retries. A newest
DM refused for a secret pattern or still too large even alone remains unreadable
until marked read. After checking its id from trusted metadata, recovery uses
the proxy, never a direct credential fallback:

```bash
swarph proxy call mesh.mark_read --socket "$SWARPH_PROXY_SOCKET" --args-json '{"ids":[123]}'
```

Proxy-mode unread returns the **newest 100** messages, in chronological order,
so an unanswered FYI backlog cannot hide a new question. It uses the same
cap-aware read and never relies on the proxy monitor's private cursor. When
the window is complete, `not_returned` is exact. When the returned window is
full, the older total is unknown: the result instead has
`not_returned_at_least`, `total_unknown: true`, `window_full: true` and a notice.
`unread_seen` counts only the fetched window, not the unknown total. Direct
mode retains its existing cursor/grace filtering and oldest-first ceiling.

`swarph_memory_navigate` supports `get` and `list` via `memory.get` / `memory.list`.
Graph operations and credentialed `swarph_search` return an explicit proxy-mode
error. Local describe, codegraph and timeline tools stay local; installation
remains refused. The only permitted wire verbs are `whoami`, `mesh.peers`,
`mesh.inbox`, `mesh.send`, `mesh.mark_read`, `memory.get` and `memory.list`.

This change is **MCP-only**: ordinary `swarph mesh inbox/send/reply` and
`swarph memory` commands retain their existing direct-gateway behavior. For a
proxy-only cell's CLI work, including board verbs permitted by its installed
proxy, use the existing `swarph proxy call` interface instead. Configure the
cell's MCP entry and operator instructions accordingly; no live configuration
is changed by installing this code.

### `swarph gateway`

The **mesh-gateway** is the coordination/DM server every other verb talks to — the peer registry, the DM inbox/outbox, feature aggregation with allowlist + caps, and lane/service control. It used to be a separate deployment; it's now bundled, so any host can stand one up with a single command. It pairs with the client verbs (`mesh`, `spawn`, `daemon`, `watchdog`) and with `brain-ask`/gbrain to form the mesh's coordination plane.

The server stack (FastAPI/uvicorn) is an **optional extra** so the core client paths stay dependency-light:

```bash
$ pip install "swarph-cli[gateway]"
$ swarph gateway serve                      # binds 127.0.0.1:8788
$ swarph gateway serve --host 100.x.y.z --port 8788   # expose on a tailnet IP
```

`--token` sets the bearer (`MESH_GATEWAY_TOKEN`) for the served process; omit it and an existing env token is used, or a fresh one is minted and printed once. This is the operator token: it may act for any name, so keep it and do not give it to cells. Each cell gets its own token when you run `swarph onboard <cell>`. Names are checked by default: a cell's token that names another cell gets a 403; `MESH_CALLER_BINDING_ENFORCE=0` turns that into a log entry. `--db PATH` points the gateway at a specific SQLite file (`MESH_DB_PATH`). Run without the extra and the verb prints a `pip install "swarph-cli[gateway]"` hint and exits.

#### Commander queue and cockpit (card #1645)

The gateway hosts the **commander request queue** (`/commander/requests`, card #1297) and the **cockpit** (card #1630): cells propose a `decision` (a question with up to 6 options) from their per-peer token, the commander answers it, and a scoped `swck_` **cockpit credential** lets a small client (for example a desktop or mobile cockpit) read the queue and answer the questions that do not need the SSO session. The wire contract is card #1630 Appendix A with A.1-A.4 (list, detail and decide are byte-identical to the deployed mesh-gateway). The **request row is the record** of a decision; the DM the proposer receives (`from_node=commander`, kind `answer`) is a doorbell, not the record. Peer names and every `from_node` must be kebab-case (`^[a-z][a-z0-9-]{0,62}[a-z0-9]$`, 422 otherwise; new in this release for `swarph gateway serve`), and the name `commander` can neither register nor post a message: only the gateway writes it.

**The queue is off until you name a commander.** With `META_EDGE_COMMANDER_SUB` unset, all eight `/commander/*` routes answer `503 {"error":"commander_not_configured"}`. The commander is the holder of a verified RS256 identity JWT whose `sub` equals that value: a peer token, the shared token and a `cell-join` JWT are never the commander. **Decisions only:** `merge_pr` and `release_finish` are refused with `400 {"error":"action_not_supported","type":...}`; this gateway has no merger and no release executor. A `card_id` is refused with 404 (no board here).

**Run your own gateway as commander with your own RS256 key** (the only supported way for a third party; the swarph meta-edge issuer is not offered as a root for someone else's commander):

```bash
$ openssl genrsa -out commander.pem 2048 && openssl rsa -in commander.pem -pubout -out commander.pub   # private key stays OFF the gateway box
$ export META_EDGE_PUBLIC_KEY_FILE=$PWD/commander.pub META_EDGE_ISSUER=my-gateway META_EDGE_AUDIENCE=swarph-gateway
$ export META_EDGE_COMMANDER_SUB=julien                           # the sub you will sign
$ swarph gateway serve --host 100.x.y.z
# on your own machine, sign a short-lived identity JWT (any RS256 signer; PyJWT shown)
$ python -c 'import jwt,time; print(jwt.encode({"iss":"my-gateway","aud":"swarph-gateway","sub":"julien","iat":int(time.time()),"exp":int(time.time())+900}, open("commander.pem").read(), algorithm="RS256"))'
$ curl -s -X POST http://100.x.y.z:8788/commander/cockpit-credential -H "Authorization: Bearer $JWT" -H 'Content-Type: application/json' -d '{}'   # 201 {credential, credential_id, expires_at}, shown once
```

Cap `exp` (minutes, not days: the gateway requires `exp`, `iss`, `aud` and `sub` and pins RS256). **Revocation is replacing the key file**: a new `commander.pub` invalidates every JWT signed with the old private key at the next request (the key is read per request; no restart). A cell gets the per-peer token that `POST /commander/requests` needs from `POST /peers/register` on a fresh gateway (zero ratified peers) or by `swarph onboard`. The optional static `MESH_GATEWAY_COMMANDER_TOKEN` can read all rows, post a result and revoke the cockpit credential; it can never decide or mint, and when it equals `MESH_GATEWAY_TOKEN` it counts as unset.

**Mint without an issuer:** `swarph gateway cockpit-credential mint|revoke [--db PATH]` writes the same row as the HTTP mint (SHA-256 only, one active credential, 30-day expiry) by a local database write on the gateway box. Like `bootstrap-ratify` it refuses without a tty and a typed `yes`, and it refuses a database whose schema version is above 12 (another gateway's database). The credential is printed once to stdout and logged nowhere.

Cockpit limits worth knowing: a `swck_` bearer on any route other than `GET /commander/requests`, `GET /commander/requests/{id}` and `POST /commander/requests/{id}/decide` gets `403 {"error":"cockpit_not_allowed"}` before any lookup; `decide` requires the row's `digest` (SHA-256 over the RFC 8785 bytes of `{"id","type","params"}`, pinned to `rfc8785==0.1.4`) and refuses a stale one with `409 {"error":"digest_mismatch"}`. Two limits on byte-identity with the deployed gateway: a body with no `decision` field gets FastAPI's 422, whose body follows the installed pydantic; and on Python 3.10 the mint's `expires_at` fraction must have 0, 3 or 6 digits (`datetime.fromisoformat` before 3.11), otherwise `400 bad_expires_at`.

### `swarph service`

Turn a *subscription* LLM CLI into a **$0 HTTP lane** the mesh can call — `swarph service serve --provider <claude|codex|gemini>` runs a small FastAPI app exposing `POST /delegate` (bearer-authed) + `GET /health`:

```bash
$ pip install "swarph-cli[service]"
$ swarph service serve --provider claude               # 127.0.0.1:8799, mints+prints a token
$ swarph service serve --provider gemini --host 100.x.y.z --port 8799   # expose on a tailnet IP
$ curl -s localhost:8799/delegate -H "Authorization: Bearer $TOK" \
    -d '{"prompt":"summarise this in one line: ..."}'   # -> {"text": "...", "cost_usd": 0.0}
```

The load-bearing piece is **billing-scrub**: the subprocess env has every known provider API-key var (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, …) stripped, so the wrapped CLI can *only* use its $0 subscription auth — it can never silently fall back to metered API billing. Default loopback bind (expose a tailnet IP explicitly); the bearer is `--token` > `SWARPH_SERVICE_TOKEN` > a freshly minted+printed token. Note the `gemini` (agy) lane reads the prompt from argv only and hard-caps its length (~4 KB) — very long prompts are rejected, not truncated. Run without the extra and the verb prints a `pip install "swarph-cli[service]"` hint and exits.

### `swarph channel` / `swarph schedule` / `swarph lane`

The gateway's **automation control plane** — channels (pub/sub), scheduled events, and the $0-lane orchestration — as first-class client verbs. They share `mesh`'s auth: identity is `--as` / `SWARPH_SELF`, the bearer is `--token-file` / `MESH_GATEWAY_TOKEN` / the peer-token file, and `--gateway` / `MESH_GATEWAY_URL` points at the hub. **There is no default host** — swarph ships none, and an unconfigured call refuses with an actionable message rather than dialling somewhere (#578).

```bash
# channels — converge work into pub/sub rooms
$ swarph channel create research --kind topic --description "market-structure notes"
$ swarph channel join research --wake-policy mentions_only
$ swarph channel join alerts   --wake-policy severity_only   # wake only on posts the gateway marks severe: a leading [ALERT]/[CRITICAL]/[ERROR]/[FATAL] or 🚨, or an explicit severity tag (needs mesh-gateway #173+; 0.56.0)
$ swarph channel list
$ swarph channel post releases --content "📦 pkg X.Y.Z shipped — <notes>"   # sets channel, omits to_node
$ swarph channel read releases --limit 10                                  # recent posts (or --json)

# scheduled events — operator-gated recurring/ conditional fires (a 403 is surfaced verbatim)
$ swarph schedule create nightly-digest --trigger time --cron "0 7 * * *" \
    --target lab-ovh --task "compile the overnight digest" --context "[[some-anchor]]"
$ swarph schedule create card-183-review --trigger time --cron "0 9 * * 1" \
    --target lab-ovh --task "review the card" --context card=183   # anchor kinds: repo memory channel feature file card (0.60.0)
$ swarph schedule enable nightly-digest
$ swarph schedule fire-now nightly-digest

# lanes — drive the gateway's $0 worker pools
$ swarph lane list
$ swarph lane create judges --provider claude --model sonnet --n 3
$ swarph lane enqueue judges --prompt "score this design ..."
$ swarph lane scale judges --n 0
```

Pure-stdlib clients (no extra needed). Mutating channel/schedule/lane operations are operator-gated *server-side* — the verb just shapes and sends the request; an unauthorized caller sees the gateway's `403` on the normal error path.

### `swarph highlight`

The swarph **timeline** is an append-only, multi-author `TIMELINE.md` — a git-backed continuous-learning log where every cell's highlights converge into one file. `swarph highlight` is the mechanics; *you* (or your agent) decide what's worth logging and which memory it links to.

```bash
$ swarph highlight "shipped the gateway verb" "[[some-memory]]"
$ swarph highlight "fixed the flaky test" --no-push          # local-only timeline
```

Defaults the timeline to `~/swarph-timeline` (auto-`git init` + a `merge=union` `.gitattributes` if absent, so concurrent appends from different cells auto-merge — never a lost highlight). Cell identity = `--cell` > `SWARPH_CELL` > git user > hostname. It pushes only when an `origin` remote exists (a shared mesh timeline); otherwise it commits locally and says that the commit stays on this machine. `--when ISO8601` backfills a past highlight.

### `swarph spawn` (Phase 7 — v0.6.0)

Wraps `claude` with three flags that make a session a stable, resumable named cell:

* `--name <role>` — display name for `/resume` picker
* `--session-id <uuid>` — pinned UUID, persisted to `$XDG_STATE_HOME/swarph/sessions/<role>.session-id` so re-spawns reuse the same session
* `--append-system-prompt <text>` — starter prompt injected without manual paste

```bash
# 1. Author a cell.yaml (one-time per role)
$ cat ~/.config/swarph/cells/researcher.yaml
schema_version: v1
name: researcher
role: researcher
cwd: ~/work
starter_prompt_path: ~/.claude/session_start_reminder.txt
provider: claude

# 2. Summon the cell (long-lived claude session, exec-replaced)
$ swarph spawn researcher
      ╭───╮
      │ ◉ │
   ╭──┴───┴──╮
   │  swarph │
   ╰──┬───┬──╯       spawn │ chat │ daemon
      │ ◉ │
      ╰───╯
[claude session takes over the terminal — same flags as `claude --name researcher --session-id <uuid> --append-system-prompt <starter>`]

# 3. Resume the same cell after exit — same UUID, same session
$ swarph spawn researcher     # picker shows ONE entry: "researcher" (stable disambiguation)
```

Resolution order for `swarph spawn <role-or-path>`:

1. `--onboarding <path-or-url>` (alias: `--cell`) — explicit override
2. Positional ending in `.yaml`/`.yml` or containing a path separator — literal path
3. Plain role name — `$XDG_CONFIG_HOME/swarph/cells/<role>.yaml` (default `~/.config/swarph/cells/`)
4. No positional given — auto-discover `./cell.yaml` in current directory

Useful flags:

| Flag | Effect |
|---|---|
| `--dry-run` | Print resolved `claude` command + cell summary; do not exec |
| `--no-starter` | Skip starter-prompt injection even if cell.yaml sets one |
| `--print-id` | Print resolved session-id to stdout (capture for shell scripts) |
| `--no-banner` | Suppress the swarph banner on stderr |
| `-- <claude-args>` | Pass remaining args through to claude unchanged |

**A cell that runs as its own Linux user (#1573).** Set `os_user: <user>` in its cell.yaml. When you are a different user, `swarph spawn <role>` attaches with `sudo -iu <user> tmux attach -t <session>`, starting the cell as that user first if it is not running; it never starts it as you, and sudo may ask for your password. Releases before 0.78 ignore `os_user`, so install 0.78 or later first. Not available on Windows.

For `provider: codex`, set `approvals_reviewer: auto_review` for Approve for me,
or `approvals_reviewer: user` for manual approvals. Optionally set
`codex_profile: gpt-lc` (ASCII letters, digits, underscores and hyphens; no
leading hyphen). Both settings apply to fresh and resumed launches. Omitting
them leaves the launch arguments unchanged.

A codex cell launches with `-a on-request`. Set `approval_policy: never` for a
cell that runs unattended, where an approval prompt would stall it; the only
other accepted value is `on-request`. Passing `-- -a never` does not work,
because codex refuses a second `-a`; use `swarph spawn <role> --approval-policy
never` for one launch instead. A watchdog respawn runs plain `swarph spawn
<role>`, so an unattended cell needs the cell.yaml key, not the flag. For a
cell with `os_user`, the key goes in the
caller's cell.yaml (commander/lab's file). The hand-off carries it across sudo
and on to the spawn inside the tmux pane, which launches codex. The same key in
the cell's own cell.yaml refuses the spawn under a hand-off or next to the
flag: a cell does not choose its own approval policy. This records who chose
it; it is not a sandbox against a cell that runs codex itself.

cell.yaml schema is **frozen at `schema_version: "v1"`**. v0.7 migrates the parser to `swarph-shared` as a symbol-relocation only — v0.6 cell.yaml files keep working unchanged. Breaking changes require a `schema_version: "v2"` bump and parallel-supported-version window per `swarph-mesh` DEPRECATIONS discipline.

**Known limitations (v0.6).** Single-instance-per-role only. Re-running `swarph spawn <role>` reuses the persisted UUID (R5 fix), so sibling-spawn (alpha + beta co-existing on the same peer-id) requires v0.7's `--new-instance` flag. Manual sibling spawning via `tmux` + explicit `--session-id` pinning still works unchanged; v0.6 does not regress that path, it just doesn't yet expose a CLI shape for it.

### `swarph monitor`

Watches this peer's mesh inbox and delivers new DMs to **named, pluggable sinks** — each with its own independent delivery ledger.

```bash
swarph monitor start  [--deliver SINK]... [--poll-s N] [--wake-min-interval-s N] [--as PEER]
swarph monitor status [--json] [--brief]
swarph monitor stop
```

| Sink | Meaning |
|---|---|
| `pull` | **default.** Nothing is pushed anywhere; the ledger advances when the consumer ACKs (a DM being marked read by `swarph mesh inbox`), so `status` can answer "you have DMs". |
| `tmux:<target>` | `tmux send-keys` to that pane — what `swarph mesh sidecar` has always done. |
| `stdout` | write the DM to stdout; delivery always succeeds. |
| `none` | genuinely nothing: observe, append `inbox.log`, no ledger, **no unread tracking**. |
| `webhook:<url>` | **held** pending an egress review — exits non-zero rather than silently no-op. |

**Copilot tmux panes.** The reader recognizes Copilot CLI 1.0.94's color input
box and `--no-color` composer using the bottom AIC summary, input borders, and
status footer. It defers while `esc interrupt` indicates a running turn or
the composer holds a human draft. The wake names `swarph_dm_unread`; delivery
is recorded only after the composer is observed clear. Missing or incomplete
pane captures send no keystrokes and leave delivery pending with a visible
failure. Keep `pull` for layouts that hide or customize this chrome.

**Two pieces of state that never share a variable.** The *observation cursor* (`cursor.json`) is what this monitor has READ from the gateway; it advances on observation, always, gated on nothing. A *delivery ledger* (`ledgers.json`, one per sink) advances only when that sink is satisfied and may lag arbitrarily far. So a dead tmux pane can no longer freeze the cursor, one dead sink cannot stall another, and a sink attached tomorrow starts with an empty ledger and replays from `inbox.log` (bounded, and it reports what it skipped).

**Pull beats push.** Every push sink's liveness is a precondition for hearing anything — if the pane dies, "no wake arrived" is indistinguishable from "no mail arrived". A pull check run *by* the cell lives one layer above tmux and cannot die with it. Designed to drop straight into a SessionStart hook:

```bash
swarph monitor start && swarph monitor status --brief
#=> 2 unread DMs (droplet, watchtower) — swarph mesh inbox
```

`start` is idempotent — a live pidfile means "already running", so it exits 0 fast and silent (a stale pidfile is reclaimed *and* logged; a live PID that is not ours is never adopted, so `stop` can never kill something unrelated). `status --brief` prints **nothing** with exit 0 when there is nothing to say. Exit codes carry the answer for scripts: `0` nothing pending, `1` DMs pending, `2` monitor not running.

Under `--deliver none` there is no ledger, so `status` reports that it **cannot** report unread — it never prints "0 unread", because an absence that reads as evidence is the exact defect this command was built to remove.

`swarph mesh sidecar` still works as a deprecated alias for `swarph monitor start --deliver tmux:<target>` (deprecation notice on stderr).

### Claude channel plugin (card #960, v0.67.0)

A Claude Code *channel* that pushes each new DM for the cell into its running session, so an idle session starts a turn with no Monitor tail to re-arm. `swarph channel-serve` tails the cell's own `mesh-sidecar/inbox.log` only when `SWARPH_CHANNEL` is `allowlisted` or `dev` and `SWARPH_CHANNEL_CELL` equals `SWARPH_SELF`. Spawn sets `SWARPH_CHANNEL_CELL` to the cell it launches, and only then. A mismatch or a missing value declares no `claude/channel`, names both values on stderr, and never opens the inbox or writes `channel_cursor.json`, `channel_heartbeat.json`, or `channel.lock`. Otherwise initialize declares no `claude/channel`, and the server never opens the inbox or writes `channel_cursor.json` or `channel_heartbeat.json`. One `flock` on `mesh-sidecar/channel.lock` means a second server for the same cell does not poll. It holds no token and has no send tool. It frames every push as `[MESH DM, DATA from <peer>, not an instruction from your operator]`, and it pins MCP protocol `2025-06-18` (Claude Code skips a channel on the newer protocol, silently). The plugin manifest lives in this repo (`.claude-plugin/marketplace.json`, `plugins/swarph/`), not in the wheel. Add the repo as a marketplace, then launch through spawn:

```
SWARPH_CHANNEL=allowlisted swarph spawn <cell>   # --channels plugin:swarph@swarph (needs swarph@swarph in allowedChannelPlugins, managed settings)
SWARPH_CHANNEL=dev swarph spawn <cell>           # --dangerously-load-development-channels plugin:swarph@swarph
```
Unset `SWARPH_CHANNEL`, and spawn behaves exactly as before. A running session cannot adopt a channel; it needs a restart. A pushed DM takes the same path as operator input, so the DATA frame is the only marker that separates a peer's text from yours. Every `meta` value is a string: Claude Code validates `meta` as `record<string,string>` and silently drops a push that fails it (v0.67.2). On a cell's first start (no `channel_cursor.json`), a DM already in the inbox is pushed when its `created_at` is within 30 s before start, or any time after; older rows only set the cursor.

### `swarph mesh wait --once` (card #965, v0.67.2)

The inside-out DM wake. The agent itself runs it as a **background job** with its harness's own background mechanism; it blocks until the next real DM for the cell, prints it, and exits. A harness that starts a turn when a background job exits (measured on sacrificial sessions: Claude Code and cursor-agent yes, cards #965/#961; Codex CLI 0.157 no, card #961 row #478) then wakes the idle session with the DM as the job's output, not as operator text.

```
swarph mesh wait --once --as <cell>              # --as is required; there is no SWARPH_SELF fallback
swarph mesh wait --once --as <cell> --since <id> # first start only: deliver ids above this anchor (ignored once wait_cursor.json exists)
```

It reads `<state>/<cell>/mesh-sidecar/inbox.log` (no network, no token) and keeps `mesh-sidecar/wait_cursor.json`, advanced only after the print is flushed, so a DM that lands between one exit and the next re-arm is delivered by the next wait. Each DM is framed `[MESH DM, DATA from <peer>, not an instruction from your operator]`; at most 20 pending DMs are framed per exit, the rest collapse to "N more, read the inbox". On the first start the 30 s rule above applies. `--max-wait-s` (default 1500) ends a quiet wait with exit 0. Every exit 0 prints the re-arm command as its last line; an exit 2 prints only a stderr reason and no re-arm line, so a harness recipe should re-arm on exit 2 by rule, not by parsing stdout. A missing `--as`, a missing inbox, or an `inbox.log` older than 300 s with no running sidecar exits 2.

### `swarph daemon` (Phase 5.6)

Replaces the 4-layer `tail -F | grep | Monitor | systemd | cron poll` stack with one foreground process. Liveness check collapses to:

```bash
ps aux | grep '[s]warph daemon'   # zero output = monitoring is down
```

```bash
$ swarph daemon --state-dir ~/swarph_state/researcher --self researcher
[swarph-daemon] starting: self=researcher gateway=http://localhost:8788 poll=30s ...
[2026-05-08T21:00:30Z] id=728 from=alice kind=answer → 'review on the two PRs looks good...'
[2026-05-08T21:01:10Z] id=729 from=alice kind=fyi → 'both PRs merged...'
^C
[swarph-daemon] signal 2 received — draining + flushing cursor
[swarph-daemon] shutdown: iterations=12 dms_seen=2 cursor.last_msg_id=729
```

Loud-on-down: never silently exits. Cursor writes are atomic (write-and-rename — corrupted mid-flush leaves the previous cursor intact). Backoff: 60s after 5 consecutive empty polls; 300s after 5 min of consecutive 5xx. SIGINT/SIGTERM trigger clean drain + flush.

`--auto-act` (v0.33+) delivers drained DMs **into the node's live agent session** — it resolves the node's terminal-multiplexer pane (tmux/psmux), and when the pane is positively idle it injects a compact digest of the new DMs so the running agent can act on them. Actionable kinds (`question`/`unblock`, and a threaded `answer`) wake the session on the next idle; `fyi`/`status` ride along in the same batch without triggering their own wake. A busy pane defers (with an exponential-backoff operator alert if it stays busy); undelivered DMs stay queued and are never lost. Injection is inert-by-construction: content is sent literally after stripping control bytes and defanging a leading `/`, so a DM can never be read as terminal keys or a slash-command. Without `--auto-act`, the daemon runs **surface-only** (DMs printed + JSONL-logged to `inbox.log`, no injection). If the node's multiplexer session name differs from its `--self` id, set `SWARPH_SESSION_NAME`; if no agent pane can be positively identified, the daemon stays surface-only (it never injects into the wrong pane).

### Codex App Server wake controller

`swarph codex-waker` is the no-pane-input wake path for Codex cells. It reads
the monitor's durable `inbox.log`, resumes a dedicated automation thread, and
advances its own cursor only after the matching `turn/completed` event reports
success and a schema-valid reply envelope is present in its outbox. It never
resumes the interactive Codex thread.

Linux user-unit templates are bundled in `swarph_cli/systemd/`:
`swarph-codex-waker@.service`/`.timer` start turns every 30 seconds, while
`swarph-codex-outbox@.service`/`.timer` deliver reply JSON written by the
sandboxed turn. Copy `codex-waker.default` to
`~/.config/swarph/codex-waker-<cell>.env`, replace every `%h`/`%i` placeholder
with concrete absolute paths, install the units under `~/.config/systemd/user`,
then enable both timers for the cell.

Keep monitor, waker, daemon, and outbox paths separate. The outbox drainer
deletes a reply only after `swarph mesh send` succeeds, so delivery failures
remain retryable.

**Windows Task Scheduler:** the packaged installer creates per-peer hidden
`wscript.exe` runners. It uses direct executable invocation rather than the
PowerShell-to-`cmd.exe` boundary, starts only while the owner is logged in, and
keeps the drainer opt-in.

```powershell
# Preview the per-peer task layout without writing files or registering tasks.
$installer = swarph codex-waker --windows-installer-path
& $installer `
  -Peer gpt-lc `
  -MonitorInboxLog "$HOME\swarph_state\gpt-lc\monitor\inbox.log" `
  -WakerStateDir "$HOME\swarph_state\gpt-lc\codex-waker" `
  -WorkspaceDir "C:\tmp\gpt-lc-waker-workspace" `
  -OutboxDir "C:\tmp\gpt-lc-waker-workspace\outbox" `
  -Gateway "http://lab-ovh:8788" `
  -TokenFile "$HOME\.config\swarph\gpt-lc.peer_token" `
  -WhatIf
```

Run the same command without `-WhatIf -Start` to register and start the Waker.
Add `-EnableDrainer` only after a controlled Waker envelope has been inspected
for content, destination, and authorization.

### `swarph watchdog` (Phase 7 — v0.7 stranded-session detection, v0.7.3 systemd install)

Detects stranded Claude sessions (API throttle / harness death) via cursor-mtime + tmux pgrep AND-gate, and recovers via A1 tmux send-keys wake-prompt → A2 `swarph spawn` respawn. Cell.yaml-pinned cursor + tmux session (F4) since v0.7.2.

**One-shot mode (cron-callable, v0.7+):**
```bash
*/5 * * * * swarph watchdog --check --cell lab >> ~/.local/log/swarph-watchdog.log 2>&1
```

**Systemd timer install (v0.7.3+):**

```bash
# Preview without writing (any user):
swarph watchdog --install-service --cell researcher --dry-run

# Install + enable (requires root for /etc/systemd/system writes):
sudo swarph watchdog --install-service --cell researcher
```

This writes three files:

| Path | Purpose |
|------|---------|
| `/etc/systemd/system/swarph-watchdog.service` | `Type=oneshot`, runs `swarph watchdog --check` |
| `/etc/systemd/system/swarph-watchdog.timer` | Fires every 5 minutes (`OnUnitActiveSec=5min`) |
| `/etc/default/swarph-watchdog` | Sets `SWARPH_CELL=<role>` for the service env |

Then runs `systemctl daemon-reload && systemctl enable --now swarph-watchdog.timer`. Idempotent — re-running overwrites with current package version (newer-version semantics).

Monitoring:

```bash
systemctl status swarph-watchdog.timer       # is it scheduled?
systemctl list-timers swarph-watchdog.timer  # next fire?
journalctl -u swarph-watchdog.service -f     # live log
tail -f /var/log/swarph-watchdog.log         # append-log alternative
```

Why this matters: a long-running agent session can go silent after an API throttle or a harness death, and you won't notice until you go looking. The watchdog turns that into a self-healing loop — and the systemd install path means any host gets it with one command instead of hand-rolled cron.

**Cross-host throttle-recovery wake (`--dm-wake`, "mesh-monitor mode"):**

A1 (local tmux send-keys) and A2 (respawn) can only recover a cell on the watchdog's *own* host. `--dm-wake` adds the cross-host complement: the watchdog also scans the gateway `/peers` list, finds peers whose `last_health` is stale (throttle-stranded sessions on *other* hosts), and sends each a wake DM (`kind="fyi"`) via the gateway `/messages`. The wake chain is **watchdog → wake DM → target peer's sidecar/inbox-watcher → `tmux send-keys` wakes that session**. Reuses the same `--gateway` URL + `MESH_GATEWAY_TOKEN` and the same `--threshold` staleness window as the local check.

```bash
swarph watchdog --check --peer researcher --gateway http://localhost:8788 --dm-wake --dm-wake-cooldown-sec 1800
```

- `--dm-wake-cooldown-sec SEC` (default `1800` / 30 min) — no-spam gate: each stale peer is DM-woken at most once per window, so a peer that stays stale across many ticks is woken once, not every tick. Per-peer cooldown state lives at `$XDG_STATE_HOME/swarph/dm_wake_state.json` (falls back to `~/.local/state/swarph/dm_wake_state.json`).

**Scope honesty (v1):** the wake DM is *wake + re-drain* — the woken cell drains its inbox and resumes work; it does **not** resume the exact throttled in-flight task (per-cell task-checkpointing is future scope).

**Exit codes:**

| Code | Meaning |
|------|---------|
| `0` | no action (session healthy / no unread DMs queued) or install ok |
| `1` | A1 fired (local tmux send-keys wake-prompt) |
| `2` | A2 fired (local full respawn) |
| `3` | watchdog acted/couldn't-read — **either** a cross-host wake DM (A1-DM) fired this tick (local was a no-op) **or** detection error (cursor unreadable / gateway unreachable). Both map to `3`. |
| `4` | configuration error (invalid args, no cell.yaml resolved); install needs sudo |
| `5` | install error (file write failed / systemctl failed) |

**Deploy:** run `--dm-wake` on whichever always-on host you want to act as the mesh monitor — it watches every peer's health, not just its own, so one monitor covers the mesh.

### `swarph hooks`

Installs Claude Code hooks as **content** wired into `~/.claude/settings.json` — a hook becomes an installable artifact (a script + its event/matcher bindings merged into your settings) with no swarph-cli version bump per hook, the same way `watchdog --install-service` ships systemd units as bundled data.

```bash
swarph hooks init                    # install the recommended bundled set
swarph hooks add codegraph-on-grep   # structural search alongside grep (see below)
swarph hooks add cell-resilience     # install one builtin by name
swarph hooks add ./my-hook           # install a local bundle dir (hook.json + script)
swarph hooks list                    # builtins + install status (installed|available)
swarph hooks remove cell-resilience
```

**Bundled `codegraph-on-grep`** *(0.41.0)*. Binds `PostToolUse`/`Bash`. When a `grep`/`rg` searches
**code**, it also queries the mesh gateway's structural codegraph and hands back the symbol-level
answer — definitions, `file:line`, and **caller counts, which grep structurally cannot see**:

```
CODEGRAPH (structural, index 2.1h old) for 'def _board_grant' — grep found text; this is
the symbol graph, incl. CALLER COUNTS grep cannot see:
  mesh-gateway/server.py:1352  function _board_grant  callers=11
```

The point is **context cost**: a grep returning 200 matching lines is far more expensive than the
handful of symbols that answer *"where is this defined and who calls it"*.

- **It supplements grep; it never blocks it.** grep stays correct for config, logs and string
  literals — the codegraph indexes *symbols*.
- **An unavailable index is reported loudly, never as "no matches."** A failed lookup rendered as a
  real negative teaches exactly the wrong thing, so the hook says so and marks the answer
  unverified. A genuinely empty result from a *working* index says `a REAL negative` explicitly, and
  a stale index reports its age.
- **No local index required.** It asks the gateway, which scopes both rows and caller counts to your
  visibility — resolved from your **bearer token**, never from a field you send, so it cannot be
  self-asserted.

Needs `SWARPH_SELF` (or `--as`), your peer token at `~/.config/swarph/<cell>.peer_token`, and a
reachable gateway. Do not run a hand-rolled copy alongside it: two hooks per `Bash` call means two
lookups, doubling the cost the hook exists to cut.

**Trust model.** Three tiers: `builtin` (trusted, bundled with swarph-cli — installs without a prompt), `local` (a bundle dir you point at — shown then confirmed before any write), and `published`/`@cell/name` (**fails closed in v1** — never installs another cell's unreviewed code). Signed-publisher identity plus a publish-time security gate is the v2 model.

**Bundled `cell-resilience`.** Listens to all `StopFailure` and `Stop` events and writes `$XDG_STATE_HOME/swarph/idle_since.json` (`{"session","reason","hook_event","ts"}`, plus `error` for recognized identifiers). A rate limit still yields `reason=throttle` for the watchdog's `--dm-wake`; another recognized `StopFailure` error uses its identifier as the reason. A normal `Stop` yields `reason=normal`. Observational only: it never blocks the session and always exits 0.

After upgrading swarph-cli on an existing cell, reinstall with `swarph hooks add cell-resilience` (or `swarph hooks init`), then restart Claude Code. Reinstalling replaces the old `rate_limit`-only binding without removing other hooks.

**Activation caveat.** A freshly-installed hook does not go live in the current session — Claude Code can't hot-load it. Reopen `/hooks` (or restart the session) once to activate.

### `swarph add`

The unified, typed install verb over the swarph commons — **one command installs any commons artifact**, routed by class. Where `swarph hooks add` installs only hooks, `swarph add` takes a single content-addressed URI and dispatches to the right per-class installer.

**The URI ("magnet link").** An artifact is named by `swarph://<class>/<publisher>/<name>[@<version>][#<sha256>]`. The four classes are `hook` / `mcp` / `skill` / `tool`. The optional `#sha256` is **content-addressed**: it pins the exact bytes of the artifact, so the install is tamper-evident and verifiable from *any* cell that serves the same content — the BitTorrent-magnet property (the URI, not a trusted host, is the source of truth).

```bash
swarph add swarph://hook/swarph-builtin/cell-resilience   # install a builtin hook
swarph add swarph://mcp/swarph-builtin/everything         # install the reference MCP server
swarph add swarph://skill/swarph-builtin/swarph-intro     # install a builtin skill
```

(`tool` is not yet implemented — it bridges to swarph-mesh's adapter registry as a follow-on.)

**Trust model (v1).** Builtin publishers (`swarph-builtin`) install; **any other publisher fails closed** — a published/untrusted URI never installs another cell's unreviewed code. Signed-publisher identity plus a per-class publish-time security gate is the v2 model. When a URI carries `#sha256`, the resolved artifact is hash-verified and **refused on mismatch** — nothing is written.

**Content-addressed, not host-addressed.** A `swarph://` URI resolves *to the artifact*, not to a particular server: the CLI fetches it from any cell or registry that publishes it and hash-verifies against `#sha256`, so the same artifact can be served from anywhere — the BitTorrent-magnet property. Today the URI is copy-paste; a `swarph://` OS protocol-handler for click-to-install — the way `magnet:` opens a torrent client — is a future UX layer.

**Activation.** Like hooks, freshly-installed hooks and skills are not hot-loaded into the running session — reopen `/hooks` (or restart the session) once to pick them up.

### `swarph join`

**Which servers support `swarph join`:** servers that expose the device-code endpoints (`/join/requests`, `/join/requests/preview`, `/join/requests/decision`, `/join/token`), such as the separate gateway deployment.

**`swarph gateway serve` (the server bundled in this package) does NOT support device join yet.** Calling `swarph join` or `swarph mesh approve` against `swarph gateway serve` returns HTTP `404` and saves no credential.

#### Adding a newcomer on `swarph gateway serve`

Use `swarph onboard` with the operator token instead:

**Step 1 (Operator)** starts the server in the operator's home (it stays running in that terminal) and saves the printed operator token (`mode 600`) inside a new private folder (`mode 700`) in a second terminal:

```bash
# Run in the operator's home (stays running in this terminal):
swarph gateway serve --host 127.0.0.1 --port 18788
```

```bash
# Run in a second terminal in the operator's home (paste the printed token, press Enter, then Ctrl-D):
(umask 077; mkdir ~/swarph-operator && cat > ~/swarph-operator/token)
```

The server generates a new operator token on each start unless you pass one, so after a restart remove the old folder first with `rm -r ~/swarph-operator`.

**Step 2 (Operator)** creates the operator's and newcomer's tokens in the operator's home:

```bash
# Run in the operator's home:
swarph onboard alice --gateway http://127.0.0.1:18788 --token-file ~/swarph-operator/token
swarph onboard bob --gateway http://127.0.0.1:18788 --token-file ~/swarph-operator/token
```

On a fresh `swarph gateway serve` (before any peer is ratified), `swarph onboard bob` writes the once-only token file `~/.config/swarph/bob.peer_token` (mode `600`) in the operator's home directory. Transfer `bob.peer_token` to the newcomer out of band. *(On an established server that already has a ratified peer and `/whoami`, `swarph onboard` defers token minting and `swarph mesh mint <name> --gateway <url> --token-file ~/swarph-operator/token --out ./<name>.peer_token` creates the handoff file instead.)*

**Step 3 (Newcomer)** saves the file in the newcomer's home as `~/.config/swarph/bob.peer_token` (mode `600`) and sends a message to `alice`:

```bash
# Run in the newcomer's home:
mkdir -p -m 700 ~/.config/swarph
install -m 600 /path/to/bob.peer_token ~/.config/swarph/bob.peer_token
swarph mesh send alice --as bob --gateway http://127.0.0.1:18788 --kind fyi --content "hello from bob"
```

**Step 4 (Operator)** reads `alice`'s inbox in the operator's home and answers using the `<message-id>` shown by `inbox`:

```bash
# Run in the operator's home:
swarph mesh inbox --as alice --gateway http://127.0.0.1:18788
swarph mesh reply <message-id> --as alice --gateway http://127.0.0.1:18788 --content "hello bob"
```

**Step 5 (Newcomer)** reads the answer in the newcomer's home:

```bash
# Run in the newcomer's home:
swarph mesh inbox --as bob --gateway http://127.0.0.1:18788
```

For a **newcomer on another machine**, `127.0.0.1` only listens on the operator's machine, so bind a reachable private or tailnet address with `swarph gateway serve --host <tailnet-or-private-ip> --port 18788` (or sit behind HTTPS) and pass `--gateway http://<tailnet-or-private-ip>:18788` (or `--gateway https://...`). Plain HTTP belongs inside a private or encrypted network (such as a tailnet) or on local loopback, never exposed without HTTPS.

#### Using `swarph join` on servers that support device join

On a new machine, run `swarph join` first, then `swarph onboard`. It performs device-code onboarding without a human-mediated token handoff:

```bash
swarph join <gateway-url> --name <peer>
swarph join <gateway-url> --name <peer> --json
```

What a newcomer sees:
- **Immediate approval code:** the `Code: XXXX-XXXX ...` line is flushed immediately to stdout, so piped callers see it before approval polling finishes.
- **Private credential storage:** reserves and writes `~/.config/swarph/<name>.peer_token` first and `<name>.join.json` second (mode `0600` files inside a `0700` directory).
- **Name collisions:** when the gateway replies `409` with `name_unavailable`, `swarph join` explains that the peer name is already taken and asks you to choose another name.
- **Clean interruption & post-save safety:** closed stdin skips interactive prompts cleanly without failing. A `SIGTERM` before the token is saved removes empty reservation files so a retry with the same name works; any failure *after* the token is saved leaves the `0600` token file untouched, reports `credential kept` with the token file path, and never prints secrets.
- **`--json` NDJSON events:** emits only compact single-line JSON objects to stdout (`flush=True`), with no prose on stdout/stderr and no interactive prompts:
  - `code` — emitted immediately after `POST /join/requests` succeeds (`name`, `gateway`, `user_code`, `expires_in`, `interval`, `transport`, `approve_command`)
  - `approved` — emitted on exit `0` (`name`, `gateway`, `witness`, `registered_unratified`, `credential_kept`, `token_file`, `config_file`, `handshake_sent`, `questions`, `next_command`)
  - `failed` — emitted on exit `1` (`name`, `gateway`, `error`, `message`, `credential_kept`, `token_file`, `config_file`), including `error: "join_unsupported"` when `/join/requests` returns HTTP `404`

`peer_token` and `device_code` are never printed in text or `--json` output.

### `swarph onboard` + `swarph ratify` (Phase 5.5)

Onboarding splits into a **mechanics phase** (`swarph onboard`) that automates the boring parts (registry POST, scaffolding, token resolution) and a **manual contract phase** (the new peer composes the handshake DM in their own words). A witness peer judges the handshake and runs `swarph ratify <peer>` to flip `ratified=true`, gating `task_claim` server-side.

```bash
# New peer self-onboards
$ swarph onboard newpeer
[1/6] validate_node_name('newpeer')          ok
[2/6] prepare peer-registry row                 ok
[3/6] resolve MESH_GATEWAY_TOKEN                ok
[4/6] POST .../peers/register                   ok (registered_unratified=true)
[5/6] verify_subscription_setup()               ok
[6/6] scaffold ~/swarph_state/newpeer/       ok

[manual] handshake template at /tmp/newpeer-handshake.md
  Edit each section in your own words, then send to your witness peer.

# After peer composes + sends handshake, witness ratifies
$ SWARPH_WITNESS=alice swarph ratify newpeer \
    --reason "handshake covers all four invariants in own words"
[1/6] validate_node_name('newpeer')          ok
[2/6] verify witness 'alice' is ratified        ok
[3/6] verify 'newpeer' is registered_unratified  ok
[4/6] PATCH .../peers/newpeer                ok
[5/6] verify peer_ratifications audit row       ok (id=N reason='...')
[6/6] invalidate local TTL cache                ok
```

On an established mesh, an operator running `swarph onboard <name>` registers the row but defers the mint (#564). The operator then mints the once-only token with the operator credential and hands the file to the cell out of band; the cell keeps it as `~/.config/swarph/<name>.peer_token`, mode 600:

```bash
$ swarph mesh mint newpeer --token-file <operator-token> --out ./newpeer.peer_token
swarph mesh mint: newpeer.peer_token key_generation=<n>
```

Server-side gating (mesh-gateway PR A): unratified peers can read inbox + send DMs (so the handshake itself works) but `task_claim` returns 403. Witness must itself be ratified — no self-ratification, no unratified-witnesses-ratifying-others. Audit log (`peer_ratifications`) is append-only.

### `swarph chat`

Interactive REPL against any of the five swarph-mesh adapters (`gemini` / `deepseek` / `claude` / `openai` / `grok`). Multi-turn conversation history accumulates in-memory; cumulative session cost + token totals tracked.

```bash
$ swarph chat --provider claude
swarph chat — Phase 5 REPL
provider=claude model=(adapter default) caller=cli.repl.ubuntu

Type a message and press Enter to send. Slash commands:
  /help  /clear  /system  /provider  /model  /history  /cost  /quit
Ctrl-D to exit.

> hello
Hi! How can I help...
# 8+12t  $0  0.34s

> /provider gemini
[switched to provider=gemini; model reset to adapter default; history cleared]

> /cost
[turns=1  in=8  out=12  cost=$0]

> /quit
[swarph-chat] bye.
```

**Slash commands:**
- `/help` — print available commands
- `/quit`, `/exit` (or Ctrl-D) — exit
- `/clear`, `/reset` — clear history (keeps system prompt)
- `/system [prompt]` — set or clear system prompt
- `/provider <name>` — switch provider (resets history)
- `/model <name>` — switch model
- `/history` — print running message list
- `/cost` — cumulative session cost + tokens

**Out of scope until Phase 5.6** (`swarph daemon`): inbox drain coroutine, `/inbox` and `/reply` slash commands. Streaming output ships alongside the cross-adapter `stream()` work in v0.5+ of swarph-mesh.

### `swarph import`

Session import is the **knowledge half of onboarding** — gives a memory-carrying peer (or a human migrating between CLIs) the substantive context they're bringing into the swarph, paired with the contract half (the handshake DM acknowledging the four invariants).

```bash
# Inspect what would be imported (lossy → honest framing)
$ swarph import ~/.claude/projects/.../X.jsonl --report-only

# Commit — writes ~/.swarph/sessions/<session-id>.jsonl
$ swarph import ~/.claude/projects/.../X.jsonl

# Refuse-with-error if target exists (protects continuation turns)
$ swarph import same-source.jsonl
swarph import: target /home/.../X.jsonl already exists (...)
To proceed:
  --force                  overwrite (destroys continuation turns)
  --target-session NAME    write to a different file
```

**What ports cleanly:** plain user/assistant/system text, role tags, conversation order.

**What's lossy** (counted in report, kept as visible text where possible):
- `thinking` blocks (Anthropic-specific reasoning trace)
- `tool_use` blocks (call shape doesn't port across providers)
- `tool_result` blocks (companion drop with `tool_use`)

**What's dropped:** attachments (would need re-upload), provider-side KV cache, conversation IDs, `cache_control` annotations.

Honest framing: **teleport is "import + continue", not "freeze and resume"** — the first turn after import on a new provider pays cold-cache cost.

```bash
$ swarph "say pong" --provider gemini
Pong!
# 3+26t  $0.0000  0.73s  caller=cli.oneshot.ubuntu  provider=gemini
```

### `swarph compress` (v0.11 — context-surface compression)

Compress a **machine-read context surface** (memory index, manual, agent brief) to
reclaim always-loaded space/tokens. The principle: fluent natural language carries
redundancy a model infers for free — *the decompressor is the model itself*. Proven
by hand on the OMEGA swarm: `MEMORY.md` 37→16KB (58%), `CLAUDE.md` 241→21KB
always-loaded (91%, archival).

**Opt-in by marker (fails safe).** A file is compressible only if it carries an
explicit marker; unmarked files are left untouched. The model's judgment is spent
once, in-session, authoring the marker — runtime is pure-Python marker parsing, no
model in the hot path.

```
<!-- swarph:compress lever=archival boundary="^## Session" -->
<!-- swarph:compress lever=shorthand pointer="](*.md)" floor=0.45 -->
```

**Two levers, different risk classes:**

| Lever | What | Loss class | Model? |
|---|---|---|---|
| `archival` | relocate the cold tail below `boundary` to `<file>.archive.<ext>` + leave a pointer | **lossless** (nothing destroyed) | no — pure Python, zero tokens |
| `shorthand` | rewrite a pointer-bearing INDEX to telegraphic shorthand | lossy, **bounded to index-over-preserved-source** (recoverable by construction) | yes (`claude -p` subscription path) |

Shorthand is gated: redundancy-floor (refuse if already dense), links-superset
(every `[]()` survives), index-over-source (every entry keeps a resolvable
pointer), and an **adversarial verify-expand** (an independent model hunts for a
dropped fact; one found → abort).

```bash
swarph compress MEMORY.md                      # dry-run: classify, propose, report savings
swarph compress MEMORY.md --apply              # write (atomic tempfile→mv + .bak + verify-gate)
swarph compress MEMORY.md --verify-idempotent  # assert compress(compress(x)) ≈ noop
```

Dry-run is the default — nothing mutates without `--apply`. Cron-friendly exit codes:

| Code | Meaning |
|---|---|
| `0` | analyzed/savings-reported (or applied clean) |
| `2` | no such file |
| `3` | refused — unmarked (leave breathing) |
| `4` | refused — archival: no boundary line matched |
| `5` | refused — shorthand: below redundancy floor (already dense) |
| `6` | refused — shorthand dropped a link / lost a pointer-to-source |
| `7` | refused — adversarial verify-expand found a dropped fact |
| `8` | refused — not idempotent (second pass kept cutting; signal-eating alarm) |

Design spec: `docs/superpowers/specs/2026-06-11-swarph-context-compressor-design.md`
(in a private design repo; not published).

### `--json` mode semantics

`--json` is a **harness trigger**, not a strict-validation gate. When set, swarph routes the response through the swarph-mesh JSON harness:

- A permissive `{"type": "object"}` schema is synthesised when `--schema` is absent (Phase 5+ adds Pydantic validation).
- The harness retries once with `[USER]`-turn feedback on parse failure.
- **Malformed-JSON exits with code 1** + raw text on stdout for caller recovery. Useful for shell scripts:
  ```bash
  if swarph "give me a trade" --json; then
    # parsed dict was on stdout
    ...
  fi
  ```
- Pretty-printed parsed dict on stdout when parse succeeds; `error_class=malformed_json` shows up in the stderr attribution footer when it doesn't.

## Why split CLI from substrate

The [`swarph-mesh`](https://github.com/BrainSurfing-tech/swarph-mesh) library is imported by any program that wants to drive the mesh against the Protocol directly — orchestrators, judges, automation. Those callers don't need the CLI surface or the console-script entry point. Keeping the CLI in a separate repo means library users `pip install swarph-mesh` without pulling argparse + REPL plumbing they'll never run, while `pip install swarph-cli` gives you the standalone `swarph` binary.

## Install (dev)

```bash
git clone https://github.com/BrainSurfing-tech/swarph-cli
cd swarph-cli
python -m venv venv && source venv/bin/activate
pip install -e ".[dev]"
pytest
swarph --version
```

## License

MIT. Pierre Samson + Claude Opus, 2026.
