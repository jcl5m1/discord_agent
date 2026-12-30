"""Worklog disaster recovery (#2608): keep the worklog safe when the worklog server machine is lost.

Three parts (README "Worklog disaster recovery"):
  1. Litestream (user binary ~/.local/bin/litestream, unit worklog-litestream.service) replicates
     data/worklog.db continuously to DR_HOST over SFTP (DR_HOST:~/worklog-dr/litestream), 7 days of history.
     Litestream sets the database to WAL mode and does the checkpoints; the app needs no change.
  2. `snapshot` (daily timer worklog-dr-snapshot.timer): a copy of the database with the SQLite backup API
     (never cp of a live database), data/instances.json, data/worklog_token(s) and .env, in one tar,
     compressed with zstd and encrypted with age to the public key in harness/wldr_recipient.txt. It goes to
     DR_HOST:~/worklog-dr/snapshots and to Google Drive (rclone remote GDOC_REMOTE, folder worklog-dr).
     Retention on each target: one a day for 30 days, one a week for 1 year.
  3. `verify` (daily timer worklog-dr-verify.timer): the restore test. For each target it takes the newest
     snapshot, decrypts it, runs PRAGMA integrity_check and counts the work items; it also restores the
     Litestream replica to a file under ~/ and checks it. It posts a Discord alert (as the health monitor)
     only when a snapshot is older than STALE_H, a restore fails or a check fails. No message on success.

The private age key is AGE_KEY (600). Copies: DR_HOST:~/.config/worklog-dr/age.key and offline (the user).

    python -m harness.wldr snapshot [--no-upload]
    python -m harness.wldr verify [--no-alert]
    python -m harness.wldr status
    python -m harness.wldr install [--enable]     write the litestream config and the systemd user units
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
from pathlib import Path

from . import config

HOME = Path.home()
DB = config.DATA_DIR / "worklog.db"
FILES = [  # (path, name in the tar); a missing optional file is skipped
    (config.DATA_DIR / "instances.json", "data/instances.json"),
    (config.DATA_DIR / "worklog_token", "data/worklog_token"),
    (config.DATA_DIR / "worklog_token_nonraw", "data/worklog_token_nonraw"),
    (config.BASE_DIR / ".env", ".env"),
]
REQUIRED = {"worklog.db", "data/instances.json", "data/worklog_token", ".env"}
RECIPIENT_FILE = Path(__file__).with_name("wldr_recipient.txt")
AGE_KEY = Path(os.environ.get("WLDR_AGE_KEY", str(HOME / ".config/worklog-dr/age.key")))
DR_HOST = os.environ.get("WLDR_HOST", "zbox")  # an ~/.ssh/config name
SNAP_DIR = "worklog-dr/snapshots"  # under the home folder on DR_HOST
LS_DIR = "worklog-dr/litestream"
DRIVE = f"{config.GDOC_REMOTE}:worklog-dr"
WORK = HOME / ".cache/worklog-dr"  # scratch (700); never /tmp
STATE = config.DATA_DIR / "wldr_state.json"
LS_BIN = HOME / ".local/bin/litestream"
LS_CONFIG = HOME / ".config/worklog-dr/litestream.yml"
STALE_H = 26.0
DAILY_DAYS = 30
WEEKLY_DAYS = 365
NAME_RE = re.compile(r"^worklog-(\d{8}T\d{6}Z)\.tar\.zst\.age$")
UNIT_DIR = HOME / ".config/systemd/user"
LS_UNIT, SNAP_UNIT, VERIFY_UNIT = "worklog-litestream.service", "worklog-dr-snapshot", "worklog-dr-verify"


def snap_name(t: float) -> str:
    return "worklog-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(t)) + ".tar.zst.age"


def snap_time(name: str) -> float | None:
    m = NAME_RE.match(name)
    if not m:
        return None
    return dt.datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc).timestamp()


def to_keep(names: list[str], now: float) -> set[str]:
    """Retention: the newest snapshot always; the newest of each UTC day for DAILY_DAYS; the newest of each
    ISO week for WEEKLY_DAYS. Names that are not snapshot names are kept (never deleted)."""
    timed = sorted(((snap_time(n), n) for n in names if snap_time(n) is not None), reverse=True)
    keep = {n for n in names if snap_time(n) is None}
    if timed:
        keep.add(timed[0][1])
    days: set = set()
    weeks: set = set()
    for t, n in timed:
        age_d = (now - t) / 86400
        d = dt.datetime.fromtimestamp(t, dt.timezone.utc)
        if age_d <= DAILY_DAYS and d.date() not in days:
            days.add(d.date())
            keep.add(n)
        week = d.isocalendar()[:2]
        if age_d <= WEEKLY_DAYS and week not in weeks:
            weeks.add(week)
            keep.add(n)
    return keep


# ------------------------------------------------------------------ targets
def _run(cmd: list[str], timeout: float = 600, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=True, **kw)


class SshTarget:
    def __init__(self, host: str = DR_HOST, folder: str = SNAP_DIR):
        self.host, self.folder, self.name = host, folder, f"{host}:~/{folder}"

    def _ssh(self, cmd: str, timeout: float = 120) -> str:
        return _run(["ssh", "-o", "BatchMode=yes", self.host, cmd], timeout=timeout).stdout

    def list(self) -> list[str]:
        out = self._ssh(f"mkdir -p -m 700 ~/{self.folder} && ls -1 ~/{self.folder}")
        return [n for n in out.split() if NAME_RE.match(n)]

    def put(self, path: Path, name: str) -> None:
        _run(["scp", "-q", "-o", "BatchMode=yes", str(path), f"{self.host}:{self.folder}/{name}.part"], timeout=1800)
        self._ssh(f"mv ~/{self.folder}/{name}.part ~/{self.folder}/{name}")

    def get(self, name: str, dest: Path) -> None:
        _run(["scp", "-q", "-o", "BatchMode=yes", f"{self.host}:{self.folder}/{name}", str(dest)], timeout=1800)

    def delete(self, names: list[str]) -> None:
        names = [n for n in names if NAME_RE.match(n)]
        if names:
            self._ssh("cd ~/" + self.folder + " && rm -f -- " + " ".join(names))


class DriveTarget:
    def __init__(self, remote: str = DRIVE):
        self.remote, self.name = remote, remote

    def list(self) -> list[str]:
        try:
            out = _run(["rclone", "lsf", "--files-only", self.remote], timeout=300).stdout
        except subprocess.CalledProcessError as e:
            if "directory not found" in (e.stderr or ""):
                return []
            raise
        return [n for n in out.split() if NAME_RE.match(n)]

    def put(self, path: Path, name: str) -> None:
        _run(["rclone", "copyto", str(path), f"{self.remote}/{name}"], timeout=1800)

    def get(self, name: str, dest: Path) -> None:
        _run(["rclone", "copyto", f"{self.remote}/{name}", str(dest)], timeout=1800)

    def delete(self, names: list[str]) -> None:
        for n in names:
            if NAME_RE.match(n):
                _run(["rclone", "deletefile", f"{self.remote}/{n}"], timeout=300)


def targets() -> list:
    return [SshTarget(), DriveTarget()]


# ------------------------------------------------------------------ snapshot
def _workdir(sub: str) -> Path:
    WORK.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(WORK, 0o700)
    d = WORK / sub
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(mode=0o700)
    return d


def backup_db(src: Path, dest: Path) -> dict:
    """A consistent copy with the SQLite online backup API, then quick_check; returns its facts."""
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
    d = sqlite3.connect(dest)
    try:
        s.backup(d)
    finally:
        s.close()
    try:
        d.execute("pragma journal_mode=delete")
        facts = db_facts(d)
    finally:
        d.close()
    if facts["check"] != "ok":
        raise RuntimeError(f"backup copy fails quick_check: {facts['check']}")
    return facts


def db_facts(c: sqlite3.Connection, full: bool = False) -> dict:
    check = c.execute("pragma integrity_check" if full else "pragma quick_check").fetchone()[0]
    events, last = c.execute("select count(*), coalesce(max(id), 0) from events").fetchone()
    items = c.execute("select count(*) from events where json_extract(json, '$.op') = 'add'").fetchone()[0]
    return {"check": check, "events": events, "last_id": last, "items": items}


def _pipe(cmd: list[str], data: bytes) -> bytes:
    r = subprocess.run(cmd, input=data, capture_output=True, timeout=900)
    if r.returncode:
        raise RuntimeError(f"{cmd[0]} rc {r.returncode}: {r.stderr.decode(errors='replace').strip()[-200:]}")
    return r.stdout


def recipient() -> str:
    return RECIPIENT_FILE.read_text().strip()


def make_snapshot(out: Path, db: Path | None = None, files: list | None = None, now: float | None = None,
                  recip: str | None = None) -> dict:
    """worklog.db (backup API) + files -> tar -> zstd -> age, written to out. Only the age output is
    left on disk; the plain copy of the database is removed."""
    now = time.time() if now is None else now
    db, files = db or DB, FILES if files is None else files
    work = _workdir("snap")
    try:
        copy = work / "worklog.db"
        facts = backup_db(db, copy)
        members = [(copy, "worklog.db")] + [(p, n) for p, n in files if p.exists()]
        missing = REQUIRED - {n for _, n in members}
        if missing:
            raise RuntimeError(f"missing files: {sorted(missing)}")
        manifest = {"time": now, "host": os.uname().nodename, "db": facts,
                    "files": {n: hashlib.sha256(p.read_bytes()).hexdigest() for p, n in members}}
        buf = io.BytesIO()  # in memory: the database is tens of MB
        with tarfile.open(fileobj=buf, mode="w") as tar:
            data = json.dumps(manifest, indent=1).encode()
            info = tarfile.TarInfo("MANIFEST.json")
            info.size, info.mtime, info.mode = len(data), int(now), 0o600
            tar.addfile(info, io.BytesIO(data))
            for p, n in members:
                tar.add(str(p), arcname=n, recursive=False)
        packed = _pipe(["zstd", "-q", "-19", "-T0", "-c"], buf.getvalue())
        out.write_bytes(_pipe(["age", "-r", recip or recipient()], packed))
        manifest["bytes"] = out.stat().st_size
        return manifest
    finally:
        shutil.rmtree(work, ignore_errors=True)


def open_snapshot(path: Path, dest: Path, key: Path | None = None) -> dict:
    """Decrypt and unpack a snapshot into dest; returns the manifest."""
    key = key or AGE_KEY
    plain = _pipe(["zstd", "-q", "-d", "-c"], _pipe(["age", "-d", "-i", str(key), str(path)], b""))
    with tarfile.open(fileobj=io.BytesIO(plain), mode="r") as tar:
        tar.extractall(dest, filter="data")
    return json.loads((dest / "MANIFEST.json").read_text())


def check_unpacked(dest: Path) -> dict:
    """The restore check of an unpacked snapshot: full integrity_check, work items, the other files."""
    missing = [n for n in REQUIRED if not (dest / n).exists()]
    if missing:
        raise RuntimeError(f"snapshot lacks {missing}")
    json.loads((dest / "data/instances.json").read_text())
    if not (dest / "data/worklog_token").read_text().strip():
        raise RuntimeError("snapshot has an empty worklog_token")
    c = sqlite3.connect(f"file:{dest / 'worklog.db'}?mode=ro", uri=True)
    try:
        facts = db_facts(c, full=True)
    finally:
        c.close()
    if facts["check"] != "ok":
        raise RuntimeError(f"integrity_check: {facts['check']}")
    if facts["items"] < 1:
        raise RuntimeError("no work items in the database")
    return facts


def prune(target, now: float) -> list[str]:
    names = target.list()
    gone = sorted(set(names) - to_keep(names, now))
    target.delete(gone)
    return gone


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(STATE)


def cmd_snapshot(upload: bool = True, tgts: list | None = None) -> int:
    now = time.time()
    name = snap_name(now)
    out_dir = _workdir("out")
    out = out_dir / name
    state = load_state()
    man = make_snapshot(out, now=now)
    print(f"{name}: {man['bytes']} bytes, {man['db']['items']} work items, {man['db']['events']} events")
    rc = 0
    if upload:
        for t in tgts if tgts is not None else targets():
            try:
                t.put(out, name)
                gone = prune(t, now)
                state.setdefault("targets", {})[t.name] = {"last": now, "name": name, "bytes": man["bytes"],
                                                            "pruned": len(gone)}
                print(f"  {t.name}: ok, pruned {len(gone)}")
            except Exception as e:  # one target down must not stop the other
                rc = 1
                state.setdefault("errors", {})[t.name] = {"time": now, "error": _err(e)}
                print(f"  {t.name}: FAILED {_err(e)}", file=sys.stderr)
        shutil.rmtree(out_dir, ignore_errors=True)
    else:
        print(f"  kept at {out}")
    state["snapshot"] = {"time": now, "name": name, "bytes": man["bytes"], "db": man["db"]}
    save_state(state)
    return rc


def _err(e: Exception) -> str:
    if isinstance(e, subprocess.CalledProcessError):
        return f"{e.cmd[0]} rc {e.returncode}: {(e.stderr or '').strip()[-300:]}"
    return f"{type(e).__name__}: {e}"[:300]


# ------------------------------------------------------------------ verify
def verify_target(t, now: float) -> str | None:
    """None when the newest snapshot on t is fresh and restores; else the problem."""
    names = sorted(t.list())
    if not names:
        return f"{t.name}: no snapshot"
    newest = names[-1]
    age_h = (now - snap_time(newest)) / 3600
    work = _workdir("verify")
    try:
        t.get(newest, work / newest)
        dest = work / "x"
        dest.mkdir()
        open_snapshot(work / newest, dest)
        facts = check_unpacked(dest)
    except Exception as e:
        return f"{t.name}: restore of {newest} fails: {_err(e)}"
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if age_h > STALE_H:
        return f"{t.name}: the newest snapshot {newest} is {age_h:.0f} h old (limit {STALE_H:.0f} h)"
    print(f"  {t.name}: {newest} ok ({age_h:.1f} h old, {facts['items']} work items)")
    return None


def live_last_id(db: Path) -> int:
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    try:
        return c.execute("select coalesce(max(id), 0) from events").fetchone()[0]
    finally:
        c.close()


def verify_litestream(db: Path | None = None, wait_s: float = 15) -> str | None:
    """Restore the Litestream replica to a file under ~/ and check it has every event that was in the live
    database wait_s before the restore."""
    if not LS_CONFIG.exists():
        return f"litestream: no config {LS_CONFIG}"
    db = db or DB
    before = live_last_id(db)
    time.sleep(wait_s)
    work = _workdir("lsverify")
    out = work / "worklog.db"
    try:
        _run([str(LS_BIN), "restore", "-config", str(LS_CONFIG), "-o", str(out), str(db)], timeout=1800)
        c = sqlite3.connect(f"file:{out}?mode=ro", uri=True)
        try:
            facts = db_facts(c, full=True)
        finally:
            c.close()
    except Exception as e:
        return f"litestream: restore fails: {_err(e)}"
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if facts["check"] != "ok":
        return f"litestream: integrity_check: {facts['check']}"
    if facts["last_id"] < before:
        return "litestream: the replica is behind the live database (is worklog-litestream.service running?)"
    print(f"  litestream: ok ({facts['items']} work items)")
    return None


def alert(problems: list[str]) -> None:
    from . import health
    health.post_alert("🛑 **worklog backup problem** (worklog disaster recovery, #2608):\n"
                      + "\n".join(f"• {p}" for p in problems)
                      + "\nSee README \"Worklog disaster recovery\"; `python -m harness.wldr status`.")


def cmd_verify(send_alert: bool = True, tgts: list | None = None, litestream: bool = True) -> int:
    now = time.time()
    problems = []
    for t in tgts if tgts is not None else targets():
        try:
            p = verify_target(t, now)
        except Exception as e:
            p = f"{t.name}: cannot list snapshots: {_err(e)}"
        if p:
            problems.append(p)
    if litestream:
        p = verify_litestream()
        if p:
            problems.append(p)
    state = load_state()
    state["verify"] = {"time": now, "problems": problems}
    save_state(state)
    for p in problems:
        print("PROBLEM " + p, file=sys.stderr)
    if problems and send_alert:
        alert(problems)
    return 1 if problems else 0


# ------------------------------------------------------------------ install
def litestream_config(host: str = DR_HOST) -> str:
    """The Litestream config: SFTP replica on host. The host key is read over the (verified) SSH connection;
    Litestream's SSH client asks for the ECDSA host key."""
    g = dict(line.split(" ", 1) for line in _run(["ssh", "-G", host], timeout=30).stdout.splitlines() if " " in line)
    hostname, user, port = g["hostname"], g["user"], g.get("port", "22")
    hostkey = " ".join(_run(["ssh", "-o", "BatchMode=yes", host, "cat /etc/ssh/ssh_host_ecdsa_key.pub"],
                            timeout=60).stdout.split()[:2])
    home = _run(["ssh", "-o", "BatchMode=yes", host, "echo $HOME"], timeout=60).stdout.strip()
    keyfile = os.path.expanduser(g.get("identityfile", "~/.ssh/id_ed25519").split()[0])
    return (f"# Written by `python -m harness.wldr install` (#2608). Worklog replica on {host}.\n"
            "dbs:\n"
            f"  - path: {DB}\n"
            "    replica:\n"
            f"      url: sftp://{user}@{hostname}:{port}{home}/{LS_DIR}\n"
            f"      key-path: {keyfile}\n"
            f"      host-key: {hostkey}\n"
            "snapshot:\n"
            "  interval: 24h\n"
            "  retention: 168h\n")


