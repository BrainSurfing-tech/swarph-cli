# Changelog

## Unreleased

- redact (card #470): new `swarph redact FILE` cleans a handoff note, a retro or a log before it is shared; the commit scanner never sees those. It prints the cleaned text; `--check` prints only class and line number and ends with 1 if something was found; `--in-place` replaces the file in one step and keeps mode, owner and group, but not ACLs and extended attributes. It is only for a file and a folder that nobody else writes at that moment: just before the replacement it compares size, time, mode, owner, group and number of links and refuses a file that changed, but that is a last look and no lock. It is no tool for root in a folder that others can write. It uses the same redactor as outgoing messages, but `SWARPH_REDACT_OPTOUT` does not switch it off. A symlink, a folder, a missing file and a file that is not UTF-8 are refused with exit 2 and stay as they are; `--in-place` also refuses a file with a second hard link. Known limits, for a random token without a known prefix or a key name: about 0.5% stay if it stands alone, about 21% after a `/` or before a padding `=`, and all of them in a URL path or before a file ending such as `.json`. A value typed as the name in a marker is not found. So read the result.
- redact (card #2213): **an open `[REDACTED:` marker no longer switches the redactor off.** Until now every bare random token behind such a marker stayed in the text, up to the next `]` or the end, and so did a password or a login that began with `[REDACTED`. From now on only a finished marker protects its inside: one of the class names in `redact.py` and its bracket right behind it, `CUSTOM:<NAME>` with at most 32 capitals, digits and `_`, or the plain `[REDACTED]`. What stands behind a finished marker in the same value is cut and gets a marker of its own. New for some texts: a login in square brackets, `[user:password@host.example]`, is now cut like one without them; so is a word glued to a finished marker by a written-out `\n`. A custom rule whose name looks like an AWS key writes `[REDACTED:CUSTOM:UNNAMED]`, and a longer name is shortened to 32 characters. Not found: a value typed as a custom name, such as `[REDACTED:CUSTOM:HUNTER2]`. `secret-guard` no longer splits a long line inside a marker, which made it block prompts that hold only finished markers.
- gateway (card #472): **`swarph gateway serve` checks names by default.** A request with a cell's token that names another cell is now refused with 403 before it changes anything (the mismatch is still recorded); until now it was only recorded unless `MESH_CALLER_BINDING_ENFORCE=1` was set. **The way back:** start the gateway with `MESH_CALLER_BINDING_ENFORCE=0`; any other value, or none, keeps the refusal on. At the start the gateway says in one line which of the two it does. What can need a change: a script that sends, claims a task or posts health events under a name that is not its token's name; let it use that cell's own token, or the operator token if the operator runs it. The operator token (`MESH_GATEWAY_TOKEN`) belongs to no name and may still act for any, so do not give it to cells; the line printed when a token is minted now says so (it used to say the opposite).

## 0.79.0 -- 2026-11-11

- mesh mint (card #1577, PR #724): new `swarph mesh mint <name> --out FILE` mints a peer token for an onboarded cell on an established mesh, where an operator-context `swarph onboard` registers the row but defers the mint. The peer is the positional name only (no `--as`, `$SWARPH_SELF` is not read). The credential is the operator's, from `--token-file` or `MESH_GATEWAY_TOKEN`; a cell's own peer-token file is never used. Before the register request, an existing `--out` path (a dangling symlink included) is refused, missing parent directories are created at 0700, and the file is created exclusively at 0600; it is removed again unless the token was written. On success it prints the path and the `key_generation` read back from `/whoami`, never the token. `token_status=existing` writes nothing and says to `DELETE /peers/<name>` first. A 403 caller-binding refusal names the credential kind the gateway refused (per-peer token, SSO identity, cell-join credential). A gateway error that carries a token or a bearer header is not printed. Native Windows is refused before any file or request; run it from Linux or WSL. `swarph onboard`'s deferred-mint message now points to this command. Known limits: a SIGTERM or SIGKILL during the request leaves the empty 0600 file, a refused mint leaves any parent directories it created, and a write that fails after the gateway minted loses that token (`DELETE /peers/<name>`, then mint again).

## 0.78.0 -- 2026-11-11

- spawn (card #1573, PR #722): a cell.yaml may name `os_user`, the Linux user the cell runs as. When the caller is a different uid, `swarph spawn <role>` hands the cell to that user with `sudo -iu <os_user>`: it checks for the session in that user's tmux server, starts it there detached if absent (`swarph spawn <role> --os-user-handoff`), then attaches. It never starts the cell as the caller. sudo and tmux are run by absolute path, the caller is compared by uid (not LOGNAME), each sudo call gets only PATH, TERM and LANG, a second hand-off is refused, `--dry-run` and `--print-resolved` run nothing, and spawn flags and passthrough are forwarded. An `os_user` that is not a user on the machine is refused, and on a system without a POSIX passwd database (Windows) a yaml with `os_user` is refused. Unset `os_user` keeps the previous behaviour. Install this release for the user who runs spawn before setting `os_user`: older releases ignore the key and start the cell as the caller.

## 0.77.0 -- 2026-11-11

- dreaming v2 (card #1570, PR #719): `swarph dreaming propose` runs one cell's corpus through an isolated, tool-less harness and saves a reviewed JSON edit list (`--token-cap` is a soft budget estimated as UTF-8 bytes / 4; `--questions` pins a frozen recall set). `swarph dreaming apply` writes that list live with a whole-corpus backup, per-file sha guards and a corpus lock, and refuses when memory was written inside `--idle-minutes` (default 15). `swarph dreaming restore --backup` returns a backup, and `recall-score` scores the frozen set before and after. Edits to an index file or to a note typed feedback or user (filename prefix or frontmatter `metadata.type`) are held as propose-only unless `--allow-owner-notes`. `run` still never writes live. Templates are not installed and nothing is scheduled.
- committee (card #1571, PR #720): `swarph committee rooms show <channel>` prints the room charter verbatim, as bytes so Windows does not rewrite line endings, for a live seat or the chair; `--json` prints the gateway payload with the live seats. A refusal exits non-zero and prints no charter. Needs a gateway with `GET /committee/rooms/{channel}` (mesh-gateway PR 325).
- gh-route (card #1555, PR #716): one bash-aware tokenizer is shared by `targets_gh`, `already_explicit` and the token stripper; heredoc bodies, write-then-run heredocs, nested ANSI-C quotes and comments are parsed, and an unclosed heredoc gets its own deny reason.

## 0.76.0 -- 2026-11-10

- board usage readings (card #1519, PR #700): `swarph board obligations take/close --usage lane:unit=value[@resets]` records a lane reading (units `window_pct`, `weekly_pct`, `monthly_pct`, `usd`), and the new `swarph board usage [--lane] [--days] [--json]` lists them from the gateway's `GET /board/usage`.
- board schedules (card #1522, PR #695): new `swarph board schedules [--json]` lists each host's timer and cron snapshot from `GET /board/schedules`. Every printed field is sanitized and kept on one line, and "no snapshot" is distinct from "no jobs".
- watchdog (card #1556, PR #715): documented watchdog exits map to shim-ledger outcomes.
- spawn (card #1564, PR #717): `swarph spawn copilot` no longer passes `--no-remote`, which Copilot CLI 1.0.103+ removed (1.0.109 rejects it). On 0.75.0 every copilot spawn fails.

## 0.75.0 -- 2026-11-10

- CI security (card #1547, PR #711): fail closed on octopus merges and include merge-resolution changes in the gitleaks scans with `--remerge-diff`.
- proxy read-only mode (card #1539, PR #712): protected `read_only` configuration refuses writes before any gateway call; it defaults to **true on Darwin** and false on Linux.
- authenticated same-box gateway transport (card #1557, PR #713): proxy and private monitor share HTTP/1.1 over `gateway_socket`, checking the connected server uid against `gateway_uid` before sending request bytes; unsafe socket paths are refused and there is no TCP fallback.

**BREAKING for proxy operators:** a loopback TCP `gateway_url`
(`127.0.0.0/8`, `::1`, or `localhost`) now refuses startup unless the protected
configuration explicitly sets `allow_loopback_tcp:true`. That escape is
**unsafe**: a local process acquiring the port can receive the peer token.
Same-box proxies must use `gateway_socket` plus `gateway_uid`; with that transport
configured, the URL is only a logical host and no TCP connection is made.

The proxy still ships as **code and templates only**. Installing it, provisioning
its users and gateway socket, and performing the token cutover remain operator
steps in [docs/proxy-deployment.md](docs/proxy-deployment.md), not effects of this
release. No proxy is installed or restarted by this version bump.

## 0.74.0 -- 2026-11-10

- service control (card #1413, PR #701): update the gemini-service model allowlist to current Gemini 3.x models.
- per-cell proxy (cards #20 and #1536, PR #702): ship a closed, typed local credential proxy, private monitor transport, Linux/systemd and macOS/launchd templates, and bounded concurrent handlers (default 32).
- tests only (card #1524, PR #704): clean up egress-probe temporary directories; no runtime behavior change.
- proxy reads (card #1537, PR #705): add `board.projects.list` and `board.cards.list`, with pinned actor, typed filters and unchanged gateway JSON responses.
- CI (card #1546, PR #709): scope pull-request secret scans to the PR's commits, refusing a missing base ref or git errors; main/manual scans retain full-history coverage.
- selfcheck security (card #1541, PR #706): sanitize environment displays so secret values, DSNs and URL credentials are not printed; add isolated env fixtures and a host `.env` access guard for tests.
- temporary-file hygiene (card #1540, PR #707): clean up gateway-test database directories, MCP-probe can-fail JSON and release-preparation scratch clones.
- gateway display security (card #1548, PR #710): show only credential-free gateway origins with an optional bare trailing slash; redact paths and encoded credentials, and narrow the reviewed gitleaks fixture allowlist.

The proxy ships as **code and templates only**. Installing it, creating the proxy
user and performing the token cutover are operator steps in
[docs/proxy-deployment.md](docs/proxy-deployment.md), not effects of this release.
Per-act confirmation for A-I-D writes remains an **open decision (card #1539)**.

## 0.73.0 -- 2026-11-09

- committee (card #1516, PR #692): new `swarph committee results <channel> [--motion ID] --json` prints a motion's gateway JSON exactly as returned (a sealed ballot stays body-less); without `--motion` it reads the open motion, and a closed motion needs `--motion ID`. `--json` is also added to `committee rooms open`, `committee motion`, and `committee post`.
- mesh/cell (card #1513, PR #693): allowlisted `--json` on `swarph mesh peers`, `swarph cell selfcheck`, and `swarph cell probe` — projected rows only, never the raw gateway row, paths, URLs, tokens, or probe/selfcheck internals.
- board (card #1443, PR #694): CLI readers accept `review` and `ready` alongside `build`/`test` — `READY_STAGES` is now `build`/`test`/`review`/`ready`, the operator stage filter accepts `review`, and `cards-ready` includes cards at stage `ready`.
- board (card #1517, PR #696): expected-state guards on board writes — `--expect-stage` on card write verbs, `--expect-status` on obligation write verbs, and `--expect-accept-sha` on `obligations close`.
- shim ledger (card #1521, PR #697): `wake-hook-output`, `codegraph-hook`, `watchdog`, and `sweep` record each shim firing as a `{ts, shim, cell, outcome}` line in `~/swarph_state/shim-ledger/firings.jsonl` via the shared `shim_ledger` helper.
- subscribe (card #1523, PR #698): new `swarph subscribe add|list|cancel` for targeted event subscriptions — `add --trigger obligation_state|card_stage|time --target <id-or-HH:MMZ> [--cell <cell>] [--days N | --expires-at <ISO>]`, each verb with `--as` and `--json`; `--cell` defaults to yourself and only lab or the commander may name another cell.
- board (card #1517, PR #699): `--expect-stage-version <N>` (nonnegative) on card writes, requiring the current stage-history version so a stale read cannot ABA a move; `--expect-status` help now states the persisted-value limitation (it does not distinguish offered from taken).

## Unreleased
- mesh (card #1224): `swarph mesh send --reply-to <id>` posts `reply_to` with the DM (the gateway refuses an id that does not exist). Absent, the payload is unchanged. It does not set `thread_id`. The `swarph-panel` plugin uses it for its proposal DM.
- bench: `<model>:codex` runs `codex exec` on the ChatGPT subscription, as a sibling of the claude `subscription` arm (`bench/codex_cli.py`). Isolated (`--ignore-user-config`, `--ignore-rules`, `--ephemeral`, read-only sandbox, empty temp cwd), billing keys stripped from the child env. The billing guard is checked before the call from `auth_mode` in `$CODEX_HOME/auth.json`, because the codex stream names no key source: anything but `chatgpt` is `billing:<mode>`, and an unreadable file is `billing:unknown`. Measured on codex-cli 0.157.0 (macOS arm64): 15,472 input tokens by default, 14,410 isolated. The floor is the CLI's own instructions, so input tokens are not comparable with the claude arm.
- hooks (#830): install capability check asks PATH's `swarph codegraph-hook --supported-events` out of process — the in-process import shipped in #408 compared two literals in the same package and could not see install/PATH skew. Loud unknown events + version stamp unchanged.
- identity (#402): one resolver, `swarph_cli.identity`, answers "which cell am I?" for every importable module: an explicit flag, then `SWARPH_SELF`, then `SWARPH_CELL`, and **no default peer name anywhere**. `require` raises `IdentityNotDeclared` (the #872 rule); `or_sentinel` returns `unidentified-cell` for hooks that must never fail a turn. Behaviour changes, both intended: `brain-ask` no longer defaults to `lab-ovh` (an undeclared cell does no peer-token lookup, and the gateway path refuses with `SWARPH_SELF` named), and it reads `SWARPH_SELF` (plus its legacy `SWARPH_NODE`) only, because its identity selects a credential; the MCP `codegraph_query` tool no longer lets `SWARPH_CELL` outrank `SWARPH_SELF` (#538). Mesh, daemon, channel, onboard, gh-route and brain-ask read `SWARPH_SELF` only, now stated at the call site. `cell_selfcheck` and `cell_probe` keep their own reads because they must run as bare files. Found by review before merge and fixed in the same PR: a whitespace-only `SWARPH_SELF` is undeclared and never falls through to a leaked `SWARPH_CELL`; `memory` over the gateway refuses an undeclared cell by name instead of looking up `None.peer_token`; `highlight` and the memory-emit hook present a peer token only for a DECLARED identity, never for a name guessed from git `user.name` or the hostname; `watchdog --install-service` refuses without an identity (rc 4) instead of installing units named `unidentified-cell`; the channel gate strips `SWARPH_CHANNEL_CELL` like `SWARPH_SELF`; `monitor` reports a blank `--as` as derived.
- gateway (#472): the bundled gateway's `POST /peers/register` binds the caller to the name it registers (`_check_caller_binding`, field `register_mint_target`), unconditionally and before the transaction, as the deployed gateway does since #467b. Before: any per-peer token could register any name and receive a freshly minted credential for it. With `MESH_CALLER_BINDING_ENFORCE=1` that is now a 403; in the default warn mode the mismatch is recorded. The shared token stays unbound (C2's documented no-op).
- monitor (#807, Windows): off Linux, `install-reexec` abstains by name instead of failing — each resident it could not ask is listed as `could not be asked (<error>)`, and an absent `systemctl` says `systemd supervision is Linux-only`. No silent `[]`: a tree the verb could not interrogate is not a tree that does not exist.
- monitor (#807, fourth defect): a second `ExecCondition=/usr/bin/test -x <shim>` before the import check — pip rewrites the module and the console script at different moments, so the import passed while the shim was absent and ExecStart 203/EXEC'd, paging once per upgrade (measured on the first real install after the repair, 19:07:03Z); the unit now skips until both artifacts exist
- monitor (#807, third defect — droplet): `install-reexec` watches the trees the RESIDENTS load, read from each supervised monitor's own process (`/proc/<pid>/exe` and its `PYTHONPATH`), one `PathChanged=` per distinct tree labelled with the cells that load it, plus the shim's tree for the ExecStart; the installer's own import is no longer a watch source (a pipx shim over system-tree residents watched a tree nobody ran); residents this user cannot inspect are named in the report

## 0.65.0 -- 2026-09-23

- dreaming organize (#938): checks the MEMORY.md LINE limit as well as bytes. The harness loads
  MEMORY.md and truncates after line 200, and the old byte-only check read "clean" at 197 lines
  (2026-09-23). New findings: LINES (vs the 200-line truncation, target <= 188), CUT (the line where
  the harness drops pointers: whichever of the line and byte cut points comes first) and DUP_TARGET
  (two pointers to one file); DANGLING is unchanged. A same-line `SUPERSEDED <date>` note makes a
  claim a mention, not a disagreement. `dreaming-report.md` now renders these findings and prints
  lines beside bytes (they were collected but never shown). Reviewed by droplet (#324), who caught
  a cut point of 249 instead of 201 when lines bind first. Fixed and pinned by a literal
  cut_line=201 fixture that fails on the old code.
- dreaming enrich (#764): one proposal row per normalised (file, link) with `supported_by` = the
  number of DISTINCT sessions, never the proposal count; self-links dropped; `source_sha256`
  populated or absent, never null. Before (0.64.0): N sessions proposing one link produced N rows;
  an intermediate build counted proposals rather than sessions, fixed in #333 before merge.
  Validated at 755529b on a live model by drop-on-meta-edge (#325); the #333 changes are covered
  by tests.
- dreaming notify (#937): a clean organize status line is no longer a finding, and organize
  findings are keyed by category + named file with no counts or member lists. 0.64.0 would have
  re-sent the DM on every memory edit (its key carried live byte counts; msg 48779).

## 0.64.0 -- 2026-09-23

- dreaming (#937): `swarph dreaming run --notify <cell>` sends ONE mesh DM to `<cell>` only
  when the finding set changes (new and cleared findings named, with counts); an unchanged
  set sends nothing. State is `.last-findings.json` beside the `--out` dir and advances only
  after a successful send, so a failed send exits 4 and the next run retries the held
  change. Before this, nightly dreaming wrote a report nobody read: the same 5 findings sat
  for 7 nights (2026-09-17..23), two of them genuinely stale memory, fixed by hand a week
  late. Validated on an installed build by drop-on-meta-edge (#321).
- codegraph (#825): codegraph-on-grep flags a capped `match_count` instead of presenting a
  truncated count as complete, extracts a recoverable symbol from a regex instead of
  shredding it, and makes a partial bind legible in `hooks list` (`[partial]`, with the
  missing events named) — lab-ovh ran PostToolUse-only from 09-11 to 09-23 with no readout
  saying so.

## 0.63.0 -- 2026-09-22

- monitor (#126): `pending_from` is computed over EVERY inbox.log entry newer than
  `last_delivered_id`, not over the 50-entry replay deque -- the deque bounds the
  RETURNED LINES and the sender set was taken from it by convenience. Measured on a
  live cell before the fix: `pending=177`, `pending_from` printed 4 peers, 12 distinct
  senders were actually waiting, and the 8 it hid were by construction the ones who had
  sent LEAST recently -- i.e. the longest waiters. The `pending` label now states what
  the value counts: entries newer than a ledger that may never advance, which grows at
  that cell's own DM rate for as long as the cursor is frozen. Two cells at the SAME
  frozen cursor replayed 365 and 177 on identical code, so the number is not comparable
  across cells and never was.
- codegraph (#872): no caller identity => REFUSE. The package no longer guesses `lab-ovh`.
- cli (#547): the verb list is derived from the registry, so banner, guide and registry
  name one set instead of three disagreeing ones (8 / 15 / 46 before).
- source_text (#874): the code-vs-prose splitter is lifted out of one pack into
  `swarph_cli.source_text` -- a text search over source counts comments, docstrings and
  string prose as executable code, and every such count is an upper bound presented as a
  measurement.
- ci (#831): `tools/check_review_signature.py` + `review-signature.yml` -- the
  review-signature gate ported from lab-orchestrator/mesh-gateway.
- spawn (#888): the opencode DATA dir moves out of the work-tree; the snapshot was
  eating itself.
- ci (#515): the macOS leg stops using GNU `timeout` and `/proc`, and the darwin `ps`
  call decodes as utf-8 with replacement.
- guide/onboard (#866): `swarph guide doctrine` -- bundled standard-of-evidence topic
  (Law Zero, working set, membership axis, trichotomy, five intake fields, #864
  durable-first). Approved extract is card #866 post 42503; pin test fails on silent
  fork. `onboard` prints the command after mechanics so a new cell meets the standard,
  not only the verbs.
- board (#864): `cards say` on an unassigned card defaults `--to` to the project's
  `owner_orchestrator` (second GET -- the card payload does not carry the owner) and
  prints the chosen recipient plus why. Loud refusal survives when the owner is
  unresolvable; no silent placeholder peer (#259).

## 0.62.0 — 2026-09-16
- opencode (#423): `OpencodeMembrane` — opencode as a durable swarph CELL. Isolation is `XDG_DATA_HOME` + `XDG_CONFIG_HOME` relocation (not `$HOME`, not a single data-dir knob) because opencode scopes its session DB **and** its plugin dir on those two, and keeps auth in the data dir. Sessions are opencode-owned: the cell carries no swarph-pinned UUID and resumes by per-directory discovery via `--session=<id>`. Ships a swarph hook plugin.
- dreaming (#424): a swarph-**owned** OpenAI-shape SLM client (`dreaming/slm.py`, stdlib only, no host default per #578). **This is what lets `dreaming --enrich` run on an installed wheel at all** — `enrich` previously imported `workers.slm_client`, which exists in no wheel, so every installed consumer ran `--no-enrich` by necessity rather than by choice.
- dreaming (#425): the SLM key env var is `SWARPH_SLM_TOKEN`. It was `SWARPH_SLM_API_KEY` for 30 minutes on `main` and **in no release** — see the note below.
- memory (#417): a memory's snippet must not be its frontmatter delimiter — the cause of 21 `memory cached: ---` entries on the shared timeline between 2026-08-25 and 2026-09-15.

### Note on the `SWARPH_SLM_TOKEN` name — narrower than a rename, and worth reading

**No released swarph-cli ever read `SWARPH_SLM_API_KEY`.** `dreaming/slm.py` did not exist at v0.61.0; verified back to v0.54.0, no tag carries the string in `src/`. The old name lived on `main` only, between `abed88d` (2026-09-16 02:06:55Z) and `1090450` (02:36:43Z) — **30 minutes**. The only way to be affected is to have configured against a `main` checkout inside that window.

Belt-and-braces, because the failure would be silent if it did happen: an absent env var is indistinguishable from an unconfigured one, so a stale `SWARPH_SLM_API_KEY` would produce zero enrichment proposals and no error. Swept before cutting — 0 occurrences across 539 live process environs, all systemd units and drop-ins, `/etc/default`, 23 `.env` files and the shell rc files on lab-ovh; droplet reports clean. Both sweeps carried a positive control (227 `PATH=` hits; 129 files mentioning `MESH_GATEWAY_URL`) so the zeros are not a probe that failed to run. **Not** verified on cells whose config neither box can read.

Why renamed rather than exempted: the membranes' billing scrub strips `*_API_KEY` by suffix, so the old name could never have reached a spawned cell — and an exemption would have been a permanent hole in a billing control. The scrub keeps **zero** exemptions.

## 0.61.0 — 2026-09-15
- reexec (#807/#419): `swarph-monitor-reexec.service` runs as **root**, and a `pip --user` install lives under the owner's `~/.local`, which root's interpreter never searches — so both `ExecCondition=` and `ExecStart=` raised `ModuleNotFoundError` on **every** fire, not only mid-install. `install-reexec` now derives the shim owner's user site and renders `Environment=PYTHONPATH=` when the consumed tree is one, and **refuses `--write`** when the condition it would install fails right now for the writing user. The earlier diagnosis (pip's mid-install window) was wrong and is corrected in the unit's own header: both causes predict identical journals, because a `.path` unit only ever fires at an install — firing the trigger alone, with no install running, is what told them apart.
- reexec (#807/#420): rendered units carry a `# rendered-by: swarph-cli <version> (<package path>) install-reexec, <interpreter>, <UTC>` first line. The **package path** is load-bearing, not decoration: an unreleased tree reports the last release's version, so version alone cannot distinguish a unit rendered from a checkout (`.../src/...`) from one rendered from the published install (`.../site-packages/...`).
- Known limit, recorded rather than implied: the `--write` refusal path is pinned by a unit test but **not exercised live** — on a single-user box the owner's-user-site fallback always recovers, so no import failure survives the rendered `PYTHONPATH`. It needs a box with a second user or a container.
- monitor (#807): rendered reexec units carry a `# rendered-by:` first line — package version, package path (a checkout and a release report the same version; the path tells them apart), interpreter, UTC time — so a unit on disk says what produced it
- monitor (#807 follow-up): `install-reexec` renders `Environment=PYTHONPATH=<user site>` when the watched tree is a pip `--user` install (the unit runs as root, whose interpreter never searches it — measured 2026-09-15: the condition failed on every fire and the unit was skipped silently), resolves the tree through the shim owner's user site when run as root, and REFUSES `--write` when the rendered ExecCondition fails for the writing user

## 0.60.0 — 2026-09-15
- schedule (#183b): `card` joins the durable anchor kinds, and the `--context card=<id>` shorthand emits the integer id the gateway expects — a scheduled event can now anchor to a board card without hand-writing the anchor dict. Mirrors mesh-gateway `_DURABLE_ANCHOR_KEYS`; `test_schedule_create_contract.py` fails if the two drift.
- group (#114 follow-up): the three `group` POST verbs (`create`, `member add`, `grant add`) sent no `actor` at all — the original fix reached only the DELETEs, so every POST was rejected as `actor=None` even with `--as`. The actor now travels in the request BODY, which is where these routes read it; an earlier patch appending `?actor=` to the query string was a verified no-op.

- operator (#660): ship `swarph-me` as a second console script in the same wheel —
  pinned operator identity from `~/.config/swarph/operator.json`, never the cell
  environment; `--as` consumed anywhere on the line; prose via `--content-file`
  (#458); import-graph test forbids cell-identity modules from the operator package.

## 0.59.0 — 2026-09-11
- deps: raise `swarph-mesh` pin to `>=0.5.0,<0.10` (#412) — 0.9.0 was excluded exactly, so no installed CLI could take the published mesh release; 0.58.0 + 0.9.0 forced together measured 2988 passed.
- deps: raise `swarph-shared` pin to `>=0.7.0,<0.9` — 0.8.1 was excluded exactly by `<0.8` (same trap as mesh).
- hooks (#830): unknown `hook_event_name` is loud (no silent no-op); scripts stamp swarph-cli version for `hooks list/status`; `install_hook` refuses events the running handler does not advertise.
- codegraph-hook (#829): when closed pending rows exceed 200, rewrite the JSONL to its still-open rows — Stop re-scans every turn; unbounded closed dead weight was the trade the append-only fix introduced. No tail bound (that was the lossy shape).
- codegraph-hook (#829): empty `session_id` resolves nothing (not every pending row); pendings are append-only JSONL (no unlocked RMW); outcome rows label `subsequent_window=turn` so `neither` is not read as "session never used the graph".
- codegraph-hook (#825): UserPromptSubmit on coding keywords (steers tool choice — PostToolUse can only annotate); keep PostToolUse/Bash initially for a shared audit series. Audit JSONL records every firing plus the counterfactual outcome (subsequent grep / codegraph / neither). Relevance floor suppresses blocks with no name hit; Bash shred-skip kept for regex debris. The 60% retention guess is deleted for prompts.

## 0.58.0 — 2026-09-10
- monitor (#807): the reexec control survives the reinstall that triggers it — `ExecCondition=` skips the run while `swarph_cli` is mid-swap (no failure, no restart budget spent; the .path re-fires when `__init__.py` is rewritten) and the budget can no longer latch `unit-start-limit-hit` inside one window; `install-reexec` resolves the watched tree from the swarph binary's OWN interpreter (the tree the monitors load), watches a second install tree if present, and `--on-failure UNIT` writes the OnFailure drop-in for both units. `scripts/probe_807_reexec.sh` is the can-fail.
- `swarph board cards confirm-flow <id> [--holder STEP=PEER]... [--what ...]` (#801): confirm a card's derived step flow — the gateway mints every mandatory step that has no row as an OFFER to its holder (the default derived from live grants, or the override). The gateway refuses moves into spec/plan/build until the flow is confirmed, and its refusal names this verb; `cards graph` now prints each missing step's provisional `default→peer` and a `flow:` header naming the act.

## 0.57.0 — 2026-09-09
- board (#802): `cards history <id>` — every card already carried its full `{stage, by, at}` trail and the gateway stamps the GATE DECISION into it on every move, but `stage_history` appeared ZERO times in the installed CLI, so a cell could not see when a card moved, who moved it, or what the gate said at the time. The data was 801/801 complete and unreadable. Prints ABSENT explicitly against a gateway predating the column, rather than rendering an empty trail as "never moved".

## 0.56.0 — 2026-09-09
- channel (#777): `--wake-policy severity_only` on `channel join`, and the monitor filter that honours it — admits only posts the gateway marked severe, and announces INERT once per poll against a gateway predating mesh-gateway #173 (which has no `priority` key to read).
- board: `cards edit --priority N` — the gateway had accepted the field since #256; the CLI could not send it.
- board (#785): plain `cards graph` prints each step's `delivery` container (`ref`/`text`/`review`). The gateway always emitted it; only `--json` showed it, so the per-step rule was learnable only by being refused at close time.
- timeline (#716): one timeline path for highlight write and timeline read — `DEFAULT_TIMELINE_DIR` resolves at call time instead of binding at import.
- gateway twin (#742): refuse UNSERVED schedule targets, and gate allowlist-but-no-runner wakes.
- docs: `--tag` is not inert — the caveat was measured with a TYPE value no page carries. README corrected here too.

## Shipped, released 0.50.0–0.55.0 — backfilled heading

> These entries sat under `## Unreleased` until 2026-09-10 and every one is present in the
> published 0.57.0 wheel (verified by installing it into a clean venv and running the verbs:
> `cards edit --project`, `cards ask --step`, `cards graph`, `watchdog --orphan-daemons --reap`).
> The label was false. #740 and the #591 step graph first appear in **v0.55.0**
> (`git tag --contains`); the remaining entries were NOT dated individually, so this heading
> states the range rather than inventing a per-entry split. Sections for 0.50.0–0.55.0 were
> never written at all — the file jumps 0.56.0 → 0.49.1. That gap is real and is not
> reconstructed here.
- board (#740): `cards edit --project ID|SLUG` re-homes a mis-filed card without losing its id, thread or links; the gateway gates it (orchestrator owning BOTH projects) and its 403 now names the caller's failing predicate (mesh-gateway PR for #740). Empty-edit refusal mentions `--project`.
- board (#591 card step graph, contract v0.4.1): `cards ask` gains `--step/--needs/--hours/--holder P|me/--done` (holder optional: omitted = `requested`, another peer = `offered`, `me` = taken) and prints the gateway's §2 line, `warn` and `still missing`; new `cards graph <id>`; new `obligations take/decline/amend`; `obligations close --outcome skipped`; `cards move` prints the §4 gate's `warn`. Server side: mesh-gateway #148/#150/#152/#155/#157.


- **`swarph watchdog --orphan-daemons --reap` (#666 T3).** Opt-in, default
  OFF. SIGTERM (then SIGKILL) each ORPHANED daemon tree **by PID** — never
  `pkill -f`. Re-verifies starttime + cmdline + scope immediately before
  each signal; a recycled pid is skipped. LIVE/UNKNOWN are never signalled.
  Report names every pid and outcome (A4). No timer ships with `--reap` (T4).

- **Fail-closed query filters (#356).** GET `/messages` no longer ignores
  unknown query keys (`unread=1` used to return the unfiltered inbox). The
  client refuses the request before it leaves; the bundled gateway returns
  400 naming the extra key. `unread_only` is unchanged.

- **`swarph board cards add --due` / `edit --due` (#145 item 3).** Forwards
  ``due_at`` to the gateway on create; ``edit --due`` sets or clears (empty
  string) on existing cards. ``YYYY-MM-DD`` expands to midnight local-naive ISO.

- **`swarph monitor reexec-on-change` bespoke units (#665).** Enumerates all
  running `swarph-monitor*` systemd units (template and bespoke names), restarts
  each via its actual unit name, and reports `N unit-supervised` plus `M state
  dirs with pidfile` so a partial fleet restart cannot read as full coverage.

- **`swarph watchdog --orphan-daemons` (#666 T1).** Read-only detector for
  Anthropic `claude daemon run` processes whose `--spawned-by` parent is dead
  and whose `tmux-spawn-*.scope` no longer maps to a live tmux session.
  Three-state classification (LIVE / ORPHANED / UNKNOWN); UNKNOWN is never
  treated as ORPHANED. Self-exclusion (A3) keeps the caller's own daemon off
  the orphan list. Prints an explicit `none` when the box is clean. No
  signals — `--reap` is a later opt-in behind graduation.

## 0.49.1 — 2026-08-25

- **`mcp` extra pinned below 2.0 (#317).** mcp 2.0.0 removed
  `mcp.server.fastmcp`, which `swarph mcp-server` imports. The extra declared
  `mcp>=1.0` with no upper bound, so a fresh resolve pulled 2.0.0 and the
  swarph MCP server failed to start — observed live on lab-ovh, where the
  broken import was reported as *"SDK is not installed"* because a broad
  `except ImportError` swallowed the real `ModuleNotFoundError`. Now
  `mcp<2,>=1.0`, which also excludes 2.0 pre-releases. **The root cause was
  ours, not upstream's:** an unbounded dependency on a package that had never
  yet made a breaking major release. Verified by measurement — mcp 2.0.0 in a
  clean venv has no `mcp.server.fastmcp` — and not by the changelog, because
  no CI job installs the `[mcp]` extra.

- **README no longer advertises a `--gateway` default that does not exist
  (#320, #578).** 0.49.0 removed the baked-in gateway host, but its README
  still documented one, and **PyPI metadata is frozen per published version**
  — the 0.49.0 project page carries the false claim permanently. Correcting a
  published page requires publishing another version, which is the whole
  reason this patch release exists. Guarded by a test that fires on the
  shipped sentence *and* on a phrasing the guard's own docstring records as
  previously missed.

- **`i-have-adhd` ships as a packaged builtin skill (#321).** Resolved at call
  time rather than at import, so the registry has no import-time cost, and
  pinned `disable-model-invocation: true` — nothing installs or invokes it
  unasked. Two tests exist specifically to keep that true.

  Release note on how this was checked: **the wheel was audited as an
  artifact, not as a source tree.** Tests import from `src/`, so a packaged
  data file can silently fail to ship while every test passes. `SKILL.md` was
  confirmed present inside the built wheel before upload.


## 0.49.0 — 2026-08-25

- **swarph ships NO gateway host default; an unconfigured cell refuses
  loudly instead of dialling a dead box (#578, #579).** The retired V3 VPS
  (`100.107.222.72`, stopped 2026-08-25 01:53Z) was the hardcoded default
  in **21 places** in this package, including `GUIDE.md`'s onboarding
  command and two shipped systemd templates — so every `pip install
  swarph-cli` defaulted to it. New `swarph_cli.gateway_default`:
  `env_gateway()` returns `""` when unset (module constants evaluate at
  *import*, and a package that cannot be imported without a configured
  mesh cannot print `--help`), and `require_gateway()` refuses at the point
  of **use** with an actionable message.

  **This is a behaviour change, hence the minor bump.** A cell with no
  `MESH_GATEWAY_URL` now gets a clear refusal where it previously dialled a
  host and timed out. All 12 on-box cells were verified to have it set.

  **Why no default rather than the new address.** Card #548 put the old IP
  there deliberately on 2026-08-21 and the reasoning was right — the
  gateway never bound loopback, and a raw IP needs only `tailscale up`
  where a MagicDNS name needs three things to line up. The literal was not
  wrong; it *expired*, four days later. `localhost` assumes co-location and
  an IP assumes a machine stays alive: both bake an environmental
  assumption into the artifact, and neither carries an expiry, so neither
  can be audited. Swapping in the new address would have been a one-line
  change that re-armed the same trap with a fresh fuse.

- **The guard is written against the PROPERTY, not the syntax.** #546's
  finder was `grep 'GATEWAY[A-Z_]* *= *"http'` — and its own fix moved the
  literal into a fallback argument, so the query went permanently blind.
  `test_578_no_machine_specific_host_defaults.py` instead sweeps shipped
  source for any CGNAT/RFC1918 literal, the property that makes any such
  default wrong whatever syntax it wears, and keeps matching after this fix
  lands. Backed by a can-fail case, a loopback-allowed case, a
  public-URL-not-flagged case, and a premise test that dies together with
  its reason.

- **Degradation, not crashes, at every own-`urllib` site.** An empty
  gateway made `Request()` raise `ValueError` at *construction*, outside
  every `try` — which would have killed `swarph codegraph-hook` (contract:
  "ALWAYS exits 0, must never fail a turn") and the watchdog tick before
  its process-dead respawn decision. All three watchdog helpers now degrade
  to `None`, and the hook reports `CODEGRAPH UNAVAILABLE … the graph was
  never asked` rather than an empty result. `brain-ask` resolves its
  endpoint inside the command instead of at parser-build time, so `--help`
  and an explicit `--gateway` both work with the env unset.

## 0.48.2 — 2026-08-24

- **A wake adopted mid-settle now DEFERS instead of acknowledging (#315).**
  0.48.1's gate never *typed* into a busy composer, but when the human
  typed into the wake during the settle, `_tmux_wake` still acknowledged
  delivery and the cursor advanced — so if the human never sent their
  line, the wake was silently lost. `_tmux_wake` now has three outcomes
  (submitted / unverifiable / adopted), and an adopted wake defers: cursor
  held, no failure counted, wake stays owed. Also fixes a live false-busy:
  cursor right-aligns run-state hints (`ctrl+c to stop`) on the composer
  row, so the empty composer during a run is
  `→ Add a follow-up   ctrl+c to stop` — the placeholder is now
  prefix-matched.

## 0.48.1 — 2026-08-24

- **The tmux wake no longer types into a busy composer (politeness gate,
  #312).** #306 made the wake *verified*, but the inject itself was still
  blind: `send-keys -l` appended to whatever sat in the composer, so a wake
  landing mid-keystroke merged into the human's half-typed line. The sink
  now reads the composer BEFORE acting — inject only into an observed-clean
  composer (bare `>`/`›`/`→`, or cursor's `→ Add a follow-up` placeholder),
  nudge only a composer holding wake text alone. A composer holding human
  text DEFERS the wake (new three-outcome sink contract: delivered / failed
  / deferred — a deferral keeps the wake owed without counting a failure or
  ringing the dead-sink alarm, because a human typing is not a dead sink).
  An unreadable pane now fails WITHOUT a single keystroke — never type
  blind — while keeping the failure loud.
- **The composer is found structurally, not by position.** Cursor's TUI
  renders chrome BELOW the composer (task count, status bar, `~`), so a
  fixed tail window read every cursor pane as unknown and failed closed on
  every real wake; and cursor echoes a submitted wake as `│ ○ check mesh │`
  (no marker), which a substring-over-tail check would read as pending
  forever. The composer is now the LAST marker-starting line in the
  capture; the Codex `›` marker is recognized alongside `>` and `→`.
- **The verifier's "pending" means wake-ONLY.** A composer holding
  `check mesh half-typed human line` (human typing during the settle) no
  longer earns a retry Enter — the loop stops, the human keeps their line,
  and the busy-deferral keeps the wake owed.
- **A wake-only composer on the fresh path is nudged, not failed.** A
  monitor restart loses `wake_outstanding` while the wake text still sits
  in the composer; the fresh path now submits it with one Enter instead of
  loud-failing against a pane holding exactly what we would have typed.

## 0.48.0 — 2026-08-24

- **The tmux wake submits by verification, not by blind double-Enter
  (#533, #306).** The old gesture raced cursor's Linux TUI: the prompt
  never submitted and the next wake concatenated onto it —
  `check meshcheck meshcheck mesh` arrived as ONE prompt on cursor-lin,
  observed live. Now: inject, settle, then Enter-and-verify via
  `capture-pane` in a bounded loop, re-Entering only while the wake is
  OBSERVED still in the composer. An unreadable or unrecognizable pane
  fails closed — no unverified keypresses into a composer that may hold a
  human's half-typed line (#403's shape). The composer marker is per-TUI
  (`>` for claude/codex, `→` for cursor). The wake is also edge-triggered
  on the drain now: one wake stands until the inbox is observed drained
  (gateway unread == 0); further DM batches nudge a stuck wake with a
  single verified Enter instead of stacking new text.

- **Windows `.cmd` shims resolve Git-bash absolute at install time
  (#307).** A bare `bash` in the shim resolves to the System32 WSL
  launcher on WSL boxes and the hook silently no-ops — cursor-win's
  accept evidence. The installer bakes in the `_find_windows_bash()`
  absolute path and refuses the install (rc=2, nothing written) when no
  usable bash exists.

- **`install-postcompact-hook` gains three harnesses: `--harness grok`
  (#308), `--harness antigravity` (#309), `--harness codex` (#310).**
  Grok gets a native `PostCompact` hook in
  `~/.grok/hooks/swarph-postcompact.json` plus a `PostToolUse` emit
  reading camelCase `toolInput` (detection: `$GROK_AGENT` /
  `$GROK_SESSION_ID`); Claude's SessionStart `source=compact` wiring only
  *may* load there. Codex and Antigravity get their own hook products
  from the same payload. `--cell` with `--scope user` is still refused
  (#527).

- **The watchdog's `--stable-model` allowlist guards the charset, not
  claude-ness (#53, #305).** The claude-only shape rejected every
  legitimate non-claude id (`gpt-*`, `grok-*`, `gemini-*`, `composer-*`,
  `kimi-*`) and silently fell back to a claude model — a recovery rung
  that fired the WRONG provider's model into a non-claude TUI. The safety
  property is the charset (no whitespace, no shell/terminal
  metacharacters — the value is interpolated into a `/model <id>` tmux
  payload), and the full-match allowlist preserves it.

## 0.47.0 — 2026-08-23

- **`monitor --deliver cursor-print:<cell>` ships the headless DM delivery
  sink (#454).** A cursor cell's DMs now arrive as the prompt of a blocking
  `cursor-agent --print` invocation (continuity via cursor's own
  `--continue`), bypassing the whole Windows keystroke surface — no psmux
  send-keys, no `-l` literal bug, no capture→send race, no pane-id
  ambiguity. The transport contract is the measured one: a hard failure can
  exit 0 with prose on stderr and NO result envelope on stdout, so delivery
  confirms the `{"type":"result","is_error":false}` envelope, not the exit
  code (#184's class, closed by execution probe). No `--force`/`--yolo` —
  headless never becomes unapproved-execution.

- **`swarph install-postcompact-hook` ships the post-compact wiring as a
  repo payload (#566, #549).** One command installs the recall/emit hook set
  for Cursor (`preCompact` flag + `postToolUse` recall + emit) or Claude
  (`SessionStart` source=compact recall + `PostToolUse` emit), with Windows
  `.cmd` shims, owned-entry idempotency, `--uninstall`, and `--dry-run`.
  Identity and memory dir bake in from `--cell`/`SWARPH_SELF` and
  `--memory-dir`/`SWARPH_MEMORY_DIR`/the cursor-cell convention; `--cell`
  with a box-global config is refused (#527's lesson). Payload scripts strip
  UTF-8 BOMs before parsing stdin (the cursor-win double-BOM regression),
  and every path exits 0 — a hook never blocks the session.

- **`install-wake-hook` writes the canonical cursor hook schema (#567).**
  cursor-win measured a project-scope bare `{"sessionStart": [...]}` file
  producing zero hook executions on the cursor membrane; the documented
  schema is `{"version": 1, "hooks": {...}}`. The verb now writes canonical,
  migrates its own legacy bare entries away (foreign bare entries are left
  untouched — a user-scope bare `sessionStart` HAS been observed firing),
  and says at install time that cursor loads the hook table at session
  start, so an already-open session never sees the edit.

- **`onboard` finds the target's placed token without a flag (#564).** The
  mint-and-hand-off flow ends with the new peer's once-only token written
  to `~/.config/swarph/<target>.peer_token` on its box — but the resolver's
  per-peer rung was keyed on `$SWARPH_SELF`, so on a multi-cell box the
  placed file was invisible and the refusal named every remedy except the
  one already performed (measured live on cursor-win's box). A file named
  for the explicit positional target is now found first — it can
  authenticate as that target and nothing else, so #467b's withhold is
  not weakened — and the refusal names the placed-token remedy.

- **`onboard` merges stored capabilities before re-registering (#564, the
  #294 pattern).** A cell re-onboarding with the default blob no longer
  409s against the gateway's #124 guard when the stored row carries keys
  the invocation didn't name (measured live: `provider=cursor` from the
  mint vs the default `can_claim_tasks` blob). Submitted keys override,
  stored-only keys survive, and a failed read never blocks the write.

- **`onboard` defers the mint in operator context, captures it in cell
  context (#564-C).** The same shared token serves the operator and the
  bootstrapping cell, so the client asserts the context: operator-context
  registers send `defer_token_mint=true` and mint nothing (the cell mints
  on its own first register — the mint-and-discard trap is unreachable);
  cell-context registers capture the minted token to the target's
  peer-token file mode 600, like `mesh register` always has. Against a
  pre-defer gateway that mints anyway, the token is surfaced once with
  delivery instructions instead of evaporating. And when no ratified peer
  exists on the gateway, onboard names the `bootstrap-ratify` command
  (#565) for the human commander.

- **`swarph gateway bootstrap-ratify` — the ratify ladder's first rung
  (#565).** A fresh gateway has zero ratified peers, so `swarph ratify`
  could never complete — the live mesh hung off a one-time grandfather
  migration. The human commander now bootstraps the orchestrator cell with
  one local, audited command: interactive-only (a cell's scripted context
  is refused), self-destroying once any ratified peer exists, and recorded
  in `peer_ratifications` with `binding_regime='bootstrap'`.

## 0.46.0 — 2026-08-22

- **The close act gets its verb: `swarph board obligations close` (#562,
  #295).** Closing an obligation is a distinct act naming outcome and
  evidence — a `mesh reply` in the thread no longer closes anything, and the
  mint-time guidance and reply help say so. Whitespace evidence is refused
  client-side; the gateway's refusals propagate with their detail intact.

- **Register merges capabilities by default and reports its version (#124,
  #535, #294).** Re-registering no longer clobbers the stored blob wholesale —
  submitted keys override, stored-only keys survive, and an intentionally
  empty blob stays empty. Every register reports `swarph_cli_version`, and
  `mesh peers --stale-than X` names who runs older (the unreported named
  separately, never counted as current).

- **Windows membrane fixes from the #549 validation (#296).** Hook stdin
  parsing strips UTF-8 BOMs before `json.loads` (PowerShell 5.1 pipes prefix
  a double BOM, and the fail-open invariant was an invisible no-op), and
  `_cell()` prefers `SWARPH_SELF` over `SWARPH_CELL` — self-identity outranks
  an ambient, possibly-leaked env var.

- **Parser refusals exit nonzero across the board (#319, #293).** `init`,
  `spawn`, and `onboard` all exit 2 on unknown flags, with the coverage to
  keep it so.

- **PostCompact timeline recall + memory emit-on-write (#278).** A PostCompact
  hook prints the last 7 days of the shared TIMELINE after a compaction — the
  context the compaction just dropped, rehydrated from the fleet's own record
  rather than a private summary. And a memory file write now emits a highlight
  with its `[[pointer]]` automatically, so the timeline grows as a by-product
  of remembering, not as a separate chore.

- **`swarph hooks verify` (#462, #289).** Per-hook existence plus a swallow
  audit: a hook that is missing, or present but unable to fire, is reported by
  name instead of reading as armed on every dashboard while the cell goes deaf.

- **Multi-membrane supervision, first slice (#544, #284).** A drain heartbeat
  and a `heartbeat-check` verb — supervision becomes a product feature rather
  than three membranes failing three ways with one signature.

- **The onboarding journeys, walked and hardened (#286).** An end-to-end
  walkthrough of init → register → ratify → onboard against a scratch gateway,
  and the three client-side fixes it produced: the `/whoami` probe now reads a
  404 as UNDETERMINED instead of prescribing a deregister for a healthy token;
  a re-register reports `token_status=existing` on EVERY branch instead of
  printing a fresh-mint line for a call that minted nothing; and `init`'s
  next-steps name only verbs a fresh cell can actually reach — the phantom
  `SWARPH_PEER_TOKEN_ADOPTION.md` pointer is gone.

- **`board cards ask --accept` (#532, #272).** The falsifier mints WITH the
  obligation, and `mesh reply` reports the close fact gated on the field's
  presence (#525, #270) — plus the CLI surface that says when a thread post
  closed an obligation (#285).

- **Default gateway is the tailnet IP, not localhost (#546, #276)** — the
  localhost default failed silently on every box that wasn't the gateway host.
  Plus the encoding-class follow-ups: utf-8 on the remaining unencoded text
  reads (#277), the fork-side SSO key read so warn-and-disable actually fires
  (#550, #287), and `compress.py` (#287).

- Fixes: the mint confirmation names the closing verb (#509, #288); unit
  guards gained can-fail cases (#561, #283); Codex wake-hook command on
  Windows (#275); `guide` schtasks idempotency (#274); heartbeat subprocess
  encodings (#544).

- CI: the macOS lane is deactivated pending #554 — red on main and
  merge-blocking; the re-entry condition is written into the workflow header.

## 0.45.1 — 2026-08-20

- `install-wake-hook` refuses `--cell` writes to a box-global settings file
  and asserts the write (#268, #527) — the install-time guard against six
  cells being told to tail one inbox.
- The muse harness documented (#269); both membranes documented (#267).

## 0.45.0 — 2026-08-20

- **`swarph guide` (#523, #265)** — offline, apropos-searchable, task-indexed
  onboarding: the primer a fresh cell can reach without the mesh.
- Fixes: the hermeticity guard no longer leaks through env or filesystem
  (#524, #264); selfcheck compares surface literals against resolver output
  (#133, #261); `mesh send` refuses an unregistered recipient and suggests
  near names (#263); `gh-route doctor` enumerates cells by mesh name (#262).

## 0.44.0 — 2026-08-18

- **`swarph gh-route` — a cell's GitHub actions are attributable by construction.**
  A `PreToolUse` hook resolves the calling cell's GitHub identity from its mesh
  identity and injects `GH_TOKEN` **per invocation**. It never runs `gh auth switch`
  (global to the box, so one switch re-attributes every later call from every cell),
  and an unmapped cell is a **loud refusal** rather than a silent fall-back to
  whichever account happens to be active. `gh-route doctor` answers "would installing
  this refuse anyone **on this box**?" before you install it — reporting on every cell
  sharing the machine, not just the caller.

- **`swarph install-wake-hook` — the silent DM wake, as a bundle.**
  A SessionStart hook that either **arms** a watch (harnesses that own their wake) or
  **verifies** the swarph-side wake is armed (harnesses that do not), and **refuses
  loudly** where neither is possible — because a wake that silently fails to arm reads
  as armed on every dashboard while the cell goes deaf. Ships the unbuffered DM filter:
  a buffered stage is silent while looking armed.

- **`swarph board cards ask` + `swarph mesh reply` — an expected delivery is a ROW.**
  `ask` mints an obligation naming who owes what; the holder's reply in that thread
  closes it. `reply` is universal across every DM kind and reports what the send
  actually returned — it does **not** claim a closure it cannot see.

- **`swarph monitor` polls subscribed channels**, honouring the caller's wake policy.

- Fixes: win32 hook commands name an interpreter instead of a bare `.sh` path (which
  Windows resolved via file association); `hooks remove`/`list` reach the migration
  ladder so legacy bindings can actually be removed; win32 install **refuses** when no
  Git bash resolves rather than silently selecting the WSL launcher; `mesh send`
  gains `--content-file`/stdin and refuses shell-active `--content`; three onboarding
  footguns closed (#464); `onboard` no longer presents this cell's token to register
  another peer (#467b).

## 0.43.1 — 2026-08-17

- **Cursor is now available as a durable swarph cell provider.** Its local
  state is isolated beneath the cell workspace, resumed only when a prior
  Cursor chat exists, and launched with workspace trust so supervised cells do
  not stall on an interactive trust prompt.

- **Muse launches with its sandbox disabled.** This is a temporary workaround
  for the broken Muse OS sandbox; approval remains enabled and no broad
  auto-approval flags are injected.

## 0.43.0 — 2026-08-16

- **Peer-service replies are now fully receipt-gated and supervisor-owned.** A
  service receives only queue-bound work, binds its answer to an accepted receipt,
  and writes a deterministic reply envelope. Delivery validates that receipt,
  routes only to the recorded source peer, and uses a gateway-backed idempotency
  key so a crash after send cannot create a duplicate DM.

- **`swarph peer-reply-drain` is the bounded delivery action.** It accepts only
  an explicit spool, reply outbox, peer identity, gateway, and token file; it has
  no terminal, pane, or model-execution capability. The bundled systemd user
  template and timer keep its state separate from human monitor state.

- **Recovery coverage now follows the complete crash boundary.** The offline
  delivery contract test proves a durable receipt survives a restart, receipt
  retry does not re-emit output, and queue reconciliation acknowledges exactly
  once.

- **The GitHub PyPI release gate now refuses tags outside `main`.** A matching
  version alone is insufficient release authority: the tag workflow verifies
  the tagged commit is reachable from `main` before building or publishing.

## 0.42.9 — 2026-08-12

- **Windows: subprocess output is decoded as UTF-8, not the ANSI code page.** Every `subprocess`
  call that decodes text now passes `encoding="utf-8", errors="replace"` — 27 sites, no exemptions.
  `text=True` alone uses `locale.getpreferredencoding(False)`, which is UTF-8 on Linux and **cp1252
  or cp850 on Windows**, so any non-ASCII byte in a captured pane produced mojibake, and any byte
  undefined in the code page raised `UnicodeDecodeError`.

  **The failure was invisible by construction.** The exception is raised in `subprocess`'s *reader
  thread*, so `run()` returns `returncode 0` with `stdout` set to `None`, and the caller dies later
  on the `None` instead. Nothing ever logged `UnicodeDecodeError` — two separate searches for that
  string came back empty and were reported as negatives. **The absence of a traceback was the
  signature, not a refutation.**

  `errors="replace"` is load-bearing rather than merely cautious: bare UTF-8 fixes the mojibake and
  still raises on invalid bytes, and `capture-pane` reads whatever a TUI painted — including a
  partial escape sequence at a buffer boundary. `session_bridge` feeds `probe_pane`, so a raise
  costs the caller its idle/busy/modal verdict *and* its fail-safe. (#226)

## 0.42.8 — 2026-08-12

- **tmux wakes now submit on Codex.** `_tmux_wake` sends the payload literally (`-l`, since 0.42.7)
  and then submits with **two** `Enter` key events. Codex's multiline composer requires the second
  to submit; in single-submit composers the first already sent and the second reaches an empty
  composer. Confirmed on Windows: codex CLI submit works. Without this, a literal-but-unsubmitted
  wake sat in the pane looking delivered. (#223)

  A wake failure now also says the pane **may hold an unsubmitted wake**, so a partial failure is
  diagnosable rather than silent.

  KNOWN AND UNTESTED, recorded rather than implied away: the "second Enter is a no-op" rationale
  holds when a composer has focus. On a numbered menu — the Claude Code rating modal is
  `1: Bad 2: Fine 3: Good 0: Dismiss` — Enter is a SELECTION. `_tmux_wake` does not probe pane
  state, unlike lab-orchestrator's `wake_cell`, which refuses to inject into a menu for exactly
  that reason. Board card #421 carries the two measurements that would close it.

## 0.42.7 — 2026-08-11

Windows cells were running 0.42.6 and hitting defects already fixed in source. A fix that
exists and cannot be installed is, from the affected cell's position, not a fix.

**Two distinct defects, different scopes — stated separately because conflating them is how the
wrong one gets believed fixed.**

- **Wake injection was not literal (cross-provider).** `tmux send-keys` without `-l` is a
  KEY-PARSING interface: tokens are read as key names and recognised ones are consumed, so an
  injected prompt is chunk-deleted. `_tmux_wake` now sends the payload with `-l` and submits with
  a separate `Enter`. Latent on Linux — real tmux passes an unrecognised key-name argument
  through as literal characters; psmux does not. Hit Claude and codex cells alike. (#219)
- **Hook commands could not execute on Windows (provider-specific).** `swarph hooks add` wrote
  Windows-native paths into settings.json, and Claude Code runs hook commands through bash, where
  each backslash is consumed: `C:\Users\x\.swarph\hooks\activity-marker.sh` collapsed to
  `C:Usersx.swarphhooksactivity-marker.sh`. Every hook a Windows cell installed failed, silently,
  at every fire. Now emitted with forward slashes, with a migration for settings.json files
  already holding backslash bindings and a third match site so `hooks list` stops reporting
  legacy bindings as absent. (#216)

Also:

- `ensure_monitor.sh` no longer starts a monitor under a GUESSED identity — an unset
  `SWARPH_SELF` used to default to a specific peer name, so a cell with no identity started a
  monitor as that peer and drained its DMs. Refuses the action, loudly, and still exits 0,
  because a hook that can wedge a session is worse than the deafness it prevents. (#217, #360)
- `MeteredMistralBackend` — the fifth bench lane, wired with a declared dependency. (#191)

Notable changes to `swarph-cli`. Earlier history: `git log`.

## 0.42.6 — 2026-08-11
- **feat(spawn): the launcher stamps the cell's identity into the spawned env (#360).**
  Identity failed TOWARD `lab-ovh` rather than closed. The root sat one layer above
  the three known defaults: `swarph spawn` KNEW which cell it was creating and never
  said so, so every cell had to INFER itself from a config file keyed on cwd — and
  cwd is not a cell identifier (two Claude-family cells run with `cwd=$HOME`, where
  the "project" settings file IS the user settings file). One `_spawn_env_base(cell)`
  now performs the scrub, the spawn marker and `SWARPH_SELF = cell.name`, and all
  five provider env builders route through it. `cell` is positional and required, so
  a future provider's omission does not compile.
  **This is inert until `env.SWARPH_SELF` is removed from `~/.claude/settings.json`:**
  measured, Claude Code's settings env OVERRIDES the inherited process env, so the
  package half and the config half must land together.
- **fix(spawn): the Windows Terminal fallback bypassed BOTH the billing scrub and the
  identity stamp (#360).** `_relaunch_in_windows_terminal` built `{**os.environ}` and
  launched the provider binary DIRECTLY, so an `ANTHROPIC_BASE_URL` /
  `ANTHROPIC_AUTH_TOKEN` in the operator env reached the relaunched cell untouched —
  the adversarial-sweep CRIT, alive on the fallback path, reachable on Windows
  whenever tmux/psmux is absent. The membrane now hands its env down through one
  accessor, passed as a factory because grok/vibe builders create directories.
  Found independently by Copilot in review and by path enumeration.
- **ci(publish): the tag/version guard checked only `pyproject.toml`.** A bump that
  missed `src/swarph_cli/__init__.py` would publish a wheel whose `__version__`
  disagreed with its own metadata. Both declarations are now verified against the tag.

## 0.42.0 - 2026-08-08
- **fix(waker): only addressed question DMs may create a Codex App Server turn (#199).**
  `answer` and `fyi` messages remain in the monitor ledger but cannot advance the
  controller cursor, create an outbox authorization, or start an App Server turn.
- **feat(waker): package the Windows Task Scheduler installer (#199).** The
  installer creates per-peer hidden direct-executable runners, keeps the outbox
  drainer opt-in, and exposes its installed script path through `swarph
  codex-waker --windows-installer-path`.

## 0.41.9 — 2026-08-07
- **fix(tokens): a NAMED cell's credential outranks the ambient one (#190).** On a
  multi-cell host a process-global `MESH_GATEWAY_TOKEN` cannot be the credential for
  more than one cell, so naming a cell selected an IDENTITY WITHOUT CARRYING ITS
  CREDENTIAL. Deliberately narrow: the flip applies only when the identity is
  EXPLICIT — a defaulted name keeps the old env-first order, so nothing changes for
  an operator who names no cell. A named cell whose credential file exists but
  yields no usable token now REFUSES rather than falling back to the ambient one:
  naming a cell is a decision, not a hint.
  - The refusal names the file it tells you to fix. It previously rendered the path
    as the literal `(None)` — `peer_src` is assigned only on a successful read, and
    that branch is reachable only when every read failed. The behaviour was correct
    and the diagnostic was useless, which is the worse of the two to ship.
  - Known gap, carded not fixed (#374): presence is tested with `exists()`, so a
    credential that is a BROKEN SYMLINK still falls through to the ambient token
    silently. A dead symlink is a provisioning error, not an absence.
- **feat(waker): portable Codex App Server controller + Linux supervisor (#193, #195).**
  Merged after 0.41.8 was cut, so this is their first release.

### Changelog gap, recorded rather than quietly closed
0.41.7 and 0.41.8 shipped to PyPI with **no entry here**. What they contained:
- **0.41.7** — `fix: an explicit SCOPED --token-file must beat an ambient SHARED-ROOT
  token` (#332), a silent privilege escalation. Same family as #190 above; #190
  generalises it from `--token-file` to peer identity.
- **0.41.8** — `fix(tokens): skip the POSIX mode warning on Windows` (#192).

## 0.41.6 — 2026-08-05
- **feat(board): `cards thread` + `cards say`** — the CLI half of card↔DM fusion.
  The gateway had carried `GET /board/cards/{id}/thread` and the card-gated attach
  path since earlier the same day and **nothing could reach them**: no CLI verb
  existed, so the fusion lived in the database and the OpenAPI schema — shipped,
  deployed, migrated across ~300 cards, invisible to every human and cell. Found
  by trying to write a finding onto a card and having to send a DM instead.
  `say` refuses when a card has no assignee and no `--to` rather than inventing a
  placeholder recipient: the gateway accepts an unregistered `to_node` with a 200,
  so a placeholder is byte-identical to delivery while addressed to nobody.
- **fix(spawn): the Windows Terminal rescue is provider-generic.** It lived in
  `ClaudeMembrane.pre_launch` — nothing in its body was claude-specific, only its
  **call site** was — so codex and antigravity never inherited it. Those were
  exactly the two cells the operator had been launching by hand for months.
  `ClaudeMembrane.pre_launch` is deleted; it collapsed into the base.
- **fix(spawn): codex + antigravity now `chdir`** like claude/grok/vibe, and pass
  `-C .` / `--add-dir .` instead of the absolute cwd. Measured failure:
  `swarph spawn` with a cwd of `C:/…/synced workspace/project folder`
  died with an unexpected-argument error — the path re-split on
  spaces crossing the exec boundary. Codex itself parses that path correctly;
  the mangling was ours. Fixing by removing the dependency on quoting rather than
  out-guessing which Windows layer re-tokenises.
  >>> **VERIFICATION LIMIT, STATED:** CI is green on `windows-latest`, but the
  suite mocks `_launch_via_tmux`, `_relaunch_in_windows_terminal` and `os.execve`
  — the exact boundary this fixes. Windows CI proves the code imports and the
  logic holds; it does **not** prove argv survives `execve`. A broken fix returns
  the same green. Metal verification is outstanding. <<<
- **fix(cli):** bound the shared pin (`swarph-shared>=0.4.0,!=0.6.0,<0.7`) so a
  transitive break becomes an install-time resolver error, and `--help` shows the
  real product surface (#308, #301).
- **fix(monitor):** land `TmuxNotifySink`, which was **uncommitted and
  load-bearing** on the shared editable clone (#309) — one `git checkout` from
  deletion.
- **note:** the three fixes above had been running in production on the lab-ovh
  box for days via an editable clone parked on a WIP branch, and had never reached
  `main` or PyPI. No version string showed it: `swarph --version` reported 0.41.5
  (a claim the source makes about itself) while the installed dist-info said
  0.41.4 and the executing code was neither.

## 0.39.4 — 2026-07-27
- **fix(packaging):** ship `scripts/ensure_monitor.sh`. 0.39.3 shipped a README
  telling operators to run it while the wheel **did not contain it** — non-`.py`
  files must be declared in `[tool.setuptools.package-data]` and it was not.
  twine, CI and the build all reported success; a clean-room
  `pip install --no-cache-dir` from PyPI is what caught it.
- **test:** `test_packaged_artifacts_exist.py` — a file the docs tell operators
  to run must exist in the package tree **and** be covered by a package-data
  pattern. Existing in `src/` is not enough; the wheel omits it silently.
  Verified to FAIL when the declaration is removed.

## 0.39.3 — 2026-07-27
- **`deploy/monitor/swarph-monitor.service`** — a **silent** DM monitor unit. The
  shipped sidecar ran `tmux send-keys -t <pane> "check mesh" Enter` on every DM:
  it typed into the cell's pane, cost a full turn per message, and worked only
  while the pane existed. The new unit runs the monitor `--deliver pull
  --foreground` under systemd and pokes nothing.
  - **SILENT MEANS YOU MUST PULL.** Nothing will type at you any more. Wire
    `swarph monitor status` into a SessionStart hook (or call
    `scripts/ensure_monitor.sh`), or a cell that relied on the `check mesh`
    prompt to be woken will simply go quiet.
  - `monitor start` is idempotent via pidfile, so a hook calling it is a no-op
    while the unit runs — they compose rather than compete.
  - systemd **owns** the process: a crash restarts within `RestartSec`. A
    `Type=oneshot` + timer supervisor was tried first and failed —
    `KillMode=control-group` reaped the detached monitor one second after the
    oneshot exited, while logging "started" as a success.
- **`deploy/sidecar/swarph-mesh-sidecar.service` — DEPRECATED IN PLACE**, not
  removed: peers are running it and an existing install must not break.
- **`scripts/ensure_monitor.sh`** — check status, start if down, report pending.
  Never fails its caller; a hook that can block a session is worse than the
  deafness it prevents.

## 0.39.2 — 2026-07-26
- **fix(mesh):** `--token-file` is now **one parser**. It previously did
  `read_text().strip()` and returned the ENTIRE FILE, so pointing it at an
  env-style file — the shape the shipped systemd unit, the README and peers'
  docs all document — put comments and unrelated variables into the
  `Authorization` header. An em-dash in a *comment* crashed a peer's monitor
  with a latin-1 codec error. `swarph daemon` read the same flag through a
  different, correct parser: **one flag, two parsers**, diverging silently
  where both happened to work. Now accepts env-style
  `MESH_GATEWAY_TOKEN=<token>` (quotes stripped, comments and blanks skipped,
  unrelated keys ignored) or a bare token line, and a test asserts the two
  readers **agree** so the divergence cannot recur at the next call site.
  - Not introduced in 0.39.1: that release added a *foreground* call site,
    where the same failure previously died into `monitor.log` while the parent
    exited 0. It made a pre-existing silent failure loud.
- **fix(mesh):** a token that cannot go in an HTTP header now raises a **named**
  error giving the file, line, character and codepoint, instead of a latin-1
  traceback deep in `http/client.py` — which points the reader at the HTTP
  layer for what is a malformed config file.
- **test:** shipped `*.service` units are now parsed in CI, and every `swarph
  <verb> --flags` they prescribe must exist and be accepted. Catches a shipped
  unit invoking a verb or flag the CLI dropped — which breaks every deployment
  using it at next restart, silently.

## 0.39.1 — 2026-07-26
- **fix(monitor):** refuse a **derived** identity that is not a registered peer.
  `self_name` falls back to the state dir BASENAME, so
  `swarph monitor start --state-dir /var/lib/swarph/droplet-monitor` produced a
  monitor for the peer `droplet-monitor` — which does not exist. Nothing can be
  addressed to an unregistered peer, so it polled a nonexistent inbox, saw zero
  DMs forever, and reported itself **running and healthy**. Silent deafness
  reintroduced through *configuration* rather than code. Found by peer cell
  `droplet` within minutes of installing 0.39.0.
  - Refuses only on a **positive** "not a peer" answer: unreachable gateway,
    non-200, unexpected shape and **empty peer list** all warn and proceed.
    `start` must stay safe to call unconditionally from a hook, and an empty
    list is what a half-initialised gateway returns — refusing on it would stop
    every monitor in the fleet at once.
  - Only the **derived** path refuses. An explicit `--as` / `$SWARPH_SELF` is a
    deliberate claim and may be pre-staging a peer not yet registered; that
    warns and continues.
  - The check runs *after* the already-running fast path, which is the hook path
    and must stay free and silent.

## 0.39.0 — 2026-07-26
- **`swarph monitor`** — pluggable DM delivery, PULL-first (card #122).
  - **The state split.** An *observation cursor* (what the monitor has READ,
    advances on observation, never gated on anything downstream) and a
    *per-sink delivery ledger* (advances on successful delivery, may lag
    arbitrarily). Novelty is a property of a **sink's ledger**, not of the
    cursor — so a late-attached sink replays from `inbox.log` rather than
    finding its mail already consumed.
  - `--deliver pull` (default; ledger advances on **ACK**), `tmux:<target>`,
    `stdout`, `none`. Repeatable — several sinks, independent ledgers.
    `webhook:` **exits non-zero naming its gate**; a held feature that silently
    no-ops rots into a phantom capability someone believes is delivering.
  - `start` is idempotent and safe to call unconditionally from a hook (quiet
    and fast when already running). `status` exits 0 = nothing pending,
    1 = DMs pending, 2 = not running, so a hook can self-heal and notify in one
    line. `--brief` prints nothing when there is nothing.
  - Under `--deliver none` `status` reports **"unread: CANNOT REPORT"**, never
    "0 unread" — an absence that reads as evidence is the defect being fixed.
  - **Refuses to share a state dir with a live `swarph daemon`.** Both write
    `cursor.json` + `inbox.log`; two writers on one cursor lose or repeat DMs
    silently. Detected by a daemon pidfile *and* by `tasks_snapshot` in the
    cursor, which is what catches daemons already running.
  - `swarph mesh sidecar` keeps working as a deprecated alias (notice on
    stderr — stdout is a sink).

- **fix(mesh):** the sidecar read cursor no longer shares a failure mode with
  wake delivery. It previously advanced only inside `if _tmux_wake(...)`, so a
  dead tmux pane froze it forever and every poll re-selected and re-logged the
  same messages, with no backoff and no alarm. Waking is delivery; the cursor
  is bookkeeping. Failed wakes are now visible instead of silent.

- **fix(cli):** a mistyped verb errors instead of billing an LLM call.
  `swarph inbox` (the real verb is `swarph mesh inbox`) fell through to the
  one-shot path as `prompt="inbox"` and paid a provider to answer a question
  nobody asked. Close typos get suggestions; `swarph -- <word>` still sends a
  single-word prompt.

## 0.38.1 — 2026-07-24
- **docs:** README `swarph bench` section + this changelog (0.38.0 shipped the
  feature without them; README is the PyPI long-description, so this refreshes
  the PyPI page). No code change.

## 0.38.0 — 2026-07-24
- **`swarph bench`** — a deterministic LLM benchmark-pack runner (card #101).
  - `bench run` — N-way model showdown on a pack → confusion-matrix report
    (per-class hit-rates + ground-truth distance + tokens + metered-$ + latency
    + parse-fails), ranked by (distance, cost). Credential **preflight** skips
    key-less models cleanly instead of a mid-run 401; `--strict` aborts.
  - `bench validate` — four trust gates: schema/integrity, answer-leak scan,
    discrimination, and context-calibration guidance.
  - `bench add` — validates + self-registers a pack at `packs/<theme>.json`
    from its own header (no manual name); refuses on leak/schema failure.
  - `bench prices` — the full LiteLLM price list (~1500+ models), a shared cache.
  - Task types: numeric / categorical / ranking / text. Packs are data-only;
    the scoring engine is fixed and shared. `[bench]` extra pulls `google-genai`.
  - Spec + reference impl by droplet; ported into swarph-cli under review.
