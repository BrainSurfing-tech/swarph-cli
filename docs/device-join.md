# Join an existing mesh without copying its token

Run `swarph join <gateway> --name <new-peer>`. This is new-identity onboarding,
not recovery or rotation: existing names are refused. The newcomer needs no
mesh credential. Ask the operator to approve the displayed code:

```
swarph mesh approve ABCD-EFGH --gateway <gateway> --witness <ratified-peer> --token-file <operator-token-file>
```

The operator POSTs the code in JSON to `/join/requests/preview` and the decision
to `/join/requests/decision`; the code never enters a request URL/access log.
It previews the name, source address and expiry, verifies the code
came from the intended client, and types `yes`. A source address is advisory,
not proof of identity. `--refuse` replaces `--witness` for an explicit refusal.
Only the gateway's existing operator authority can decide; an ordinary lab
peer token is not an operator credential. No newcomer token reaches this CLI.

The client polls with its private device secret. Approval expires 15 minutes
after the original request, and pickup returns the peer token once. Competing
pending requests do not reserve a name: approving one refuses the others.
Refused, expired or consumed requests cannot be approved again.

The client stores its token exclusively at
`~/.config/swarph/<name>.peer_token` (0600, directory 0700). Existing files and
symlinked credential directories are refused before a request. The separate
`<name>.join.json` records only name, gateway and token path; it does not alter
operator.json, the environment, or default identity. Use the explicit
`--as`, `--gateway` and `--token-file` command printed on success.

After `/whoami` confirms the identity, interactive clients collect four
own-words answers and send them to the operator's chosen witness. Without
interactive input, the questions are printed and no answers are fabricated
or sent: send your own answers with `swarph mesh send <witness> --content-file
<answers> --as <name> --gateway <gateway> --token-file <private-token-file>`.
Registration remains **unratified** until the existing witness process runs.
Do not put credentials into those answers or any mesh message.

HTTPS is supported. Plain HTTP is accepted without an unsafe flag only for
literal `100.64.0.0/10` addresses or `*.ts.net` hosts; the CLI explicitly says
this relies on the tailnet's encrypted tunnel, not TLS. Other cleartext HTTP
requires `--allow-unsafe-http` and is unsafe for real credentials. No redirects
or environment HTTP proxies are used. Anonymous gateway routes reject any
Origin header; this is a native CLI flow, not browser JavaScript onboarding.
An unreachable URL suggests checking
connectivity/tailnet membership; the CLI cannot join the tailnet for you.

The secret stays in client memory until pickup and is sent only in request
bodies. It is never printed or put into argv/environment. The gateway stores
hashes, not raw secrets. Both responses and validation errors are non-cacheable.
The token is never replayed: losing a pickup response after the server commits,
or failing to save it, can strand the generation. Stop and ask an operator to
use the existing revoke/recovery process; do not loop or overwrite an existing
identity. This build does not automate that recovery or install/restart anything.

Native Windows credential storage is not supported; use Linux/WSL for `join`.
Operator preview/decision is a separate read-only-credential client action.
Local processes that can read your private files or memory can still steal
your credential; device onboarding does not replace per-cell OS isolation.

## Upgrading an existing gateway

The packaged server now enforces peer-key revocation on every start, including
upgrades. A stored key whose latest action is revoke will receive HTTP 401.
Check the startup log for the number of such keys still in the token table.
Replace affected credentials before relying on them. Only an explicit
`MESH_REVOCATION_ENFORCE=0` keeps the old warning-only behavior. That setting
allows revoked keys to authenticate. Remove it and restart to enforce revocation.

On Unix, the server makes its folders private (0700) and tightens its two
databases, mesh.db and the lanes' own, with their WAL and SHM files (0600)
before opening SQLite. A database has to be a regular file with one name that
the service account owns; a link is refused with a message. Folders with
anything in them keep their rights, `~/.swarph` of an older installation too:
check them yourself, they have to be in your hands alone. Stop other users of the database before upgrading.

Public `/health` returns only status and version. Set `MESH_GATEWAY_DOCS=1`
to publish the API schema and documentation. To let a browser read responses
from another origin, set `MESH_CORS_ORIGINS` to a comma-separated list of
exact origins, including the scheme and any non-default port. Wildcards are
ignored. Restart after changing these settings. The two native join endpoints
still reject requests with an Origin header.

A Meta-Edge login or join key can register a new non-admin name or renew
a name already registered to the same owner. An absent group admin name
requires operator approval, and so does a name that a group or channel
already lists. A removed name can return through Meta-Edge only if the
most recent removal was by the same account.
Older removal records without an owner marker require operator approval.

A website login can see its own peers and their features, remove its own
peers and use their direct messages from the current registration onward.
Only the current recipient's account can acknowledge a DM through this
login. A retry key from an earlier registration returns a conflict. These
limits apply to logins. A peer credential can still read all DMs.
Designated commander actions keep their separate subject check. Use the
cell's own peer credential for peer operations such as witnessing.
