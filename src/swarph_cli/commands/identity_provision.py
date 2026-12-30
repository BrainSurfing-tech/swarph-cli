"""`swarph cell identity`: give one cell its own OS identity, phase by phase (card #2007).

The tool never executes a privileged step. A ROOT, CELL or COMMANDER phase prints an
exact command block and stops; the next run reads what the block did. It never opens a
token file (it only lstats one), and no argument or environment variable carries a
credential. What the operator cannot observe itself comes back through a root-written
result file under RESULT_DIR, trusted only when it is reached with an O_NOFOLLOW walk and
every component is owned by TRUSTED_UID with no group or other write bit (Q2).

Operator gateway reads and DMs go through the operator's own `swarph` CLI in a child
process, so the operator's credential is resolved there and never in this process.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
import swarph_cli.proc_limit as proc_limit

# Test seams, the uidmove_lib --test-root pattern: production paths resolve under ROOT,
# and a result file must be owned by TRUSTED_UID. Constants, never flags or env vars,
# so the invoking user cannot redirect the trusted root.
ROOT = "/"
TRUSTED_UID = 0
RESULT_DIR = "/var/lib/swarph-provision"

OPT_SWARPH = "/opt/swarph/bin/swarph"
OPT_PYTHON = "/opt/swarph/bin/python3"
OLD_HOME = "/home/ubuntu"
UNIT_DIR = "/etc/systemd/system"
DROPIN = "zz-uid-move.conf"
NEW_PATH = "/opt/codex/bin:/opt/swarph/bin:/usr/bin:/bin"
# uidmove_lib.PROVIDERS["codex"]["files"]: the reviewed native package, not a copied binary.
CODEX_FILES = ("codex-package.json", "bin/codex", "bin/codex-exec-server",
               "bin/codex-code-mode-host", "codex-path/rg", "codex-resources/bwrap")
# uidmove_lib's list, less its lab peer name (#1685: the wheel names no lab-only peer);
# the operator peer itself is refused as a cell in _plan instead.
RESERVED = frozenset({"ubuntu", "root", "bin", "daemon", "nobody"})
NAME_RE = re.compile(r"[a-z](?:[a-z0-9-]{0,30}[a-z0-9])?")  # uidmove_lib.make_ctx
UUID_RE = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
SED_UUID = UUID_RE.replace("{", r"\{").replace("}", r"\}")  # the same pattern as a POSIX basic regex
WAKE_TIMEOUT_S = 15 * 60
DONE = ("passed", "satisfied")
ROLL_FORWARD = ("ROLL-FORWARD ONLY: the old generation is revoked; after rollback.py, "
                "the commander mints a fresh token for ubuntu (INSTALL.md:218-220)")
NOTE_END = "<!-- end swarph identity note -->"
PROXY_NOTE_END = "<!-- end swarph proxy cell note -->"  # install-agent-note.sh's block counts as the note
WINDOW_GUARD = ('H=$(date -u +%H%M) && D=$(date -u +%u) && { [ "$D" -gt 5 ] || [ "$H" -lt 1430 ] '
                '|| [ "$H" -ge 2100 ] || { echo "STOP: inside the weekday 14:30-21:00Z no-restart '
                'window" >&2; false; }; }')
OC_GUARD = '"${OC_BIN:?set OC_BIN to the binary in the cell session /proc/<pid>/cmdline}"'
CMDR = '"${CMDR_TOKEN_FILE:?the commander credential file}"'

PHASES = (
    ("P0", "plan", "OPERATOR"),
    ("P1", "quiesce", "OPERATOR"),
    ("P2", "runtime", "ROOT"),
    ("P3", "uid-move", "ROOT"),
    ("P4", "config", "COMMANDER then CELL"),
    ("P5", "rotate", "COMMANDER"),
    ("P6", "wake", "OPERATOR, COMMANDER, ROOT"),
    ("P7", "post-check", "ROOT then CELL"),
    ("P8", "canary", "CELL + OPERATOR"),
    ("P9", "retire", "OPERATOR"),
)
NAMES = {pid: name for pid, name, _ in PHASES}
# The dry-run plan's post-check and hold line for each phase (spec §5).
PLAN = {
    "P0": ("journal holds manifest_sha256", "REFUSE <reason>; nothing changed"),
    "P1": ("listing not truncated; every row the cell holds is closed or withdrawn; recaptured until P3",
           "HOLD quiesce: <cell> holds row(s) <ids>; finish or release, then rerun"),
    "P2": ("operator: /opt runtime and package checks, mcp import, swarph --version, /home/ubuntu 0711; "
           "result: HEAD == pin40, inventory sha256", "HOLD runtime: <item>; nothing changed"),
    "P3": ("operator: passwd home, home owner and 0750, old trees absent, drop-in root 0644 last with User=; "
           "already true = SATISFIED", "HOLD uid-move; rollback: sudo /usr/bin/python3 -I $U/rollback.py --cell C [--apply]"),
    "P4": ("result: manifest, config ok, mcp listed, note present",
           "HOLD config: <reason>; backup <path> restored; host not restarted"),
    "P5": ("SATISFIED only with the cell whoami AND (b1 old refused, or b2 generation read); else the rotate "
           "result: after-generation > before-generation, then old: refused, and no staged file left",
           "HOLD rotate: old generation may be revoked. $S/new is kept. Never reuse --out ..."),
    "P6": ("result: pin == session, unit active; drop-in delivers to exactly one codex:@pin with User=",
           "HOLD wake: drop-in unchanged or unit down; previous target <uuid>"),
    "P7": ("result: PASS: 0 check(s) failed", "HOLD post-check: <failed checks>; rollback.py is review-first"),
    "P8": ("C1: from_node, credential_author == C, trusted column credential_author, reply bound to the "
           "canary-in, created after P5; C2: a reply with N3 within 15 min, one retry", "HOLD canary: <C1/C2> <reason>"),
    "P9": ("P5, P7 and P8 passed under this manifest; no ubuntu session =C; only the old token file unlinked",
           "HOLD retire: <path> could not be removed | ubuntu session =C still running"),
}

_clock = time.time


class Refused(Exception):
    """A fixed refusal: nothing changed. Never built from file, config or gateway text."""


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Refused("invalid arguments (argv is never echoed)")


# ---- seams: paths, child processes, the operator's gateway ---------------------------

def _p(path):
    return path if ROOT == "/" else os.path.join(ROOT, path.lstrip("/"))


def _run(argv, timeout=120, env=None):
    """Every child process this tool starts. None of them is privileged."""
    try:
        return proc_limit.call(subprocess.run, argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout, env=env, role="command", site="identity_provision.123")
    except (OSError, subprocess.SubprocessError):
        return subprocess.CompletedProcess(argv, 127, "", "")


def _tmux():
    """ubuntu's own tmux (unprivileged), resolved on PATH."""
    return shutil.which("tmux") or "tmux"


def _operator(m, args):
    """The fake gateway transport in tests. The operator's CLI resolves its own credential."""
    r = _run([sys.executable, "-m", "swarph_cli", *args, "--as", m["operator_peer"],
              "--gateway", m["gateway_url"]])
    if r.returncode != 0:
        raise Refused("operator gateway call failed")
    return r.stdout


def _now():
    return datetime.fromtimestamp(_clock(), timezone.utc).isoformat(timespec="seconds")


def _when(value):
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


# ---- root-written files and passwd ----------------------------------------------------

