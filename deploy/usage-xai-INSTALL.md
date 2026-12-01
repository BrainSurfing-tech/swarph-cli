# xAI API usage reader — operator-only

These are user unit templates for the lab host. This PR does not install
or start them. The commander approves key placement and activation after
merge. A live read sends the key solely to xAI's management API over HTTPS.

## Required access

- In xAI Console → Settings → Management Keys, create a team-scoped
  **management key with only the Billing read permissions covering the two
  routes below; nothing else**. Do not select Billing writes, other groups,
  or a general-purpose key. The commander verifies the exact permission
  labels in the Console and records those labels (not the key) on #1877 before
  first use. The CLI does not introspect live key permissions.
  [xAI's official key picker](https://docs.grok.com/assets/docs/console/collections/create-management-key-light.png)
  shows the Billing group and the per-endpoint read/write controls.
- The [xAI Billing API reference](https://docs.grok.com/developers/rest-api-reference/management/billing)
  documents `POST /v1/billing/teams/{team_id}/usage` (read-only
  analytics, sum `usd`) and `GET /v1/billing/teams/{team_id}/prepaid/balance`.
  The [Management API overview](https://docs.grok.com/developers/rest-api-reference/management)
  distinguishes the operator's key-creation permission from the issued key.
- Place the secret out of band in
  `/home/ubuntu/.config/swarph/xai-management.key`. It must be a regular
  file owned by the account running the service, mode `0600`. Never paste
  the secret in a command, environment variable, `xai-usage.env`, or chat.
  Put only the non-secret `XAI_USAGE_TEAM_ID=<team UUID>` in
  `~/.config/swarph/xai-usage.env`. The reader refuses a missing or invalid
  team UUID or a missing key file before contacting xAI.

Once separately approved, copy the units to the service account's
`~/.config/systemd/user/`, confirm the installed executable path in
`ExecStart`, and have the operator run `systemctl --user daemon-reload` and
`systemctl --user enable --now usage-xai.timer`. Check the first snapshot
with `swarph usage show`, not by printing the key. To stop the producer,
disable and stop its timer and service (`systemctl --user disable --now
usage-xai.timer`; `systemctl --user stop usage-xai.service`). The prior
snapshot remains visible and goes stale after three hours.

## Interpretation

This is the xAI **API team** ledger, not the Cursor or SuperGrok subscription
pool. The provider reports UTC day and month-to-date spend through the same
exclusive cutoff stored as `read_at`. Prepaid ledger credits are returned in
signed USD cents; a negative ledger total is a positive credit balance.
`report-run` only attributes spend: same-window reports are subtracted from
account spend, and the day flags `UNATTRIBUTED` strictly above the greater of
$1 and 20% of truth. A gap can also reflect reporting lag or differences
between vendor event time and the caller's reporting time. No run report
changes the account totals. This is observation, not a spend limiter.