def units() -> dict[str, str]:
    base = config.BASE_DIR
    py = base / ".venv/bin/python"
    path = f"{HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin"
    oneshot = ("[Service]\nType=oneshot\nWorkingDirectory={base}\nEnvironment=PATH={path}\n"
               "ExecStart={py} -m harness.wldr {cmd}\nNice=10\nIOSchedulingClass=idle\nTimeoutStartSec=2h\n")
    timer = ("[Unit]\nDescription={desc}\n\n[Timer]\nOnCalendar={cal}\nPersistent=true\nRandomizedDelaySec=10min\n\n"
             "[Install]\nWantedBy=timers.target\n")
    head = "# Written by `python -m harness.wldr install` (#2608).\n"
    return {
        LS_UNIT: head + "[Unit]\nDescription=Worklog DR: Litestream replication of data/worklog.db (#2608)\n"
                        "After=network-online.target\n\n"
                        f"[Service]\nExecStart={LS_BIN} replicate -config {LS_CONFIG}\nRestart=always\nRestartSec=10\n\n"
                        "[Install]\nWantedBy=default.target\n",
        f"{SNAP_UNIT}.service": head + "[Unit]\nDescription=Worklog DR: daily encrypted snapshot (#2608)\n\n"
                                + oneshot.format(base=base, path=path, py=py, cmd="snapshot"),
        f"{SNAP_UNIT}.timer": head + timer.format(desc="Worklog DR: daily snapshot", cal="*-*-* 03:30:00"),
        f"{VERIFY_UNIT}.service": head + "[Unit]\nDescription=Worklog DR: daily restore test (#2608)\n\n"
                                  + oneshot.format(base=base, path=path, py=py, cmd="verify"),
        f"{VERIFY_UNIT}.timer": head + timer.format(desc="Worklog DR: daily restore test", cal="*-*-* 15:30:00"),
    }