def _read_root_file(path, limit=65536):
    """Text of a root-written file, else None: a symlink anywhere, a foreign owner or a
    group/other write bit on any component makes it absent, never trusted."""
    parts = [c for c in path.split("/") if c]
    try:
        fd = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return None
    try:
        for comp in parts[:-1] + [None]:
            st = os.fstat(fd)
            if st.st_uid != TRUSTED_UID or st.st_mode & 0o022:
                return None
            if comp is None:
                break
            child = os.open(comp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        ffd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            st = os.fstat(ffd)
            if (not stat.S_ISREG(st.st_mode)
                    or st.st_uid != TRUSTED_UID or st.st_mode & 0o022 or st.st_size > limit):
                return None
            data = os.read(ffd, limit + 1)
        finally:
            os.close(ffd)
        return data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        os.close(fd)


def _result_path(m, name):
    return f"{RESULT_DIR}/{m['cell']}/{name}.result"


def _result(m, name, any_rc=False):
    """Lines after `rc=0` (any rc with any_rc), or None when absent or untrusted."""
    text = _read_root_file(_result_path(m, name))
    lines = text.splitlines() if text else []
    if not lines or not re.fullmatch(r"rc=\d+", lines[0]) or (lines[0] != "rc=0" and not any_rc):
        return None
    return lines[1:]


def _field(lines, key, pattern):
    for line in lines or ():
        hit = re.fullmatch(rf"{key}: ({pattern})", line)
        if hit:
            return hit.group(1)
    return None


def _install(m, name):
    return f"sudo install -o root -g root -m 0644 /dev/stdin {_result_path(m, name)}"


def _passwd(name):
    try:
        lines = Path(_p("/etc/passwd")).read_text(encoding="utf-8").splitlines()
        for line in lines:
            f = line.split(":")
            if len(f) >= 7 and f[0] == name:
                return {"uid": int(f[2]), "gid": int(f[3]), "home": f[5]}
    except (OSError, ValueError):
        pass
    return None


# ---- manifest -------------------------------------------------------------------------

def _stub(cell):
    from swarph_cli.cell import cells_dir
    path = cells_dir() / f"{cell}.yaml"
    if not path.exists():
        return path, {}
    import yaml
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        raise Refused(f"admin stub {path} is unreadable") from None
    if not isinstance(data, dict):
        raise Refused(f"admin stub {path} is not a mapping")
    return path, data


def _manifest(a, stub, pin):
    from swarph_cli import __version__
    from swarph_cli.gateway_default import GatewayNotConfigured, env_gateway
    try:
        gateway = env_gateway()
    except GatewayNotConfigured:
        raise Refused("MESH_GATEWAY_URL is not set") from None
    cell, codex = a.cell, a.provider == "codex"
    home = f"/home/{cell}" if codex else _passwd(a.os_user)["home"]
    return {
        "cell": cell, "provider": a.provider, "os_user": a.os_user,
        "custody": "own_token" if codex else "proxy",
        "home": home, "workspace": f"{home}/{cell}" if codex else home,
        "state_dir": f"{home}/swarph_state/{cell}" if codex else f"{home}/.local/state/swarph",
        "runtime": {"swarph": OPT_SWARPH if codex else f"{home}/.local/bin/swarph",
                    "swarph_version": __version__, "mcp_extra": "swarph-cli[mcp]",
                    "provider_bin": "/opt/codex/bin/codex" if codex else "$OC_BIN"},
        "unit": f"swarph-monitor@{cell}.service",
        "dropin": f"{UNIT_DIR}/swarph-monitor@{cell}.service.d/{DROPIN}",
        "deliver": "codex:@pin" if codex else "unchanged",
        "gateway_url": gateway,
        "proxy_socket": None if codex else f"/run/swarph-proxy/{cell}.sock",
        "token_path": f"{home}/.config/swarph/{cell}.peer_token" if codex else None,
        "old_token_path": f"{OLD_HOME}/.config/swarph/{cell}.peer_token",
        "approval_policy": stub.get("approval_policy", "never"),
        "model": stub.get("model"),
        "uid_move": {"checkout": f"/root/swarph-uid-move-{pin[:12]}", "pin40": pin} if codex else None,
        "operator_peer": a.operator_peer,
    }


def _sha(m):
    return hashlib.sha256(json.dumps(m, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _plan(a):
    """P0's preconditions and the manifest. Raises Refused; changes nothing."""
    from swarph_cli import identity
    cell = a.cell
    a.operator_peer = identity.declared(a.operator_peer, env=identity.SELF_ONLY)[0]
    if a.operator_peer is None:
        if not a.dry_run:
            raise Refused("--operator-peer is required when no SWARPH_SELF is declared")
        a.operator_peer = "<operator-peer>"
    elif not NAME_RE.fullmatch(a.operator_peer):
        raise Refused("invalid --operator-peer")
    if not NAME_RE.fullmatch(cell) or cell in RESERVED or cell == a.operator_peer:
        raise Refused(f"cell must be a non-reserved name matching {NAME_RE.pattern}, not the operator peer")
    if a.provider == "codex" and a.os_user != cell:
        raise Refused("codex: --os-user must equal the cell (uid_move names the user after it)")
    if a.provider == "opencode" and (a.os_user != f"cell-{cell}" or _passwd(a.os_user) is None):
        raise Refused(f"opencode: --os-user must be the existing user cell-{cell}")
    _, stub = _stub(cell)
    if "os_user" in stub and stub["os_user"] != a.os_user:
        raise Refused("the admin stub names a different os_user")
    pin = a.uid_move_pin or ""
    if a.provider == "codex" and not re.fullmatch(r"[0-9a-f]{40}", pin):
        if not a.dry_run:
            raise Refused("codex: --uid-move-pin <40-hex reviewed lab-orchestrator commit> is required")
        pin = "<PIN40>"
    return _manifest(a, stub, pin)


# ---- command blocks (pure functions of the manifest and journalled values) -------------

def _as(m, argv, env="", tail=""):
    """A CELL line: the commander's sudo runs argv as the cell, from its home."""
    path = NEW_PATH if m["provider"] == "codex" else f"{m['home']}/.local/bin:/usr/bin:/bin"
    inner = (f"cd {shlex.quote(m['home'])} && exec runuser -u {shlex.quote(m['os_user'])} -- env -i "
             f"HOME={shlex.quote(m['home'])} PATH={shlex.quote(path)} LANG=C.UTF-8 "
             f"MESH_GATEWAY_URL={shlex.quote(m['gateway_url'])} {env}{shlex.join(argv)}")
    return f"sudo sh -c {shlex.quote(inner)}{tail}"


def _cell_cmd(m, verb, *args):
    argv = [m["runtime"]["swarph"], "cell", "identity", verb, m["cell"], "--provider", m["provider"], *args]
    if m["provider"] == "codex":
        return _as(m, argv)
    return _as(m, argv, env='OC_BIN="$1" ', tail=f" sh {OC_GUARD}")


def _u(m):
    return f"{m['uid_move']['checkout']}/deploy/uid-move"


def _block_p2(m):
    if m["provider"] != "codex":
        return "\n".join([
            "# P2 (ROOT): the result directory. opencode keeps its user-site runtime (Q5 open).",
            f"sudo install -d -o root -g root -m 0755 {RESULT_DIR} {RESULT_DIR}/{m['cell']} \\",
            f"&& printf 'rc=0\\n' | {_install(m, 'P2')}"])
    ck, pin, c = m["uid_move"]["checkout"], m["uid_move"]["pin40"], m["cell"]
    return "\n".join([
        "# P2 (ROOT): runtime, pinned bootstrap and inventory (INSTALL.md steps 1-2). Review, then paste.",
        ': "${BUNDLE:?the reviewed lab-orchestrator git bundle}" \\',
        '&& : "${CODEX_TARBALL:?the reviewed codex-package-<triple>.tar.gz}" \\',
        "&& sudo install -d -o root -g root -m 0755 /opt/codex \\",
        '&& sudo tar -C /opt/codex --no-same-owner -xzf "$CODEX_TARBALL" \\',
        "&& sudo /usr/bin/python3 -m venv /opt/swarph \\",
        f"&& sudo /opt/swarph/bin/pip install {shlex.quote(m['runtime']['mcp_extra'] + '==' + m['runtime']['swarph_version'])} \\",
        f'&& sudo git clone --quiet --no-checkout "$BUNDLE" {ck} \\',
        f"&& sudo git -C {ck} -c advice.detachedHead=false checkout --quiet --detach {pin} \\",
        f"&& sudo git -C {ck} fsck --strict \\",
        f'&& [ "$(sudo git -C {ck} rev-parse HEAD)" = {pin} ] \\',
        f"&& sudo /usr/bin/python3 -I {_u(m)}/inventory.py --cell {c} --json /root/uid-move-inventory.json \\",
        f"&& sudo chmod 0711 {OLD_HOME} \\",
        f"&& sudo install -d -o root -g root -m 0755 {RESULT_DIR} {RESULT_DIR}/{c} \\",
        f"&& printf 'rc=0\\nhead: %s\\ninventory_sha256: %s\\n' \"$(sudo git -C {ck} rev-parse HEAD)\" "
        f"\"$(sudo sha256sum /root/uid-move-inventory.json | cut -d' ' -f1)\" | {_install(m, 'P2')}"])


def _block_p3(m, rows):
    u, c = _u(m), m["cell"]
    return "\n".join([
        "# P3 (ROOT): the uid move, INSTALL.md steps 4-5 verbatim, from the pinned checkout.",
        "# uid_move's own printed COMMANDER tail (revoke and mint by hand, re-pin a uuid) is",
        "# SUPERSEDED by P4-P9 of this tool: do not follow it.",
        f'sudo /usr/bin/python3 -I "{u}/uid_move.py" --cell {c} --rows-json {rows}',
        "# read every printed step of the dry run above, then:",
        f'sudo /usr/bin/python3 -I "{u}/uid_move.py" --cell {c} --rows-json {rows} --apply'])


def _block_p4(m):
    sha = m["_sha"]
    lines = []
    if m["provider"] == "codex":
        login = f"cd {m['home']} && exec runuser -u {m['os_user']} -- /opt/codex/bin/codex login --device-auth"
        lines += ["# P4 COMMANDER: Codex device login as the new user; never read /home/ubuntu/.codex",
                  f"sudo sh -c {shlex.quote(login)}"]
    lines += ["# P4 CELL: write or verify the config, run the native checker and the MCP gate, add the note",
              f"OUT=$({_cell_cmd(m, 'config', '--manifest-sha', sha)}) \\",
              f"&& printf 'rc=0\\n%s\\n' \"$OUT\" | {_install(m, 'P4')}"]
    return "\n".join(lines)


def _whoami_cell(m):
    return _as(m, [OPT_SWARPH, "mesh", "whoami", "--gateway", m["gateway_url"], "--token-file", m["token_path"]])


def _whoami_old(m):
    return f"swarph mesh whoami --gateway {shlex.quote(m['gateway_url'])} --token-file {m['old_token_path']}"


def _block_verify(m):
    return "\n".join([
        "# P5 verify-only (CELL + COMMANDER as the credential owner). Changes nothing.",
        f"{{ AFTER=$({_whoami_cell(m)} 2>/dev/null) || AFTER=refused; }}; \\",
        f"if {_whoami_old(m)} >/dev/null 2>&1; then OLDST=live; else OLDST=refused; fi; \\",
        f"printf 'rc=0\\nafter: %s\\nold: %s\\n' \"$AFTER\" \"$OLDST\" | {_install(m, 'P5-verify')}"])


_B2 = ('import sys\n'
       'from swarph_cli.commands import join, peer_rotate as p\n'
       'url, _ = join._gateway(sys.argv[2])\n'
       'code, body, _ = join._request(url, "GET", "/peers/%s/generations" % sys.argv[3], token=p._credential(sys.argv[1]))\n'
       'assert code == 200\n'
       'g = body["generations"]\n'
       'print("live: " + " ".join(str(r["key_generation"]) for r in g if r["live"]))\n'
       'print("epoch: %d" % max([r["key_generation"] for r in g if r["minted_via"] == "rotate"] or [0]))')


def _block_b2(m):
    return "\n".join([
        "# P5 (b2) COMMANDER-only generation read: the old token file is absent, so its absence proves nothing.",
        f"OUT=$({OPT_PYTHON} -I -c {shlex.quote(_B2)} {CMDR} {shlex.quote(m['gateway_url'])} {m['cell']}) \\",
        f"&& printf 'rc=0\\n%s\\n' \"$OUT\" | {_install(m, 'P5-b2')}"])


def _block_rotate(m, jdir):
    c, tok = m["cell"], m["token_path"]
    put = f"sudo runuser -u {c} -- sh -c 'umask 077; mkdir -p {Path(tok).parent}; set -C; cat > \"$1\"' sh {tok} < \"$S/new\""
    return "\n".join([
        "# P5 rotate (COMMANDER, never root). NO RETURN: the rotate revokes every live generation of",
        f"# {c}. Every line is chained with &&; a failure stops the chain and keeps the staged file.",
        f"N=$({_whoami_old(m)} | sed -n 's/^{c} generation \\([1-9][0-9]*\\)$/\\1/p') && [ -n \"$N\" ] \\",
        f"&& S=$(mktemp -d {jdir}/stage.XXXXXXXX) \\",
        f"&& swarph mesh rotate {c} --expected-gen \"$N\" --gateway {shlex.quote(m['gateway_url'])} --token-file {CMDR} --out \"$S/new\" \\",
        f"&& {put} \\",
        f"&& AFTER=$({_whoami_cell(m)}) \\",
        f"&& {{ if {_whoami_old(m)} >/dev/null 2>&1; then OLDST=live; else OLDST=refused; fi; }} \\",
        f"&& printf 'rc=0\\nbefore: {c} generation %s\\nafter: %s\\nold: %s\\n' \"$N\" \"$AFTER\" \"$OLDST\" | {_install(m, 'P5')} \\",
        '&& [ "$OLDST" = refused ] \\',
        '&& shred -u "$S/new"'])


def _pin_path(m):
    return f"{m['home']}/.local/state/swarph/sessions/{m['cell']}.codex-pin"


def _block_p6(m, session, previous):
    c, unit, dropin = m["cell"], m["unit"], m["dropin"]
    if m["provider"] != "codex":
        inner = ('tmux kill-session -t "=$1" 2>/dev/null; tmux new-session -d -s "$1" '
                 '&& tmux set-option -t "=$1:" remain-on-exit on && tmux respawn-pane -k -t "=$1:" "$2" --auto')
        outer = (f"cd {shlex.quote(m['home'])} && exec runuser -u {m['os_user']} -- env -i HOME={shlex.quote(m['home'])} "
                 f"PATH=/usr/bin:/bin TERM=xterm-256color LANG=C.UTF-8 sh -c {shlex.quote(inner)} sh {c} \"$1\"")
        return "\n".join([
            "# P6 CELL: relaunch with the host's own argv; remain-on-exit is set first (lib.sh:51-64)",
            f"{WINDOW_GUARD} \\",
            f"&& sudo sh -c {shlex.quote(outer)} sh {OC_GUARD} \\",
            "&& sleep 15 \\",
            f"&& pgrep -x -u {m['os_user']} \"$(basename \"$OC_BIN\" | cut -c1-15)\" >/dev/null \\",
            f"&& printf 'rc=0\\nrunning: yes\\n' | {_install(m, 'P6')}"])
    if session is None:
        find = f"ls -t {m['home']}/.codex/sessions/*/*/*/rollout-*.jsonl 2>/dev/null | head -n 1"
        return "\n".join([
            "# P6 step 1 of 2. The operator wrote the admin stub keys (os_user, approval_policy, cwd).",
            "# COMMANDER: a fresh session (Q11); wait until it has answered its first turn",
            f"swarph spawn {c}",
            "# CELL: record that session's rollout UUID",
            f"NEW=$(sudo runuser -u {c} -- sh -c {shlex.quote(find)} | sed -n 's/.*-\\({SED_UUID}\\)\\.jsonl$/\\1/p') \\",
            f"&& [ -n \"$NEW\" ] && printf 'rc=0\\nsession: %s\\n' \"$NEW\" | {_install(m, 'P6-session')}"])
    check = "[ \"$(stat -c %u:%a \"$1\")\" = \"$(id -u):600\" ] && cat \"$1\""
    if previous:
        repin = [f"&& [ \"$(sudo grep -c -- '--deliver codex:{previous}' {dropin})\" = 1 ] \\",
                 f"&& sudo sed -i 's/--deliver codex:{previous}/--deliver codex:@pin/' {dropin} \\"]
    else:
        repin = [f"&& [ \"$(sudo grep -c -- '--deliver codex:@pin' {dropin})\" = 1 ] \\"]
    return "\n".join([
        f"# P6 step 2 of 2. The operator set session_id: {session} in the admin stub.",
        "# COMMANDER: the resuming spawn writes the cell-owned 0600 pin",
        f"swarph spawn {c}",
        "# ROOT: re-pin the wake to codex:@pin, outside the weekday 14:30-21:00Z no-restart window",
        f"{WINDOW_GUARD} \\",
        f"&& PIN=$(sudo runuser -u {c} -- sh -c {shlex.quote(check)} sh {_pin_path(m)}) && [ \"$PIN\" = {session} ] \\",
        *repin,
        f"&& sudo systemctl daemon-reload && sudo systemctl start {unit} \\",
        f"&& printf 'rc=0\\npin: %s\\nactive: %s\\n' \"$PIN\" \"$(systemctl is-active {unit})\" | {_install(m, 'P6')}"])


def _block_p7(m):
    c = m["cell"]
    if m["provider"] != "codex":
        script = ('cd "$HOME" || exit 1; if [ -n "$(find . -name "*.peer_token" -print -quit)" ]; then '
                  'echo "FAIL  token     a token file is in the home"; exit 1; fi; '
                  'echo "PASS  token     no token file in the home"; '
                  '"$HOME/.local/bin/swarph" proxy call whoami --socket "$1" --args-json "{}" >/dev/null '
                  '|| { echo "FAIL  proxy     whoami over the socket"; exit 1; }; '
                  'echo "PASS  proxy     whoami over the socket"; echo "PASS: 0 check(s) failed"')
        run = _as(m, ["sh", "-c", script, "sh", m["proxy_socket"]])
        return "\n".join([
            "# P7 CELL: no token file in the cell's home, and whoami over the proxy socket",
            f"{{ OUT=$({run}); RC=$?; printf 'rc=%s\\n%s\\n' \"$RC\" \"$OUT\" | {_install(m, 'P7')}; }}"])
    lib = "/usr/local/lib/swarph-uid-move"
    return "\n".join([
        "# P7 ROOT then CELL: INSTALL.md step 10, the post-move check as the new uid",
        f"sudo install -d -o root -g root -m 0755 {lib} \\",
        f"&& sudo install -o root -g root -m 0644 \"{_u(m)}/post_move_check.py\" \"{_u(m)}/uidmove_lib.py\" {lib}/ \\",
        f"&& sudo install -o {c} -g {c} -m 0600 /root/uid-move-inventory.json /home/{c}/uid-move-inventory.json \\",
        f"&& {{ OUT=$(sudo runuser -u {c} -- env MESH_GATEWAY_URL={shlex.quote(m['gateway_url'])} /usr/bin/python3 -I "
        f"{lib}/post_move_check.py --cell {c} --deny-list /home/{c}/uid-move-inventory.json); RC=$?; "
        f"printf 'rc=%s\\n%s\\n' \"$RC\" \"$OUT\" | {_install(m, 'P7')}; }}"])


def _block_c1(m, n1, in_id):
    return "\n".join([
        "# P8 C1 CELL: the provider's own MCP stanza receives the canary DM and replies to it as the cell",
        f"OUT=$({_cell_cmd(m, 'canary', '--nonce', n1, '--in-id', str(in_id), '--manifest-sha', m['_sha'])}) \\",
        f"&& printf 'rc=0\\n%s\\n' \"$OUT\" | {_install(m, 'P8-c1')}"])


# ---- operator probes --------------------------------------------------------------------

def _runtime_probe(m):
    """P2's operator checks (uid_move.py:87-122 plus the runtime pins). Names only."""
    if m["provider"] != "codex":
        return None
    bad = []
    for rel in [OPT_SWARPH] + [f"/opt/codex/{f}" for f in CODEX_FILES]:
        try:
            st = os.lstat(_p(rel))
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != TRUSTED_UID or st.st_mode & 0o022
                    or st.st_size == 0 or (not rel.endswith(".json") and not st.st_mode & 0o111)):
                bad.append(rel)
        except OSError:
            bad.append(rel)
    if bad:
        return f"unsafe or missing {', '.join(bad)}"
    imp = _run([_p(OPT_PYTHON), "-I", "-c", "import mcp.server.fastmcp; from swarph_cli.commands import mcp_server"])
    if imp.returncode != 0:
        return "the /opt/swarph mcp extra does not import"
    ver = _run([_p(OPT_SWARPH), "--version"])
    if ver.returncode != 0 or not re.search(rf"(?<![\d.]){re.escape(m['runtime']['swarph_version'])}(?![\d.])", ver.stdout):
        return "/opt/swarph version differs from the manifest"
    try:
        if stat.S_IMODE(os.lstat(_p(OLD_HOME)).st_mode) != 0o711:
            return f"{OLD_HOME} is not 0711"
    except OSError:
        return f"{OLD_HOME} missing"
    return None


def _dropin_text(m):
    return _read_root_file(m["dropin"])


def _moved_probe(m):
    """P3's operator checks; a list of failed item names (empty: the move holds)."""
    if m["provider"] != "codex":
        return [] if _passwd(m["os_user"]) else ["user"]
    c, bad = m["cell"], []
    ent = _passwd(c)
    if not ent or ent["home"] != m["home"]:
        bad.append("passwd home")
    try:
        st = os.lstat(_p(m["home"]))
        if not stat.S_ISDIR(st.st_mode) or not ent or st.st_uid != ent["uid"] or stat.S_IMODE(st.st_mode) != 0o750:
            bad.append(f"{m['home']} owner or mode")
    except OSError:
        bad.append(m["home"])
    for old in (f"{OLD_HOME}/{c}", f"{OLD_HOME}/swarph_state/{c}"):
        if os.path.lexists(_p(old)):
            bad.append(f"{old} still present")
    text = _dropin_text(m)
    try:
        mode = stat.S_IMODE(os.lstat(_p(m["dropin"])).st_mode)
        later = [n for n in os.listdir(_p(str(Path(m["dropin"]).parent))) if n.endswith(".conf") and n > DROPIN]
    except OSError:
        mode, later = None, []
    if text is None or mode != 0o644 or later:
        bad.append("drop-in owner, mode or order")
    elif not [ln for ln in text.splitlines() if ln.strip().startswith("User=")][-1:] == [f"User={c}"]:
        bad.append("drop-in User=")
    return bad


def _pin_probe(m):
    if m["provider"] != "codex":
        return None
    text = _dropin_text(m) or ""
    if text.count("--deliver codex:@pin") != 1 or re.search(rf"--deliver codex:{UUID_RE}", text):
        return "drop-in does not deliver to exactly one codex:@pin"
    if f"User={m['cell']}" not in text:
        return "drop-in User="
    return None


def _staged(jdir):
    return sorted(str(p) for p in Path(jdir).glob("stage.*/new"))


# ---- phases ---------------------------------------------------------------------------
# A step returns ("done", state, observed) or ("stop", state, block-or-None, line).

def _p0(ctx, ph):
    return ("done", "passed", {"manifest_sha256": ctx["sha"]})


def _quiesce(ctx):
    """Capture the cell's rows: why it must wait, or None. uid_move refuses a capture older
    than 15 minutes, so the P1 probe recaptures on every run until P3 is done."""
    m = ctx["m"]
    raw = _operator(m, ["board", "obligations", "list", "--holder", m["cell"], "--json"])
    try:
        data = json.loads(raw)
        rows = data["obligations"]
        assert isinstance(rows, list) and data.get("truncated") is False
    except (ValueError, KeyError, TypeError, AssertionError):
        return "the obligations listing is truncated or unreadable; rerun"
    from swarph_cli.cell import _atomic_write_text
    _atomic_write_text(ctx["jdir"] / "rows.json", json.dumps(data, sort_keys=True) + "\n")
    held = [r.get("id") for r in rows if isinstance(r, dict) and r.get("holder") == m["cell"]
            and r.get("status") not in ("closed", "withdrawn")]
    if held:
        ids = ", ".join(f"#{i}" for i in held if isinstance(i, int))
        return f"{m['cell']} holds row(s) {ids}; finish or release, then rerun"
    return None


def _p1(ctx, ph):
    bad = _quiesce(ctx)
    if bad:
        return ("stop", "held", None, f"HOLD quiesce: {bad}")
    return ("done", "passed", {"captured_at": _now()})


def _p2(ctx, ph):
    m = ctx["m"]
    block = _block_p2(m)
    res = _result(m, "P2")
    if res is None:
        return ("stop", "printed", block, "HOLD runtime: run the ROOT block above, then rerun; nothing changed")
    if m["provider"] == "codex":
        if _field(res, "head", "[0-9a-f]{40}") != m["uid_move"]["pin40"]:
            return ("stop", "held", block, "HOLD runtime: the pinned checkout HEAD differs from pin40; nothing changed")
        bad = _runtime_probe(m)
        if bad:
            return ("stop", "held", block, f"HOLD runtime: {bad}; nothing changed")
        launcher = _run([_tmux(), "display-message", "-p", "-t", f"={m['cell']}:", "#{pane_start_command}"]).stdout.strip()
        return ("done", "passed", {
            "inventory_sha256": _field(res, "inventory_sha256", "[0-9a-f]{64}"),
            # a launcher is only a record for rollback; anything token-like is withheld
            "launcher": launcher if re.fullmatch(r"[\w ./:=@'\"-]{1,400}", launcher)
            and "token" not in launcher.lower() else None})
    return ("done", "passed", {})


def _p3(ctx, ph):
    m = ctx["m"]
    bad = _moved_probe(m)
    if not bad:
        return ("done", "satisfied" if ph["state"] == "planned" else "passed", {})
    if m["provider"] != "codex":
        return ("stop", "held", None, "HOLD: no reviewed mover for opencode (uidmove_lib.py:34)")
    block = _block_p3(m, ctx["jdir"] / "rows.json")
    if ph["state"] == "planned":
        return ("stop", "printed", block, "HOLD uid-move: run the ROOT block above, then rerun")
    return ("stop", "held", block, f"HOLD uid-move: {', '.join(bad)}; rollback: sudo /usr/bin/python3 -I "
                                   f"{_u(m)}/rollback.py --cell {m['cell']} [--apply]")


def _p4(ctx, ph):
    m = ctx["m"]
    block = _block_p4(m)
    res = _result(m, "P4")
    if res is None:
        return ("stop", "printed", block, "HOLD config: run the block above, then rerun; host not restarted")
    want = [f"manifest: {ctx['sha']}", "config ok", "mcp listed", "note present"]
    if [ln for ln in want if ln not in res]:
        return ("stop", "held", block, "HOLD config: the result lacks config ok / mcp listed / note present; "
                                       "backup restored; host not restarted")
    return ("done", "passed", {"backup": _field(res, "backup", r"/[\w./-]+")})


def _p5(ctx, ph):
    m, j, jdir = ctx["m"], ctx["j"], ctx["jdir"]
    if m["custody"] != "own_token":
        return ("done", "satisfied", {"custody": "proxy"})
    c = m["cell"]
    rotate = _block_rotate(m, jdir)
    rec = _result(m, "P5")
    if rec is not None or ph["observed"].get("stage") == "rotate":
        return _p5_rotated(ctx, ph, rec, rotate)
    verify = _result(m, "P5-verify")
    if verify is None:
        ph["observed"]["stage"] = "verify"
        return ("stop", "printed", _block_verify(m), "HOLD rotate: run the verify-only block above, then rerun")
    gen = _field(verify, "after", rf"{c} generation [1-9][0-9]*")
    gen = int(gen.rsplit(" ", 1)[1]) if gen else None
    failure = None
    if gen is not None and os.path.lexists(_p(m["old_token_path"])):
        if _field(verify, "old", "live|refused") == "refused":   # (b1)
            j["point_of_no_return"] = True
            return ("done", "satisfied", {"stage": "verify", "generation": gen, "proof": "b1"})
    elif gen is not None:
        proof = _b2_proof(m, gen)
        if proof is None:
            ph["observed"]["stage"] = "b2"
            return ("stop", "printed", _block_b2(m),
                    "HOLD rotate: old path absent; commander generation read required")
        if proof == "clean":   # (b2)
            j["point_of_no_return"] = True
            return ("done", "satisfied", {"stage": "b2", "generation": gen, "proof": "b2"})
        if proof == "older-live":
            failure = "FAIL rotate: older generation live; the rotate block above needs the commander's go"
    ph["observed"]["stage"] = "rotate"
    j["point_of_no_return"] = True
    return ("stop", "printed", rotate, failure or "HOLD rotate: not satisfied without a rotate; "
                                                  "run the rotate block above with the commander's go")


def _b2_proof(m, gen):
    lines = _result(m, "P5-b2")
    if lines is None:
        return None
    live, epoch = _field(lines, "live", r"[0-9 ]*"), _field(lines, "epoch", r"[0-9]+")
    if live is None or epoch is None:
        return None
    live = [int(x) for x in live.split()]
    if any(g < gen for g in live):
        return "older-live"
    return "clean" if int(epoch) <= gen and gen in live else "not-proven"


def _p5_rotated(ctx, ph, rec, rotate):
    m, c = ctx["m"], ctx["m"]["cell"]
    recovery = (f"HOLD rotate: old generation may be revoked. $S/new is kept. Never reuse --out. Run whoami on "
                f"$S/new first; if delivery is uncertain, read /peers/{c}/generations as commander and rotate "
                "at max_live with a FRESH --out")
    if rec is None:
        return ("stop", "held", rotate, recovery)
    before = _field(rec, "before", rf"{c} generation [1-9][0-9]*")
    after = _field(rec, "after", rf"{c} generation [1-9][0-9]*")
    if before is None or after is None:
        return ("stop", "held", rotate, recovery)
    before_gen, after_gen = int(before.rsplit(" ", 1)[1]), int(after.rsplit(" ", 1)[1])
    if not after_gen > before_gen:
        return ("stop", "held", rotate, recovery)
    rotated_old = _field(rec[rec.index(f"after: {after}"):], "old", "live|refused")
    if rotated_old != "refused":
        return ("stop", "held", rotate, "FAIL rotate: old generation live")
    if _staged(ctx["jdir"]):
        return ("stop", "held", rotate, recovery)
    return ("done", "passed", {"stage": "rotate", "before": before_gen, "generation": after_gen})


def _p6(ctx, ph):
    m, obs = ctx["m"], ph["observed"]
    if m["provider"] != "codex":
        block = _block_p6(m, None, None)
        res = _result(m, "P6")
        if res is None or "running: yes" not in res:
            return ("stop", "printed" if res is None else "held", block, "HOLD wake: the host is not running")
        return ("done", "passed", {})
    if "previous" not in obs:
        hit = re.search(rf"--deliver codex:({UUID_RE})", _dropin_text(m) or "")
        obs["previous"] = hit.group(1) if hit else None
    prev = obs["previous"] or "none"
    _write_stub(m, {"schema_version": "v1", "name": m["cell"], "role": m["cell"], "provider": "codex",
                    "cwd": m["home"], "os_user": m["os_user"], "approval_policy": m["approval_policy"]})
    session = _field(_result(m, "P6-session"), "session", UUID_RE)
    if session is None:
        return ("stop", "printed", _block_p6(m, None, None),
                f"HOLD wake: drop-in unchanged or unit down; previous target {prev}")
    _write_stub(m, {"session_id": session})
    block = _block_p6(m, session, obs["previous"])
    res = _result(m, "P6")
    if res is None or _field(res, "pin", UUID_RE) != session or "active: active" not in res or _pin_probe(m):
        return ("stop", "printed" if res is None else "held", block,
                f"HOLD wake: drop-in unchanged or unit down; previous target {prev}")
    return ("done", "passed", {"previous": obs["previous"], "session": session})


def _write_stub(m, keys):
    """Add the admin stub keys; a different existing value refuses (never overwritten)."""
    from swarph_cli.cell import _atomic_write_text
    path, stub = _stub(m["cell"])
    clash = sorted(k for k, v in keys.items() if k in stub and stub[k] != v)
    if clash:
        raise Refused(f"admin stub {path} already sets a different {', '.join(clash)}")
    add = "".join(f"{k}: {json.dumps(v)}\n" for k, v in keys.items() if k not in stub)
    if add:
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(path, text + ("" if not text or text.endswith("\n") else "\n") + add)


def _p7(ctx, ph):
    m = ctx["m"]
    block = _block_p7(m)
    res = _result(m, "P7", any_rc=True)
    if res is None:
        return ("stop", "printed", block, "HOLD post-check: run the block above, then rerun")
    if _result(m, "P7") is None or "PASS: 0 check(s) failed" not in res:
        failed = sorted({h.group(1) for ln in res if (h := re.match(r"FAIL\s+([a-z][a-z-]{0,20})\b", ln))})
        return ("stop", "held", block, f"HOLD post-check: failed {', '.join(failed) or 'unknown'}; "
                                       "rollback.py is review-first, then roll-forward (spec §8)")
    return ("done", "passed", {})


def _inbox(m):
    try:
        rows = json.loads(_operator(m, ["mesh", "inbox", "--peek", "--json", "--limit", "200"]))["messages"]
        return {r["id"]: r for r in rows if isinstance(r, dict) and isinstance(r.get("id"), int)}
    except (ValueError, KeyError, TypeError):
        raise Refused("the operator inbox is unreadable") from None


def _send(m, text):
    out = _operator(m, ["mesh", "send", m["cell"], "--kind", "fyi", "--thread", "new", "--content", text])
    hit = re.search(rf"^sent id=([0-9]+) .* thread=({UUID_RE})$", out, re.M)
    if not hit:
        raise Refused("the operator DM was not confirmed")
    return {"id": int(hit.group(1)), "thread": hit.group(2), "at": _clock()}


def _authored(row, c):
    """FAIL text, or None when the row was authenticated as the cell."""
    if row.get("from_node") != c:
        return "from_node"
    if row.get("credential_author") != c:
        return "credential_author"
    if row.get("trusted_author_column") != "credential_author":
        return "claimed or shared author"
    return None


def _p8(ctx, ph):
    m, j, obs, c = ctx["m"], ctx["j"], ph["observed"], ctx["m"]["cell"]
    if "n1" not in obs:   # journalled before the first print, so every reprint is identical
        obs.update(n1=secrets.token_hex(4), n2=secrets.token_hex(4), n3=secrets.token_hex(4))
        _save(ctx)
    if "c1_in" not in obs:
        obs["c1_in"] = _send(m, f"identity-canary-in {obs['n2']} (no action)")
        _save(ctx)
    cin = obs["c1_in"]
    block = _block_c1(m, obs["n1"], cin["id"])
    res = _result(m, "P8-c1")
    if res is None:
        return ("stop", "printed", block, "HOLD canary: C1 run the CELL block above, then rerun")
    if not obs.get("c1"):
        out_id = _field(res, "sent", "[0-9]+")
        if f"manifest: {ctx['sha']}" not in res or _field(res, "received", "[0-9a-f]{8}") != obs["n2"] or not out_id:
            return ("stop", "held", block, "FAIL canary: C1 did not receive and reply under this manifest")
        row = _inbox(m).get(int(out_id))
        if row is None:
            return ("stop", "held", block, "HOLD canary: C1 reply not visible in the operator inbox yet")
        why = _authored(row, c)
        if why:
            return ("stop", "held", block, f"FAIL canary: C1 {why}")
        if not (row.get("reply_to") == cin["id"] or (row.get("reply_to") is None and row.get("thread_id") == cin["thread"])):
            return ("stop", "held", block, "FAIL canary: C1 reply_to is not the canary-in id")
        try:
            fresh = _when(row.get("created_at")) > _when(_phase(j, "P5")["at"])
        except (TypeError, ValueError):
            fresh = False
        if not fresh:
            return ("stop", "held", block, "FAIL canary: C1 reply created before the rotate")
        if f"identity-canary-out {obs['n1']}" not in str(row.get("content")):
            return ("stop", "held", block, "FAIL canary: C1 reply lacks its nonce")
        obs["c1"] = "pass"
        _save(ctx)
    if "c2" not in obs:
        obs["c2"] = dict(_send(m, f"identity-wake {obs['n3']}: reply with swarph_dm_reply containing {obs['n3']}"), attempt=1)
        _save(ctx)
        return ("stop", "held", None, "HOLD canary: C2 wake sent; rerun after the session replies (15 min)")
    c2 = obs["c2"]
    for row in sorted(_inbox(m).values(), key=lambda r: r["id"]):
        if (row.get("from_node") == c and obs["n3"] in str(row.get("content"))
                and (row.get("reply_to") == c2["id"] or row.get("thread_id") == c2["thread"])):
            why = _authored(row, c)
            if why:
                return ("stop", "held", None, f"FAIL canary: C2 {why}")
            return ("done", "passed", obs)
    if _clock() - c2["at"] < WAKE_TIMEOUT_S:
        return ("stop", "held", None, "HOLD canary: C2 waiting for the session's reply")
    if c2["attempt"] == 1:
        obs["c2"] = dict(_send(m, f"identity-wake {obs['n3']}: reply with swarph_dm_reply containing {obs['n3']}"), attempt=2)
        _save(ctx)
        return ("stop", "held", None, "HOLD canary: C2 timeout; one retry sent")
    return ("stop", "held", None, "HOLD canary: C2 timeout after the retry (never PASS)")


def _p9(ctx, ph):
    m, j, c = ctx["m"], ctx["j"], ctx["m"]["cell"]
    gate = (_phase(j, "P5")["state"] in DONE and _phase(j, "P7")["state"] == "passed"
            and _phase(j, "P8")["state"] == "passed"
            and all(_phase(j, p).get("manifest_sha256") == ctx["sha"] for p in ("P5", "P7", "P8")))
    if not gate:
        return ("stop", "held", None, "HOLD retire: P5, P7 and P8 have not all passed under this manifest")
    if _run([_tmux(), "has-session", "-t", f"={c}"]).returncode != 1:
        return ("stop", "held", None, f"HOLD retire: ubuntu session ={c} still running")
    old = _p(m["old_token_path"])
    if m["custody"] == "own_token" and os.path.lexists(old):
        st = os.lstat(old)   # never opened: named, lstat'd, unlinked
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return ("stop", "held", None, f"HOLD retire: {m['old_token_path']} could not be removed")
        try:
            os.unlink(old)
        except OSError:
            return ("stop", "held", None, f"HOLD retire: {m['old_token_path']} could not be removed")
    return ("done", "passed", {"retired": m["custody"] == "own_token"})


STEPS = {"P0": _p0, "P1": _p1, "P2": _p2, "P3": _p3, "P4": _p4, "P5": _p5,
         "P6": _p6, "P7": _p7, "P8": _p8, "P9": _p9}
PROBES = {"P1": lambda ctx: None if _phase(ctx["j"], "P3")["state"] in DONE else _quiesce(ctx),
          "P2": lambda ctx: _runtime_probe(ctx["m"]),
          "P3": lambda ctx: ", ".join(_moved_probe(ctx["m"])) or None,
          "P6": lambda ctx: _pin_probe(ctx["m"])}


# ---- journal ----------------------------------------------------------------------------

def _journal_dir(cell):
    from swarph_cli.cell import _state_root
    return _state_root() / "swarph" / "provision" / cell


def _phase(j, pid):
    return next(p for p in j["phases"] if p["id"] == pid)


def _save(ctx):
    from swarph_cli.cell import _atomic_write_text   # mkstemp 0600, fsync, replace
    _atomic_write_text(ctx["jdir"] / "journal.json", json.dumps(ctx["j"], indent=1, sort_keys=True) + "\n")


def _load(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise Refused(f"journal {path} is unreadable") from None


def _advance(m, jdir):
    sha = m["_sha"]
    j = _load(jdir / "journal.json")
    if j is None:
        j = {"version": 1, "cell": m["cell"], "provider": m["provider"], "os_user": m["os_user"],
             "manifest": {k: v for k, v in m.items() if k != "_sha"}, "manifest_sha256": sha,
             "phases": [{"id": pid, "state": "planned", "at": None, "block_sha256": None, "observed": {}}
                        for pid, _, _ in PHASES],
             "point_of_no_return": False, "held": None, "complete": False}
    elif j.get("manifest_sha256") != sha:
        old = j.get("manifest") or {}
        fields = sorted(k for k in set(old) | set(m) if k != "_sha" and old.get(k) != m.get(k))
        raise Refused(f"manifest changed since P0 (field {', '.join(fields) or 'unknown'})")
    ctx = {"m": m, "j": j, "jdir": jdir, "sha": sha}
    if j["complete"]:
        print(f"{m['cell']}: complete; nothing changed")
        return 0
    for ph in j["phases"]:
        probe = PROBES.get(ph["id"])
        bad = probe(ctx) if ph["state"] in DONE and probe else None
        if ph["state"] in DONE and not bad:
            continue
        out = ("stop", "held", None, f"HOLD drift {ph['id']}: {bad}") if bad else STEPS[ph["id"]](ctx, ph)
        if out[0] == "done":
            ph.update(state=out[1], at=_now(), observed=out[2], manifest_sha256=sha)
            j["held"] = None
            _save(ctx)
            print(f"{ph['id']} {NAMES[ph['id']]}: {out[1]}")
            continue
        _, state, block, line = out
        if block:
            ph["block_sha256"] = hashlib.sha256(block.encode()).hexdigest()
            print(f"== {ph['id']} {NAMES[ph['id']]} [{dict((p, k) for p, _, k in PHASES)[ph['id']]}] "
                  f"block sha256 {ph['block_sha256'][:8]}\n{block}")
        if j["point_of_no_return"]:
            line = f"{line}; {ROLL_FORWARD}"
        ph.update(state=state, at=_now())
        j["held"] = {"phase": ph["id"], "line": line}
        _save(ctx)
        print(line)
        break  # strict order: no later phase runs while an earlier one is unfinished
    else:
        j["complete"] = True
        _save(ctx)
        print(f"{m['cell']}: complete")
        return 0
    return 3


def _print_plan(m):
    jdir = _journal_dir(m["cell"])
    previous = "<previous-uuid>"
    blocks = {
        "P2": [_block_p2(m)], "P3": [_block_p3(m, jdir / "rows.json")] if m["provider"] == "codex" else [],
        "P4": [_block_p4(m)],
        "P5": [_block_verify(m), _block_b2(m), _block_rotate(m, jdir)] if m["custody"] == "own_token" else [],
        "P6": [_block_p6(m, None, None)] + ([_block_p6(m, "<session-uuid>", previous)] if m["provider"] == "codex" else []),
        "P7": [_block_p7(m)], "P8": [_block_c1(m, "<N1>", "<in-id>")]}
    print(f"dry run for {m['cell']} ({m['provider']}): manifest sha256 {m['_sha']}; nothing is written")
    if m["uid_move"] and m["uid_move"]["pin40"] == "<PIN40>":
        print("dry run: --uid-move-pin not given; a real run refuses at P0 without it")
    for pid, name, kind in PHASES:
        print(f"== {pid} {name} [{kind}]")
        for b in blocks.get(pid, []):
            print(b)
        print(f"-- post-check: {PLAN[pid][0]}\n-- hold: {PLAN[pid][1]}")
    return 0


# ---- the CELL side: config and canary, run as the cell by the commander's runuser --------

def _cell_ctx(a):
    if not NAME_RE.fullmatch(a.cell) or a.cell in RESERVED:
        raise Refused("invalid cell name")
    user = a.cell if a.provider == "codex" else f"cell-{a.cell}"
    ent = _passwd(user)
    if ent is None or ent["uid"] != os.geteuid():
        raise Refused(f"must run as {user} (euid == uid({user}))")
    from swarph_cli.gateway_default import GatewayNotConfigured, env_gateway
    try:
        url = env_gateway()
    except GatewayNotConfigured:
        raise Refused("MESH_GATEWAY_URL is not set") from None
    home = Path.home()
    sock = f"/run/swarph-proxy/{a.cell}.sock"
    swarph = OPT_SWARPH if a.provider == "codex" else str(home / ".local/bin/swarph")
    return {"cell": a.cell, "provider": a.provider, "home": home, "url": url, "sock": sock, "swarph": swarph}


def _toml(text):
    try:
        import tomllib
    except ModuleNotFoundError:   # py3.10: the tomli fallback pyproject declares
        import tomli as tomllib
    return tomllib.loads(text)


def _dig(doc, keys):
    for k in keys:
        if not isinstance(doc, dict) or k not in doc:
            return None
        doc = doc[k]
    return doc


def _read_own(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, encoding="utf-8") as fh:
        return fh.read()


def _write_new(path, text, mode=0o600):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)


def _codex_template(c):
    ws = str(c["home"] / c["cell"])
    q = json.dumps   # a TOML basic string, for these ASCII values
    return (f'approval_policy = "never"\n[projects.{q(ws)}]\ntrust_level = "trusted"\n\n'
            f'[mcp_servers.swarph]\ncommand = {q(OPT_SWARPH)}\nargs = ["mcp-server"]\n'
            f'[mcp_servers.swarph.env]\nSWARPH_SELF = {q(c["cell"])}\nMESH_GATEWAY_URL = {q(c["url"])}\n')


def _stanza(c):
    """(argv, env) of the swarph MCP server, read back from the provider's own checker."""
    if c["provider"] == "codex":
        r = _run([shutil.which("codex") or "codex", "mcp", "get", "swarph", "--json"])
        try:
            d = json.loads(r.stdout)
            s = d.get("transport", d)
            argv, env = [s["command"], *s["args"]], dict(s.get("env") or {})
        except (ValueError, KeyError, TypeError, AttributeError):
            raise Refused("checker: codex mcp get swarph --json gave no usable stanza") from None
        if r.returncode != 0 or argv != [OPT_SWARPH, "mcp-server"] or env.get("SWARPH_SELF") != c["cell"] \
                or env.get("MESH_GATEWAY_URL") != c["url"]:
            raise Refused("checker: stanza drift (command, args or env)")
        return argv, env
    r = _run([os.environ.get("OC_BIN") or shutil.which("opencode") or "opencode", "debug", "config"])
    try:
        s = json.loads(r.stdout)["mcp"]["swarph"]
        argv, env = list(s["command"]), dict(s["environment"])
    except (ValueError, KeyError, TypeError):
        raise Refused("checker: opencode debug config gave no swarph entry") from None
    if r.returncode != 0 or not env.get("SWARPH_PROXY_SOCKET") or argv != [c["swarph"], "mcp-server"]:
        raise Refused("checker: stanza drift (command or proxy socket)")
    return argv, env


@contextlib.contextmanager
def _mcp(argv, env, timeout=60):
    """A stdio MCP client session over exactly the provider's command and environment."""
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            env={"HOME": os.environ.get("HOME", ""), "PATH": os.environ.get("PATH", ""), **env},
                            text=True, encoding="utf-8", errors="replace")
    timer = threading.Timer(timeout, proc.kill)
    timer.start()
    seq = iter(range(1, 1000))

    def call(method, params):
        i = next(seq)
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n")
        proc.stdin.flush()
        for line in proc.stdout:
            msg = json.loads(line)
            if msg.get("id") == i:
                if "error" in msg:
                    raise Refused(f"mcp: {method} refused")
                return msg["result"]
        raise Refused(f"mcp: server closed during {method}")
    try:
        call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                            "clientInfo": {"name": "swarph-identity", "version": "1"}})
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc.stdin.flush()
        yield call
    except (OSError, ValueError):
        raise Refused("mcp: the server did not answer over stdio") from None
    finally:
        timer.cancel()
        proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def _tool(call, name, arguments):
    res = call("tools/call", {"name": name, "arguments": arguments})
    try:
        assert not res.get("isError")
        return json.loads(res["content"][0]["text"])
    except (AssertionError, ValueError, KeyError, IndexError, TypeError):
        raise Refused(f"mcp: {name} failed") from None


