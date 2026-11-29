# Narrow swarph release helper (Linux/systemd)

Installation and refresh are **COMMANDER only**. Use a reviewed checkout at a pinned, approved commit from a commander-controlled location. Do not install from a cell-writable checkout. The helper runs only `restart UNIT` and `verify UNIT X.Y.Z EPOCH` for an exact allowlisted system service; it never accepts a caller PID, file path, command, or environment override. This does not grant arbitrary `sudo systemctl` or `sudo python3`.

Before installing, review `deploy/swarph-release.units.allow` for this host. A line is `unit numeric_uid`; the template records the five services for the current release user, but do not assume uid 1000 on another host. For each entry inspect the exact system unit, `FragmentPath`, `DropInPaths`, `User`, executable, environment sources, and dependencies. Verify their privileged inputs are root-controlled and the monitor/proxy actually executes as the named non-root UID. Omit units with unreviewed drop-ins, aliases, delegations, privileged hooks, or user-writable privileged inputs. Repeat that review when units change. Keep root-owned, non-group/world-writable ancestors and regular files at all paths below; do not use symlinks.

From that reviewed checkout, **COMMANDER**:

```bash
sudo install -d -o root -g root -m 0755 /etc/swarph-release /usr/local/lib/swarph-release
sudo install -o root -g root -m 0644 deploy/swarph-release.units.allow /etc/swarph-release/units.allow
sudo install -o root -g root -m 0644 scripts/release_check.py /usr/local/lib/swarph-release/release_check.py
sudo install -o root -g root -m 0755 deploy/swarph-release /usr/local/sbin/swarph-release
sudo visudo -c -f deploy/sudoers.d/swarph-release
sudo install -o root -g root -m 0440 deploy/sudoers.d/swarph-release /etc/sudoers.d/swarph-release
sudo visudo -c
```

For a later reviewed verifier refresh, **COMMANDER** installs the new `scripts/release_check.py` to `/usr/local/lib/swarph-release/release_check.py.new` using the same ownership and mode, then uses `sudo mv -fT /usr/local/lib/swarph-release/release_check.py.new /usr/local/lib/swarph-release/release_check.py` to replace it atomically. If the launcher changes, review and refresh it with the verifier. Recheck `visudo -c` when changing the grant. To remove the grant, remove the sudoers entry before removing the helper.

`release.sh` still installs with `pip --user` and restarts importers one at a time. It stops if either helper command fails; it does not fall back after a helper error. Without the helper the old Commander-run restart/verify path remains. The privileged verifier checks the systemd process and cgroup before and after the scan and reports only PASS or a fixed failure reason. The look-up is deliberately bounded (three attempts, at most 64 MiB per attempt in 256 KiB chunks), not an attestation or a complete process-image inspection. A marker not observed in that budget fails closed.