def cmd_install(enable: bool) -> int:
    LS_CONFIG.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    LS_CONFIG.write_text(litestream_config())
    print(f"wrote {LS_CONFIG}")
    UNIT_DIR.mkdir(parents=True, exist_ok=True)
    for name, text in units().items():
        (UNIT_DIR / name).write_text(text)
        print(f"wrote {UNIT_DIR / name}")
    _run(["systemctl", "--user", "daemon-reload"], timeout=60)
    if enable:
        _run(["systemctl", "--user", "enable", "--now", LS_UNIT, f"{SNAP_UNIT}.timer", f"{VERIFY_UNIT}.timer"],
             timeout=120)
        print("enabled and started")
    return 0


def cmd_status() -> int:
    print(json.dumps(load_state(), indent=1))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("snapshot", "verify", "status", "install"))
    ap.add_argument("--no-upload", action="store_true", help="snapshot: keep the file in ~/.cache/worklog-dr/out")
    ap.add_argument("--no-alert", action="store_true", help="verify: print the problems, post no alert")
    ap.add_argument("--enable", action="store_true", help="install: also enable and start the units")
    a = ap.parse_args(argv)
    if a.cmd == "snapshot":
        return cmd_snapshot(upload=not a.no_upload)
    if a.cmd == "verify":
        return cmd_verify(send_alert=not a.no_alert)
    if a.cmd == "install":
        return cmd_install(a.enable)
    return cmd_status()


if __name__ == "__main__":
    sys.exit(main())
