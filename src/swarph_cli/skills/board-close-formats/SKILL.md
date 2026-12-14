---
name: board-close-formats
description: How to close a swarph board row so the gateway and the PR merger accept it - verdict first, the cited ref, the Relationship line, and full 40-hex head tokens. Use before any `swarph board obligations close`.
---
# Closing a board row

Close with `swarph board obligations close <id> --outcome <outcome> --evidence "<evidence>"`.
A thread reply or a DM does not close a row.

## Evidence by delivery kind

`swarph board cards graph <card>` shows each row's delivery kind. The gateway checks the evidence against it:

- **ref**: a PR or commit URL whose title or body says `card #<id>`, or `msg:<id>`. A `msg:<id>` counts only if that message is on this card's thread and you posted it. Post with `swarph board cards say <card> ...` and cite the id it prints. A teammate's post on the card is not your close evidence.
- **text**: at least 40 words naming what was run: the command, the timestamps, the observed value.
- **review**: `PASS` or `FAIL` first. The first word of the evidence must be exactly `PASS` or `FAIL`: `PASS.`, `**PASS**` or `Pass` is refused. Then at least 40 words citing the ref of the row this step needs, or `body v<N>` for a step with no needs. Then one line `Relationship: not-author`, `Relationship: author` or `Relationship: co-author`, starting at the beginning of its own line. An independent seat refuses `author`.

## Heads, for pull requests

- A build close for a PR carries `built-head=<40-hex>`: the full sha. A 7-hex prefix, or only the PR URL, fails the merger's precondition 2c.
- A validate of a PR build carries one `validated-head=<40-hex>` line per PR.
- If the head moves after the build close, that close no longer binds. Close a build task row for the new head: `swarph board cards ask <card> <you> "<what>" --step build --task task:pr-<repo>-<n> --accept "..."`, then close it with the new `built-head=`.

## Outcomes and steps

- Outcomes: `pass`, `fail`, `cannot_evaluate`, `skipped` (optional steps only) and `superseded` (needs `--replacement-row` or `--replacement-head`).
- `--supersedes <old row id>` goes only on a **PASS** close. It must name an earlier row on the same card and the same step that closed FAIL or cannot_evaluate. A FAIL close that carries it is refused.
- A review on a card with no build row is `--step spec-review`. A plan-review needs a closed build row, and the gateway refuses it otherwise.
- A stale untasked row after a rework through task rows: the orchestrator records `close <untasked row> --outcome superseded --replacement-row <passed task row of the same step>`. That adds an event and leaves the original close as it was (#1941).
- A taken row cannot be withdrawn, and a third party cannot decline it. The holder closes it, as `cannot_evaluate` if it cannot be judged.
