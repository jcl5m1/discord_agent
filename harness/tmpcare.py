"""/tmp care: keep the RAM disk small (Linux; a systemd user timer runs `clean` every 15 min).

On most Linux machines /tmp is a tmpfs: what is in it uses RAM, and swap when RAM is short. Agents put git
worktrees, builds and APKs there; on 12-08 that was 7 GB on 28palomas, a 30 GB machine short of memory (#1024).
The rule (README, agent onboarding): worktrees and build output go on the SSD (`~/github/<repo>-wt-<name>`,
a scratch folder under the home folder), never /tmp.

`clean` removes this user's top-level files and folders in /tmp when nothing uses them and either
  - their name has the number of a work item that is done or dropped (wt-1013, sub982, pf-1013-261209.apk), and
    nothing in them changed for DONE_QUIET_H, or
  - it is a folder of Python's tempfile module (tmpXXXXXXXX, pf_..._XXXXXXXX) and nothing in it changed for
    TEMPFILE_IDLE_H (stopped test runs leave them: 145,000 on 12-30, #2783), or
  - nothing in them changed for IDLE_H.
It keeps:
  - what a process uses: its working folder, an open file or a mapped file in it (/proc of this user's processes),
    and the bind-mount sources of running Docker containers;
  - a git checkout or registered worktree (found at most GIT_DEPTH levels down) with changes: uncommitted or
    untracked files, or commits that no remote branch has. A clean registered worktree is removed with
    `git worktree remove`, so its registration goes too;
  - system and tool folders (KEEP_PREFIXES: systemd, X11, tmux, ssh, Claude Code's task output, ...), sockets,
    lock and pid files, and files under MIN_FILE_BYTES.
The log is data/tmpcare.jsonl (#2966: one line for each removal made it 400 MB):
  - a removed entry of LOG_ENTRY_BYTES or more has its own line;
  - the smaller ones of a run are one line: "count", "bytes" and the biggest few as "samples";
  - a failure has its own line, at most one each FAIL_LOG_H for the same path (times in data/tmpcare-failed.json);
  - over LOG_MAX_BYTES the file becomes tmpcare.jsonl.1 (one old copy) and a new one starts.
The state (size of /tmp, the biggest entries, what was kept and why,
level "warn" over WARN_BYTES) is in data/tmp.json; the bot tells the health agent while it is "warn".

    python -m harness.tmpcare status          the state now (no removal)
    python -m harness.tmpcare clean [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import config

ROOT = Path("/tmp")
STATE_PATH: Path = config.DATA_DIR / "tmp.json"
ACTIONS_PATH: Path = config.DATA_DIR / "tmpcare.jsonl"
LOG_ENTRY_BYTES = 10 << 20  # a removal this large has its own log line
LOG_MAX_BYTES = 20_000_000
LOG_SAMPLES = 5
FAIL_LOG_H = 24.0
WARN_BYTES = int(float(os.environ.get("TMP_WARN_GB", "4")) * 2**30)  # /tmp over this: health "warn" (#1024)
IDLE_H = 24.0
TEMPFILE_IDLE_H = 6.0
DONE_QUIET_H = 1.0
MIN_FILE_BYTES = 1 << 20
GIT_DEPTH = 2
TOP_N = 8
WALK_S = 20.0  # time limit of one tree walk (size and newest change)
KEEP_PREFIXES = (".", "systemd-private-", "snap-private-tmp", "tmux-", "ssh-", "claude-", "pulse-", "dbus-",
                 "gnome-", "tracker-", "xdg-", "vscode-", "pyright-", "lsp-", "sddm-", "user-")
KEEP_SUFFIXES = (".lock", ".pid", ".sock", ".socket")
TEMPFILE_RE = re.compile(r"(?:tmp|pf_\w+_)[a-z0-9_]{8}")
ITEM_RE = re.compile(r"(?<![0-9])([0-9]{3,4})(?![0-9])")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("status", "clean"))
    ap.add_argument("--dry-run", action="store_true", help="clean: say what would go, remove nothing")
    a = ap.parse_args(argv)
    if not sys.platform.startswith("linux"):
        print("tmpcare: Linux only")
        return 0
    state = run(remove=a.cmd == "clean" and not a.dry_run, report_only=a.cmd == "status")
    print(format_state(state))
    return 0


def run(root: Path = ROOT, remove: bool = True, report_only: bool = False, now: float | None = None) -> dict:
    """One pass: decide for each entry, remove what may go (if remove), write and return the state."""
    now = time.time() if now is None else now
    entries = [] if report_only else plan(root, now)
    removed, small = [], []
    failed = _read_failed(now) if remove else {}
    try:
        for e in entries:
            if e["action"] != "remove":
                continue
            if remove:
                e["result"] = remove_entry(Path(e["path"]), e.get("worktrees", []))
                if e["result"] != "removed":
                    _log_failure(e, failed, now)
                elif e["bytes"] >= LOG_ENTRY_BYTES:
                    _log({"ts": now, **_entry_summary(e)})
                else:
                    small.append(e)
            removed.append(e)
    finally:  # also when a removal raises: what is gone is in the log
        _log_small(small, now)
    used = used_bytes(root)
    top = sorted((_entry_summary(e) for e in (entries or describe(root, now))
                  if not (remove and e.get("result") == "removed")), key=lambda x: -x["bytes"])[:TOP_N]
    state = {"ts": now, "path": str(root), "fs": fs_type(root), "used": used, "warn_bytes": WARN_BYTES,
             "level": "warn" if used > WARN_BYTES else "ok", "top": top,
             "removed": [_entry_summary(e) for e in removed], "dry_run": not remove and not report_only}
    _write_state(state)
    return state


def plan(root: Path, now: float) -> list[dict]:
    """Each top-level entry of this user in root, with "action" ("remove" or "keep") and "why"."""
    entries = describe(root, now)
    if not entries:
        return entries
    used = in_use_paths(root)
    status = item_status()
    for e in entries:
        e["action"], e["why"] = decide(e, used, status, now) if used is not None else ("keep", "use not known")
    return entries


def describe(root: Path, now: float) -> list[dict]:
    out, uid = [], os.getuid()
    try:
        scan = list(os.scandir(root))
    except OSError:
        return out
    for d in scan:
        try:
            st = d.stat(follow_symlinks=False)
        except OSError:
            continue
        if st.st_uid != uid:
            continue
        is_dir = d.is_dir(follow_symlinks=False)
        if not is_dir and not d.is_file(follow_symlinks=False):
            continue  # sockets, fifos, symlinks
        p = Path(d.path)
        size, newest = tree_stats(p) if is_dir else (st.st_size, max(st.st_mtime, st.st_ctime))
        out.append({"path": d.path, "name": d.name, "dir": is_dir, "bytes": size,
                    "idle_h": round(max(0.0, now - newest) / 3600, 1)})
    return out


def decide(e: dict, used: set[str], status: dict[int, str], now: float) -> tuple[str, str]:
    name = e["name"]
    if name.startswith(KEEP_PREFIXES) or name.endswith(KEEP_SUFFIXES):
        return "keep", "system or tool entry"
    if not e["dir"] and e["bytes"] < MIN_FILE_BYTES:
        return "keep", "small file"
    if any(u == e["path"] or u.startswith(e["path"] + "/") for u in used):
        return "keep", "in use by a process or container"
    if e["dir"]:
        repos = git_repos(Path(e["path"]))
        dirty = [f"{r}: {why}" for r in repos if (why := git_changes(r))]
        if dirty:
            return "keep", "git changes (" + "; ".join(dirty)[:200] + ")"
        e["worktrees"] = [str(r) for r in repos if registered_worktree(r)]
    done = [n for n in (int(m) for m in ITEM_RE.findall(name)) if status.get(n) in ("done", "dropped")]
    if done and e["idle_h"] >= DONE_QUIET_H:
        return "remove", f"work item #{done[0]} is {status[done[0]]}, unchanged {e['idle_h']} h"
    if e["dir"] and TEMPFILE_RE.fullmatch(name) and e["idle_h"] >= TEMPFILE_IDLE_H:
        return "remove", f"Python temp folder, unchanged {e['idle_h']} h"
    if e["idle_h"] >= IDLE_H:
        return "remove", f"unchanged {e['idle_h']} h"
    return "keep", f"changed {e['idle_h']} h ago"


# ------------------------------------------------------------------ in use
def in_use_paths(root: Path) -> set[str] | None:
    """Paths under root that a process (cwd, open file, mapped file) or a running container (bind mount) uses;
    None when the containers' mounts cannot be read."""
    prefix, out = str(root).rstrip("/") + "/", set()
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        links = [proc / "cwd"]
        try:
            links += list((proc / "fd").iterdir())
        except OSError:
            pass
        for link in links:
            try:
                target = os.readlink(link)
            except OSError:
                continue
            if target.startswith(prefix):
                out.add(target.removesuffix(" (deleted)"))
        try:
            with open(proc / "maps") as f:
                for line in f:
                    path = line.rstrip("\n").split(maxsplit=5)[5:]
                    if path and path[0].startswith(prefix):
                        out.add(path[0].removesuffix(" (deleted)"))
        except (OSError, IndexError):
            pass
    mounts = docker_mount_sources()
    if mounts is None:
        return None
    return out | {s for s in mounts if s.startswith(prefix)}


