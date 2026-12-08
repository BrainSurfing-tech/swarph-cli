# Rotating a registered peer

The commander can rotate a peer without registering it again or changing its
roster or obligations. First read the commander-only `GET /peers/{name}/generations`
and use its `max_live` as the expected generation. If it is null there is no
live key to rotate. Every earlier key stops authenticating after rotation,
even when ordinary revocations are warn-only.

```text
swarph mesh rotate PEER --expected-gen N --token-file COMMANDER_FILE --out NEW_FILE
swarph mesh whoami --token-file NEW_FILE
```

Both commands accept `--gateway URL`. Rotate also accepts `--witness-dm-id ID`.
Unset `MESH_GATEWAY_TOKEN`; never supply a credential value on the command line.
Use existing real directories owned by root or the caller and not writable by
group or others, with private final parents (0700 is typical). The credential
must be a private regular file. The output must not already exist. These POSIX
checks do not isolate processes that share a UID (#1629).

On a definite refusal the empty reservation is removed. If the reply is lost
or writing/syncing the file fails, do not blindly retry: inspect generations,
then rotate at the current live generation with a fresh output path. If the
message says **saved, not verified**, keep the file and run the read-only
`whoami` command first. It prints only the peer and generation.