def _note(c):
    path = c["home"] / c["cell"] / "AGENTS.md" if c["provider"] == "codex" else c["home"] / ".config/opencode/AGENTS.md"
    if os.path.islink(path):
        raise Refused(f"note: {path} is a symlink; fix it by hand first")
    if c["provider"] == "opencode" and not path.exists() and (c["home"] / ".claude/CLAUDE.md").exists():
        raise Refused(f"note: {c['home']}/.claude/CLAUDE.md exists and {path} does not; opencode reads only one")
    return path


def _note_text(c):
    how = (f"Your gateway credential stays behind the proxy at {c['sock']}; never place a token."
           if c["provider"] == "opencode" else
           f"Your mesh token is {c['home']}/.config/swarph/{c['cell']}.peer_token, readable only by you.")
    return (f"<!-- swarph identity note (card #2007); keep this block -->\n"
            f"## You run as your own user, {c['cell']}\n\n"
            f"- {how}\n- Never read /home/ubuntu or another cell's files; ask your operator cell by DM instead.\n"
            f"- DMs: swarph_dm_unread, swarph_dm_thread, swarph_dm_reply, swarph_dm_send.\n{NOTE_END}\n")


def _install_note(c, path):
    if path.exists() and any(end in _read_own(path) for end in (NOTE_END, PROXY_NOTE_END)):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(("\n" if fh.tell() else "") + _note_text(c))