def docker_mount_sources() -> set[str] | None:
    if not shutil.which("docker"):
        return set()
    try:
        ids = subprocess.run(["docker", "ps", "-q"], capture_output=True, text=True, timeout=30).stdout.split()
        if not ids:
            return set()
        out = subprocess.run(["docker", "inspect", "--format", "{{range .Mounts}}{{.Source}}\n{{end}}", *ids],
                             capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    return {line for line in out.splitlines() if line}


# ------------------------------------------------------------------ git
def git_repos(p: Path, depth: int = GIT_DEPTH) -> list[Path]:
    """Checkouts and worktrees in p (p itself, then up to depth levels down; not inside a found one)."""
    if (p / ".git").exists():
        return [p]
    if depth <= 0:
        return []
    out = []
    try:
        subs = [Path(d.path) for d in os.scandir(p) if d.is_dir(follow_symlinks=False)]
    except OSError:
        return out
    for s in subs:
        out += git_repos(s, depth - 1)
    return out


def git_changes(repo: Path) -> str | None:
    """Why the checkout must stay (uncommitted or untracked files, commits on no remote), or None."""
    st = _git(repo, "status", "--porcelain", "--untracked-files=normal")
    if st is None:
        return "git status failed"
    if st.strip():
        return f"{len(st.splitlines())} changed or untracked files"
    if _git(repo, "rev-parse", "--verify", "-q", "HEAD") in (None, ""):
        return None  # no commit yet: nothing to lose but files, and there are none
    ahead = _git(repo, "rev-list", "-n", "1", "HEAD", "--not", "--remotes")
    if ahead is None:
        return "git rev-list failed"
    if ahead.strip():
        return "commits that no remote branch has"
    return None


def registered_worktree(repo: Path) -> bool:
    return (repo / ".git").is_file()


def remove_entry(p: Path, worktrees: list[str]) -> str:
    for wt in worktrees:
        common = _git(Path(wt), "rev-parse", "--git-common-dir")
        if common:
            common_dir = (Path(wt) / common.strip()).resolve()
            subprocess.run(["git", "--git-dir", str(common_dir), "worktree", "remove", "--force", wt],
                           capture_output=True, timeout=120)
            subprocess.run(["git", "--git-dir", str(common_dir), "worktree", "prune"], capture_output=True,
                           timeout=120)
    try:
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p, onexc=_writable_and_retry)
        elif p.exists():
            p.unlink()
    except OSError as e:
        return f"failed: {e}"
    return "removed"


