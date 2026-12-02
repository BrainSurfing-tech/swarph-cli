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
  The same reference's Daily token usage section explicitly lists
  `api_key_id` as a supported grouping. Card #1877's per-key reader makes
  one additional read of the same analytics route with that grouping,
  using the exact same UTC range and measure as the ungrouped account query.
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
`by_key` in `xai.json` contains only provider-issued API key UUIDs with daily
and month-to-date USD totals. The provider's free-form group labels and all
other response fields are discarded; key material is never stored. The
ungrouped account spend remains truth. An absent key ID contributes to the
account total but not a key row. Malformed, truncated, duplicate or
inconsistent grouped data leaves the existing snapshot untouched.

For ownership attribution, the operator creates
`swarph_state/usage/xai-key-map.json` (regular file, owner-only mode 0600,
same owner as the usage reader/display account). See
`deploy/xai-key-map.example.json` for the shape. Replace the synthetic UUID
with the key **ID**, not the API key or management key. Each value must be
a cell already listed for the xAI API pool in `pools.json`. Missing map means
all spend is unmapped; invalid map or a legacy snapshot without `by_key`
means key attribution is unavailable. The reader does not list or create
keys, and no extra credentials or permission scopes are required.

`swarph usage` shows the ten highest-spend key IDs today and their mapped
owners (or unmapped). Day/month attributed spend sums all mapped key IDs,
not just the top ten. Unattributed spend is the ungrouped account truth
minus mapped spend, flagged strictly above the greater of $1 and 20% of
daily truth. Gaps can reflect unassigned keys, keyless spend, or provider
reporting lag. The historical `report-run` command remains available to
append telemetry, but its ledger no longer determines the attribution
shown in this pool. This is observation, not a spend limiter.