def _config(a):
    c = _cell_ctx(a)
    note = _note(c)
    print(f"manifest: {a.manifest_sha}")
    if c["provider"] == "codex":
        cfg = c["home"] / ".codex" / "config.toml"
        ws = str(c["home"] / c["cell"])
        env = ("mcp_servers", "swarph", "env")
        desired = [("approval_policy", ("approval_policy",), "never"),
                   (f"projects.{ws}.trust_level", ("projects", ws, "trust_level"), "trusted"),
                   ("mcp_servers.swarph.command", ("mcp_servers", "swarph", "command"), OPT_SWARPH),
                   ("mcp_servers.swarph.args", ("mcp_servers", "swarph", "args"), ["mcp-server"])]
        # a dict, not a tuple: test_402 keeps identity variable names out of tuple literals
        desired += [(".".join((*env, k)), (*env, k), v)
                    for k, v in {"SWARPH_SELF": c["cell"], "MESH_GATEWAY_URL": c["url"]}.items()]
        created = not os.path.lexists(cfg)
        if created:
            cfg.parent.mkdir(mode=0o700, exist_ok=True)
            _write_new(cfg, _codex_template(c))
        else:
            try:
                doc = _toml(_read_own(cfg))
            except (OSError, ValueError):
                raise Refused(f"config: {cfg} is not a readable TOML file") from None
            bad = [(label, got) for label, keys, want in desired if (got := _dig(doc, keys)) != want]
            if bad:
                raise Refused(f"config: {cfg} keys differ: {', '.join(label for label, _ in bad)}")
        restore = (lambda: cfg.unlink()) if created else (lambda: None)
        restored = "created file removed" if created else "existing file unchanged"
    else:
        cfg = c["home"] / ".config/opencode/opencode.json"
        if os.path.islink(cfg) or not cfg.is_file():
            raise Refused(f"config: no regular file {cfg}")
        cur = _read_own(cfg)
        try:
            doc = json.loads(cur)
            assert isinstance(doc, dict)
        except (ValueError, AssertionError):
            raise Refused(f"config: {cfg} is not plain JSON; fix it by hand first") from None
        bak = Path(f"{cfg}.bak-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{os.getpid()}")
        if os.path.lexists(bak):
            raise Refused(f"config: backup {bak} already exists")
        _write_new(bak, cur)
        print(f"backup: {bak}")
        doc.setdefault("mcp", {})["swarph"] = {
            "type": "local", "command": [c["swarph"], "mcp-server"],
            "environment": {"SWARPH_PROXY_SOCKET": c["sock"], "SWARPH_SELF": c["cell"]}, "enabled": True}
        from swarph_cli.cell import _atomic_write_text
        _atomic_write_text(cfg, json.dumps(doc, indent=2) + "\n")
        restore = lambda: _atomic_write_text(cfg, cur)  # noqa: E731
        restored = f"backup {bak} restored"
    try:
        argv, env = _stanza(c)
        print("config ok")
        if c["provider"] == "codex":
            with _mcp(argv, env) as call:
                tools = {t.get("name") for t in call("tools/list", {}).get("tools", [])}
            if "swarph_dm_send" not in tools:
                raise Refused("mcp gate: tools/list lacks swarph_dm_send")
        else:
            r = _run([os.environ.get("OC_BIN") or shutil.which("opencode") or "opencode", "mcp", "list"], timeout=60)
            listing = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", r.stdout)
            if r.returncode != 0 or not re.search(r"^[^A-Za-z0-9]*✓\s+swarph\s+connected\s*$", listing, re.M):
                raise Refused("mcp gate: swarph is not listed as connected")
        print("mcp listed")
    except Refused as exc:
        restore()
        raise Refused(f"{exc}; {restored}; host not restarted") from None
    _install_note(c, note)
    print("note present")
    return 0