def _writable_and_retry(func, path, _exc) -> None:
    """rmtree: a read-only folder (pip and pytest make some) gets write permission, then the step runs again."""
    parent = os.path.dirname(path)
    os.chmod(parent, os.stat(parent).st_mode | 0o700)
    if os.path.isdir(path) and not os.path.islink(path):
        os.chmod(path, os.stat(path).st_mode | 0o700)
    func(path)


def _git(repo: Path, *args: str) -> str | None:
    try:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else ("" if args[:1] == ("rev-parse",) else None)


# ------------------------------------------------------------------ work items
def item_status() -> dict[int, str]:
    """Work item number -> status, from `wl list --all` ({} when the worklog is not readable)."""
    wl = config.BASE_DIR / "bin" / "wl"
    try:
        out = subprocess.run([str(wl), "list", "--all"], capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {}
    return parse_item_status(out)


def parse_item_status(text: str) -> dict[int, str]:
    out = {}
    for line in text.splitlines():
        m = re.match(r"#(\d+)\s+p\d\s+(\w+)", line)
        if m:
            out[int(m.group(1))] = m.group(2)
    return out


# ------------------------------------------------------------------ sizes, state
def tree_stats(p: Path, limit_s: float = WALK_S) -> tuple[int, float]:
    """(bytes, newest mtime or ctime) of the files and folders in p; a walk over limit_s counts as changed now."""
    end, size, newest = time.monotonic() + limit_s, 0, 0.0
    try:
        st = p.lstat()
        newest = max(st.st_mtime, st.st_ctime)
    except OSError:
        pass
    for dirpath, dirs, files in os.walk(p, onerror=lambda e: None):
        if time.monotonic() > end:
            return size, time.time()
        for name in files + dirs:
            try:
                st = os.lstat(os.path.join(dirpath, name))
            except OSError:
                continue
            newest = max(newest, st.st_mtime, st.st_ctime)
            if name in files:
                size += st.st_blocks * 512
    return size, newest


def used_bytes(root: Path) -> int:
    try:
        u = shutil.disk_usage(root)
    except OSError:
        return 0
    return u.used


def fs_type(root: Path) -> str:
    try:
        best = ("", "")
        for line in Path("/proc/mounts").read_text().splitlines():
            parts = line.split()
            if len(parts) > 2 and (str(root) + "/").startswith(parts[1].rstrip("/") + "/") \
                    and len(parts[1]) >= len(best[0]):
                best = (parts[1], parts[2])
        return best[1]
    except OSError:
        return ""


def read_state() -> dict | None:
    try:
        return json.loads(STATE_PATH.read_text())
    except (OSError, ValueError):
        return None


def format_state(state: dict) -> str:
    gb = 2**30
    lines = [f"{state['path']} ({state.get('fs') or '?'}): {state['used'] / gb:.1f} GB used, level {state['level']} "
             f"(warn over {state['warn_bytes'] / gb:.0f} GB)"]
    verb = "would remove" if state.get("dry_run") else "removed"
    lines += [f"  {verb} {e['bytes'] / gb:.2f} GB {e['path']}: {e['why']}"
              + (f" ({e['result']})" if e.get("result", "removed") != "removed" else "")
              for e in state.get("removed", [])]
    lines += [f"  {e['bytes'] / gb:.2f} GB {e['path']}" + (f" (kept: {e['why']})" if e.get("why") else "")
              for e in state.get("top", [])]
    return "\n".join(lines)


def _entry_summary(e: dict) -> dict:
    return {k: e[k] for k in ("path", "bytes", "idle_h", "action", "why", "result") if k in e}


def _write_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(STATE_PATH)


def _log(rec: dict) -> None:
    """Add a line to the log; a full log first becomes the one old copy (.1)."""
    ACTIONS_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        if ACTIONS_PATH.stat().st_size >= LOG_MAX_BYTES:
            ACTIONS_PATH.replace(ACTIONS_PATH.with_name(ACTIONS_PATH.name + ".1"))
    except FileNotFoundError:
        pass
    with ACTIONS_PATH.open("a") as f:
        f.write(json.dumps(rec) + "\n")


def _log_small(small: list[dict], now: float) -> None:
    if small:
        biggest = sorted(small, key=lambda e: -e["bytes"])[:LOG_SAMPLES]
        _log({"ts": now, "action": "remove", "result": "removed", "count": len(small),
              "bytes": sum(e["bytes"] for e in small), "samples": [e["path"] for e in biggest]})


def _failed_path() -> Path:
    return ACTIONS_PATH.with_name("tmpcare-failed.json")


def _read_failed(now: float) -> dict[str, float]:
    """Path -> time of its last failure line, for the lines of the last FAIL_LOG_H."""
    try:
        return {p: t for p, t in json.loads(_failed_path().read_text()).items() if 0 <= now - t < FAIL_LOG_H * 3600}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def _log_failure(e: dict, failed: dict[str, float], now: float) -> None:
    if e["path"] in failed:
        return
    _log({"ts": now, **_entry_summary(e)})
    failed[e["path"]] = now
    tmp = _failed_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(failed))
    tmp.replace(_failed_path())


if __name__ == "__main__":
    sys.exit(main())
