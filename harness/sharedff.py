"""Fast-forward the shared checkouts to their upstream (#872, option A).

Subagents with worktree isolation cannot run git in the shared checkouts (Claude Code's own
worktree guard), so the live code lagged origin/main until a main agent fast-forwarded it by
hand. The harness is not under that guard: after an agent's `wl done`, and every
SHARED_FF_EVERY seconds, it runs `git fetch` + `git merge --ff-only` in each shared checkout
that is safe to move.

Which checkouts: the work directories of this machine's instances (the git checkout that
holds each one) and the paths in SHARED_FF_EXTRA. A checkout moves only when all are true:

- it is on main, on the remote's default branch, or on a branch in SHARED_FF_BRANCHES,
  and that branch has an upstream;
- no merge, rebase, cherry-pick, revert or bisect is in progress, and no index.lock exists;
- tracked files have no staged or unstaged changes (untracked files are OK);
- no worklog lease names the checkout (its directory name or its path);
- HEAD is an ancestor of the fetched upstream. HEAD ahead of it (unpushed commits) or
  diverged from it: skipped and reported.

It never resets, stashes, checks out or rebases. Each git call has a timeout; the bot runs
sweep() in a thread. Each fast-forward, and each new skip that needs a person (ahead,
diverged), goes to data/shared_ff.jsonl and the bot log; no Discord message.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable

from . import config

log = logging.getLogger(__name__)

EVERY: float = float(os.environ.get("SHARED_FF_EVERY", "300"))
ENABLED: bool = os.environ.get("SHARED_FF", "true").lower() not in {"0", "false", "no"}
# More branches that may be fast-forwarded (besides main and the remote's default branch).
# local/main: ~/github/placeframe works on local/main, which tracks mine/local/main.
BRANCHES: tuple[str, ...] = tuple(
    b.strip() for b in os.environ.get("SHARED_FF_BRANCHES", "local/main").split(",") if b.strip())
# More checkouts to keep current, besides the instances' work directories (os.pathsep or ",").
EXTRA: tuple[str, ...] = tuple(
    os.path.expanduser(p.strip()) for p in os.environ.get("SHARED_FF_EXTRA", "").replace(",", os.pathsep)
    .split(os.pathsep) if p.strip())
FETCH_TIMEOUT: float = 60
GIT_TIMEOUT: float = 20
LOG_FILE: Path = config.DATA_DIR / "shared_ff.jsonl"

_IN_PROGRESS = ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD",
                "BISECT_LOG", "index.lock")
# Skips a person should hear about (the others are the normal state of a busy checkout).
REPORT = ("ahead", "diverged")


@dataclass
class Result:
    path: str  # the checkout's top directory
    status: str  # "ff", "current", "ahead", "diverged" or a skip: "dirty", "branch", "busy", ...
    detail: str = ""
    branch: str = ""
    old: str = ""
    new: str = ""

    def line(self) -> str:
        name = Path(self.path).name
        if self.status == "ff":
            return f"{name} ({self.branch}): {self.old[:9]} -> {self.new[:9]}"
        return f"{name}: {self.status}" + (f" ({self.detail})" if self.detail else "")


class _GitError(Exception):
    pass


def _git(repo: str, *args: str, timeout: float = GIT_TIMEOUT, check: bool = True) -> tuple[int, str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    try:
        p = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=timeout,
                           env=env, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise _GitError(f"git {args[0]} timed out after {timeout:.0f} s")
    except OSError as e:
        raise _GitError(f"git {args[0]}: {e}")
    if check and p.returncode != 0:
        raise _GitError(f"git {args[0]}: " + ((p.stderr or p.stdout).strip().splitlines() or ["failed"])[-1][:200])
    return p.returncode, p.stdout.strip()


def toplevel(path: str) -> str | None:
    """The real path of the git checkout that holds `path` (None: not in a checkout)."""
    if not os.path.isdir(path):
        return None
    try:
        rc, out = _git(path, "rev-parse", "--show-toplevel", check=False)
    except _GitError:
        return None
    return os.path.realpath(out) if rc == 0 and out else None


def checkouts(workdirs: Iterable[str], extra: Iterable[str] = EXTRA) -> list[str]:
    """The distinct checkouts that hold these directories, in order."""
    out: list[str] = []
    for d in [*workdirs, *extra]:
        top = toplevel(os.path.expanduser(d))
        if top and top not in out:
            out.append(top)
    return out


def leased(top: str, leases: Iterable[str]) -> str | None:
    """The lease that names this checkout (its directory name or path), if one is held."""
    names = {Path(top).name, top, top.rstrip("/") + "/"}
    for res in leases:
        r = res.strip()
        if r in names or os.path.realpath(os.path.expanduser(r)) == top:
            return res
    return None


def _in_progress(top: str) -> str | None:
    for name in _IN_PROGRESS:
        _, p = _git(top, "rev-parse", "--git-path", name)
        if os.path.exists(p if os.path.isabs(p) else os.path.join(top, p)):
            return name
    return None


def _dirty(top: str) -> bool:
    _, out = _git(top, "status", "--porcelain", "--untracked-files=no", "--ignore-submodules=dirty")
    return bool(out)


def ff_checkout(top: str, branches: Iterable[str] = BRANCHES, leases: Iterable[str] = (),
                fetch: bool = True) -> Result:
    """Fast-forward one checkout to its upstream when that is safe (see the module doc)."""
    try:
        return _ff(top, tuple(branches), tuple(leases), fetch)
    except _GitError as e:
        return Result(top, "error", str(e))


def _ff(top: str, branches: tuple[str, ...], leases: tuple[str, ...], fetch: bool) -> Result:
    if res := leased(top, leases):
        return Result(top, "leased", res)
    if what := _in_progress(top):
        return Result(top, "busy", what)
    rc, branch = _git(top, "symbolic-ref", "--short", "-q", "HEAD", check=False)
    if rc != 0 or not branch:
        return Result(top, "branch", "detached HEAD")
    remote = _git(top, "config", f"branch.{branch}.remote", check=False)[1]
    merge = _git(top, "config", f"branch.{branch}.merge", check=False)[1]
    if not remote or remote == "." or not merge.startswith("refs/heads/"):
        return Result(top, "branch", f"{branch} has no remote upstream", branch)
    default = _git(top, "symbolic-ref", "--short", "-q", f"refs/remotes/{remote}/HEAD", check=False)[1]
    allowed = {"main", *branches} | ({default.split("/", 1)[1]} if "/" in default else set())
    if branch not in allowed:
        return Result(top, "branch", f"on {branch}", branch)
    if _dirty(top):
        return Result(top, "dirty", "tracked files changed", branch)
    if fetch:
        _git(top, "fetch", "--quiet", "--no-recurse-submodules", remote, timeout=FETCH_TIMEOUT)
    rc, up = _git(top, "rev-parse", "-q", "--verify", f"{branch}@{{upstream}}^{{commit}}", check=False)
    if rc != 0 or not up:
        return Result(top, "error", f"no upstream ref for {branch}", branch)
    head = _git(top, "rev-parse", "HEAD")[1]
    if head == up:
        return Result(top, "current", "", branch, head, head)
    upstream = _git(top, "rev-parse", "--abbrev-ref", f"{branch}@{{upstream}}")[1]
    if _git(top, "merge-base", "--is-ancestor", head, up, check=False)[0] != 0:
        if _git(top, "merge-base", "--is-ancestor", up, head, check=False)[0] == 0:
            n = _git(top, "rev-list", "--count", f"{up}..{head}")[1]
            return Result(top, "ahead", f"{n} commit(s) not on {upstream}, HEAD {head[:9]}", branch, head, up)
        return Result(top, "diverged", f"HEAD {head[:9]} and {upstream} {up[:9]}", branch, head, up)
    # Check again just before the merge: an agent may have started work during the fetch.
    if _in_progress(top) or _dirty(top):
        return Result(top, "busy", "changed during fetch", branch)
    _git(top, "merge", "--ff-only", "--quiet", up)
    new = _git(top, "rev-parse", "HEAD")[1]
    return Result(top, "ff", upstream, branch, head, new)


class Sweeper:
    """Runs the sweeps and remembers what was reported, so a lasting skip is logged only once."""

    def __init__(self, log_file: Path | None = None):
        self.log_file = log_file or LOG_FILE
        self._reported: dict[str, tuple[str, str]] = {}  # checkout -> (status, HEAD) last reported

    def sweep(self, tops: Iterable[str], leases: Iterable[str] = (), skip: Iterable[str] = (),
              branches: Iterable[str] = BRANCHES, fetch: bool = True, trigger: int | None = None) -> list[Result]:
        """Fast-forward each checkout; return what is news: fast-forwards and new ahead/diverged skips."""
        news = []
        skip = {os.path.realpath(s) for s in skip}
        leases = tuple(leases)
        for top in tops:
            if top in skip:
                continue
            r = ff_checkout(top, branches, leases, fetch)
            if r.status == "ff":
                log.info("shared ff: %s", r.line())
                self._reported.pop(top, None)
                news.append(r)
            elif r.status in REPORT:
                if self._reported.get(top) != (r.status, r.old):
                    log.warning("shared ff skipped: %s", r.line())
                    self._reported[top] = (r.status, r.old)
                    news.append(r)
            else:
                if r.status == "error":
                    log.info("shared ff: %s", r.line())
                self._reported.pop(top, None)
        for r in news:
            self._write(r, trigger)
        return news

    def _write(self, r: Result, trigger: int | None) -> None:
        try:
            self.log_file.parent.mkdir(parents=True, exist_ok=True)
            with self.log_file.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": time.time(), **asdict(r), "trigger": trigger}) + "\n")
        except OSError as e:
            log.warning("shared ff: cannot write %s: %s", self.log_file, e)


def note_text(news: list[Result]) -> str:
    """The worklog note for the work item whose `wl done` started the sweep."""
    ffs = [r.line() for r in news if r.status == "ff"]
    skips = [r.line() for r in news if r.status in REPORT]
    parts = []
    if ffs:
        parts.append("[auto ff] harness fast-forwarded: " + "; ".join(ffs))
    if skips:
        parts.append("[auto ff] not moved, needs a person: " + "; ".join(skips))
    return " ".join(parts)