def _canary(a):
    c = _cell_ctx(a)
    if not re.fullmatch(r"[0-9a-f]{8}", a.nonce):
        raise Refused("invalid nonce")
    argv, env = _stanza(c)
    with _mcp(argv, env) as call:
        thread = _tool(call, "swarph_dm_thread", {"message_id": a.in_id})
        got = None
        for msg in thread.get("messages") or []:
            hit = re.fullmatch(r"identity-canary-in ([0-9a-f]{8}) \(no action\)", str(msg.get("content")))
            if msg.get("id") == a.in_id and hit:
                got = hit.group(1)
        if got is None:
            raise Refused("canary: the canary-in DM was not received")
        sent = _tool(call, "swarph_dm_reply", {"message_id": a.in_id, "text": f"identity-canary-out {a.nonce}",
                                               "kind": "answer"})
    if not isinstance(sent.get("id"), int):
        raise Refused("canary: the reply was not sent")
    print(f"manifest: {a.manifest_sha}\nreceived: {got}\nsent: {sent['id']}")
    return 0


def _status(a):
    if not NAME_RE.fullmatch(a.cell):
        raise Refused("invalid cell name")
    j = _load(_journal_dir(a.cell) / "journal.json")
    if j is None:
        print(f"{a.cell}: no journal")
        return 1
    if j.get("complete"):
        print(f"{a.cell}: complete")
        return 0
    held = j.get("held")
    if not held:
        print(f"{a.cell}: in progress; nothing held")
        return 0
    ph = _phase(j, held["phase"])
    kind = dict((p, k) for p, _, k in PHASES)[ph["id"]]
    nxt = f"; next: {kind} block {ph['block_sha256'][:8]}" if ph.get("block_sha256") else ""
    print(f"{a.cell}: HELD at {ph['id']} ({NAMES[ph['id']]}): {held['line']}{nxt}")
    return 3


