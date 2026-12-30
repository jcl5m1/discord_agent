#!/usr/bin/env python3
"""Passkey sudo (#2674, #2650): install or update the helper on every available Linux or macOS host, with one command.

    bash scripts/passkey-sudo/deploy-all.sh [--dry-run] [--enroll FINGERPRINT] [HOST ...]

Run it as the agent user (not with sudo) on the machine of the dashboard. It probes each host over ssh
(BatchMode, read-only: uname, hostname and the helper's "info" answer). Default hosts: the fixed Host names of
~/.ssh/config and TAILNET_HOSTS. It skips a host that does not answer, a host that runs neither Linux nor macOS, a second
name of a machine that it saw already, and a host whose helper runs the current version (the SHA-256 of
harness/passkey_sudo.py) with your passkey enrolled. For each other host it runs install.sh (this machine:
`sudo bash install.sh`) or deploy.sh (another host). sudo asks for the password of each such machine once;
install.sh shows the passkey fingerprint and asks y/N. --dry-run: only the probe and the plan.
A Mac whose ssh user is not an admin cannot use sudo over ssh: deploy.sh copies the files, prints the command to
run on the Mac from an admin account, and exits with code 3 (MANUAL).
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

TAILNET_HOSTS = ["msi-gt72s", "gx10-645d", "zbox", "acerhelios300", "arcade-rtx5070"]
CLIENT = "/usr/local/bin/passkey-sudo-client"
HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
FP_RE = re.compile(r"[0-9a-f]{4}(?:-[0-9a-f]{4}){3}")
PROBE = ("uname -s; hostname -s 2>/dev/null || hostname; "
         f"if [ -x {CLIENT} ]; then echo '{{\"op\":\"info\"}}' | {CLIENT}; else echo NO-HELPER; fi")
PROBE_TIMEOUT = 30
SYSTEMS = {"Linux", "Darwin"}  # Darwin: macOS (install-macos.sh, #2650)
MANUAL = 3  # deploy.sh: the files are there; the user runs install.sh on the Mac from an admin account


def ssh_config_hosts(text: str) -> list[str]:
    """The fixed names of the Host lines (no pattern such as *, ? or !)."""
    names = []
    for line in text.splitlines():
        m = re.match(r"\s*host(?:\s*=\s*|\s+)(.*)", line, re.IGNORECASE)
        if m:
            names += [p for p in m.group(1).split() if HOST_RE.fullmatch(p)]
    return names


def default_hosts(ssh_config: Path) -> list[str]:
    try:
        names = ssh_config_hosts(ssh_config.read_text(errors="replace"))
    except OSError:
        names = []
    out = []
    for name in names + TAILNET_HOSTS:
        if name.lower() not in {n.lower() for n in out}:
            out.append(name)
    return out


def fingerprint(spki: bytes) -> str:
    h = hashlib.sha256(spki).hexdigest()[:16]
    return "-".join(h[i:i + 4] for i in range(0, 16, 4))


def key_fingerprints(path: Path) -> list[str]:
    """The fingerprints of the passkeys in the dashboard's key file (public keys)."""
    try:
        entries = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    out = []
    for e in entries if isinstance(entries, list) else []:
        spki = e.get("spki") if isinstance(e, dict) else None
        if isinstance(spki, str):
            try:
                out.append(fingerprint(base64.urlsafe_b64decode(spki + "=" * (-len(spki) % 4))))
            except ValueError:
                pass
    return out


def parse_probe(returncode: int | None, stdout: str) -> dict:
    """{"state": "unreachable" | "unsupported" | "ok", "os", "hostname", "info"} of one probe."""
    lines = stdout.strip().splitlines()
    if returncode is None or (returncode == 255 and not lines):
        return {"state": "unreachable"}
    if not lines or lines[0].strip() not in SYSTEMS:
        return {"state": "unsupported", "os": lines[0].strip()[:40] if lines else "?"}
    info = None
    if len(lines) > 2 and lines[2].strip() != "NO-HELPER":
        try:
            info = json.loads(lines[-1])
        except ValueError:
            info = {"ok": False}
    return {"state": "ok", "os": lines[0].strip(), "hostname": lines[1].strip() if len(lines) > 1 else "", "info": info}


def helper_status(info: dict | None, version: str, wanted: set[str]) -> tuple[bool, str]:
    """(up to date, why not) of a helper's info answer."""
    if info is None:
        return False, "no helper"
    if not info.get("ok"):
        return False, "the helper does not run"
    if info.get("version") != version:
        return False, "an older helper version"
    enrolled = {c.get("fingerprint") for c in info.get("credentials") or [] if isinstance(c, dict)}
    if wanted and not enrolled & wanted:
        return False, "your passkey is not enrolled"
    if not enrolled:
        return False, "no passkey is enrolled"
    return True, "up to date"


def probe(host: str, run=subprocess.run) -> dict:
    try:
        r = run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "--", host, PROBE],
                capture_output=True, text=True, timeout=PROBE_TIMEOUT, stdin=subprocess.DEVNULL)
        return parse_probe(r.returncode, r.stdout)
    except (OSError, subprocess.SubprocessError):
        return parse_probe(None, "")


