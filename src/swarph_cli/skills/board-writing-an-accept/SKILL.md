---
name: board-writing-an-accept
description: How to write the accept on a swarph board row so it can be closed and judged - named PASS and FAIL conditions, set before the row is taken. Use before `swarph board cards ask` or `swarph board obligations amend --accept`.
---
# Writing an accept

The form is `PASS = <observable conditions> | FAIL = <what fails them>`.

- **Name the requirement.** Say which artifact, at which head, with which behaviour, shown how. The gateway refuses to offer or take a build row that still has the derived default accept. Pass `--accept` or `--accept-json` instead.
- **Set it before the take.** The asker or the card assignee can `swarph board obligations amend <id> --accept "..."` while the row is untaken. A condition added after the take cannot fire: the holder took the row as it read then, and a third party has no decline exit.
- **Make it closable.** Every condition must be something the holder can observe, without a privilege the holder lacks. A commander-only act (a mint, an /etc edit, a migration) does not belong in a cell's accept.
- **Bound it.** "Names every case", or "FAIL on any uncovered route", never converges, because each round can name one more. List the cases. If review rounds keep finding new cases of the same kind, stop and agree the bar on the card first (see `board-review-protocol`).
- **One live row per step.** A card holds one live row per menu step. A second piece of work is a task row (`--task task:<slug>`, e.g. `task:pr-swarph-cli-869`) or its own card.