def _parser():
    p = _Parser(prog="swarph cell identity", allow_abbrev=False)
    sub = p.add_subparsers(dest="verb", required=True)
    pv = sub.add_parser("provision", allow_abbrev=False)
    pv.add_argument("cell")
    pv.add_argument("--provider", choices=("codex", "opencode"), required=True)
    pv.add_argument("--os-user", required=True)
    pv.add_argument("--dry-run", action="store_true")
    pv.add_argument("--operator-peer", default=None, help="default: the declared SWARPH_SELF")
    pv.add_argument("--uid-move-pin", default=None)
    st = sub.add_parser("status", allow_abbrev=False)
    st.add_argument("cell")
    for verb in ("config", "canary"):
        cp = sub.add_parser(verb, allow_abbrev=False)
        cp.add_argument("cell")
        cp.add_argument("--provider", choices=("codex", "opencode"), required=True)
        cp.add_argument("--manifest-sha", required=True)
        if verb == "canary":
            cp.add_argument("--nonce", required=True)
            cp.add_argument("--in-id", type=int, required=True)
    return p


def run(argv):
    try:
        if os.name != "posix":
            raise Refused("POSIX only")
        if os.geteuid() == 0:
            raise Refused("refused as root (euid 0): run as the unprivileged operator or the cell")
        if "MESH_GATEWAY_TOKEN" in os.environ:
            raise Refused("MESH_GATEWAY_TOKEN refused: no credential travels in the environment")
        a = _parser().parse_args(argv)
        if a.verb == "status":
            return _status(a)
        if a.verb in ("config", "canary"):
            if not re.fullmatch(r"[0-9a-f]{64}", a.manifest_sha):
                raise Refused("invalid --manifest-sha")
            return _config(a) if a.verb == "config" else _canary(a)
        m = _plan(a)
        m["_sha"] = _sha(m)
        if a.dry_run:
            return _print_plan(m)
        jdir = _journal_dir(m["cell"])
        jdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(jdir, 0o700)
        lock = jdir / "journal.lock"
        try:
            fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pid = (lock.read_text(encoding="ascii", errors="replace").strip() or "?")[:12]
            print(f"HOLD lock: remove {lock} after confirming pid {pid} is gone")
            return 3
        try:
            os.write(fd, f"{os.getpid()}\n".encode())
            os.close(fd)
            return _advance(m, jdir)
        finally:
            lock.unlink(missing_ok=True)
    except Refused as exc:
        print(f"REFUSE {exc}; nothing changed" if not str(exc).startswith(("config", "checker", "mcp", "note"))
              else f"FAIL {exc}", file=sys.stderr)
    except Exception:
        print("swarph cell identity: unexpected failure; nothing further was done", file=sys.stderr)
    return 2