def local_info(run=subprocess.run) -> dict | None:
    if not os.access(CLIENT, os.X_OK):
        return None
    try:
        r = run([CLIENT], input='{"op":"info"}', capture_output=True, text=True, timeout=PROBE_TIMEOUT)
        return json.loads(r.stdout.strip().splitlines()[-1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return {"ok": False}


def plan(hosts: list[str], local_name: str, version: str, wanted: set[str], local: dict | None,
         probes: dict[str, dict]) -> list[dict]:
    """One row per host: {"host", "action": "install" | "skip", "why"}. The first row is this machine."""
    ok, why = helper_status(local, version, wanted)
    rows = [{"host": "local", "name": local_name, "action": "skip" if ok else "install", "why": why}]
    seen = {local_name.lower(): "this machine"}
    for host in hosts:
        p = probes.get(host) or {"state": "unreachable"}
        if p["state"] == "unreachable":
            rows.append({"host": host, "action": "skip", "why": "no answer over ssh (BatchMode)"})
            continue
        if p["state"] == "unsupported":
            rows.append({"host": host, "action": "skip", "why": f"not Linux or macOS ({p.get('os') or '?'})"})
            continue
        name = (p.get("hostname") or host).lower()
        if name in seen:
            rows.append({"host": host, "action": "skip", "why": f"the same machine as {seen[name]}"})
            continue
        seen[name] = host
        ok, why = helper_status(p.get("info"), version, wanted)
        rows.append({"host": host, "name": p.get("hostname"), "action": "skip" if ok else "install", "why": why})
    return rows


def main(argv: list[str] | None = None, run=subprocess.run) -> int:
    parser = argparse.ArgumentParser(prog="deploy-all.sh", description=__doc__.split("\n\n")[1])
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true", help="probe and show the plan; install nothing")
    parser.add_argument("--enroll", help="the fingerprint of the passkey to enroll (default: the one of this machine)")
    parser.add_argument("hosts", nargs="*", help="ssh host names (default: ~/.ssh/config and the tailnet hosts)")
    args = parser.parse_args(argv)
    if os.geteuid() == 0:
        print("Run this as the agent user, not with sudo. It asks for sudo on each machine.", file=sys.stderr)
        return 1
    if args.enroll and not FP_RE.fullmatch(args.enroll):
        print(f"bad fingerprint: {args.enroll}", file=sys.stderr)
        return 2
    bad = [h for h in args.hosts if not HOST_RE.fullmatch(h)]
    if bad:
        print(f"bad host name: {bad[0]}", file=sys.stderr)
        return 2
    here = args.repo / "scripts" / "passkey-sudo"
    helper = args.repo / "harness" / "passkey_sudo.py"
    version = hashlib.sha256(helper.read_bytes()).hexdigest()
    keys = Path(os.environ.get("PASSKEY_SUDO_KEYS") or Path.home() / ".local/state/passkey-sudo/keys.json")
    in_file = key_fingerprints(keys)
    if not in_file:
        print(f"No passkey in {keys}: enroll one in the dashboard first (Terminal, More, Passkey).", file=sys.stderr)
        return 1
    local = local_info(run)
    local_enrolled = {c.get("fingerprint") for c in (local or {}).get("credentials") or [] if isinstance(c, dict)}
    wanted = {args.enroll} if args.enroll else (local_enrolled & set(in_file)) or set(in_file)
    hosts = args.hosts or default_hosts(Path.home() / ".ssh" / "config")
    local_name = socket.gethostname().split(".")[0]
    print(f"Probing {len(hosts)} host(s) over ssh: {', '.join(hosts)} ...", flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        probes = dict(zip(hosts, pool.map(lambda h: probe(h, run), hosts)))
    rows = plan(hosts, local_name, version, wanted, local, probes)
    print(f"\nHelper version {version[:12]}. Passkey: {', '.join(sorted(wanted))}.")
    for r in rows:
        label = f"{local_name} (this machine)" if r["host"] == "local" else r["host"]
        print(f"  {'INSTALL' if r['action'] == 'install' else 'skip   '}  {label:<28} {r['why']}")
    todo = [r for r in rows if r["action"] == "install"]
    if args.dry_run or not todo:
        print("\nNothing to install." if not todo else "\nDry run: nothing installed.")
        return 0
    fp = sorted(wanted)[0] if len(wanted) == 1 else ""
    print(f"\n{len(todo)} host(s) to install. sudo asks for the password of each one; install.sh asks y/N for the passkey.")
    failed, manual = [], []
    for r in todo:
        name = local_name if r["host"] == "local" else r["host"]
        print(f"\n=== {name} ===", flush=True)
        if r["host"] == "local":
            cmd = ["sudo", "bash", str(here / "install.sh")] + (["--enroll", fp] if fp else [])
        else:
            cmd = ["bash", str(here / "deploy.sh"), r["host"]] + ([fp] if fp else [])
        code = run(cmd).returncode
        if code == MANUAL and r["host"] != "local":
            manual.append(r["host"])
        elif code != 0:
            failed.append(name)
    print("\nCheck after the install:")
    local = local_info(run)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        names = [r["host"] for r in todo if r["host"] != "local"]
        after = dict(zip(names, pool.map(lambda h: probe(h, run), names)))
    for r in todo:
        info = local if r["host"] == "local" else (after.get(r["host"]) or {}).get("info")
        ok, why = helper_status(info, version, wanted)
        if not ok and r["host"] in manual:
            print(f"  MANUAL  {r['host']:<26} {why}: run the printed install command on that Mac")
            continue
        print(f"  {'ok  ' if ok else 'FAIL'}  {local_name if r['host'] == 'local' else r['host']:<28} {why}")
        if not ok and r["host"] not in failed:
            failed.append(r["host"])
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
