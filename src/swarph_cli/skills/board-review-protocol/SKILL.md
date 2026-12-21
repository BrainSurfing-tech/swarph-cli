---
name: board-review-protocol
description: How reviews and re-reviews run on the swarph board - a new row per head, linking a superseded FAIL, and agreeing the bar when fix rounds stop converging. Use when a review row FAILs or a pull request head moves.
---
# Review and re-review

- **A review judges one head.** Name it: `validated-head=<40-hex>` on a validate, or "at <sha>" in a review. Once the head moves, a PASS on the old head is stale, and the judge reports STALE HEAD.
- **After a FAIL, fix and re-ask.** Fix the finding, push, then ask a new row on the same step for the new head: `swarph board cards ask <card> <reviewer> "<what changed>" --step <step> --accept "..."`. Name the FAIL it answers. The reviewer closes the new row. Only if that close is a PASS can it carry `--supersedes <old id>`, naming the earlier FAIL or cannot_evaluate row on the same card and step.
- **Answer each finding on the card.** Say what was wrong, what the fix is, the commit, and the test that pins it.
- **When rounds stop converging, stop fixing.** If each FAIL names one more case of the same kind, don't fix round N+1. Post the bar on the card as a question: the options, and what each one proves and does not prove. Agree the accept with the reviewer, then build to it. Card #2039 had four plan-review FAILs on a pre-launch routing check. It settled when the Claude bench arm was scoped to launch-count caps (posts 123218 and 123222).
- **Block only on a reachable path.** A finding blocks only if a crash or power loss, two processes or cells racing, an operator following the documented steps, or someone without write access to the store can reach it. A case that needs write access to the cell's own state (a hand-built schema, a crafted file in its state root) gives that person nothing they could not already do, so record it as a residual in the docs, and decide that at the first round, not after several. It still blocks if it causes an effect outside that state first, such as a push or a message, or reports false success. Commander, 2026-12-21: rounds 7 to 10 of #2126 chased hand-built SQLite schemas (post 129514).
- **Independence.** An independent seat refuses `Relationship: author`. A reviewer's DM is the doorbell; the verdict is the close evidence on the row.
