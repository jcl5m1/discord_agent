"""One view of the worklog and the agents at one time: the coordinator's only input.

`Feed` applies worklog events in order (from data/worklog.db, read-only) and keeps the facts the rules need
that the Worklog state does not keep: the last real activity per item and per worker, and the harness
releases per item. The same Feed serves the live tick (all events) and the replay over history (events up
to each tick time), so both use one code path.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
from dataclasses import dataclass, field

from ..worklog import (DISPATCHED_TEXT, HEARTBEAT_TEXT, WAIT_RE, Worklog, event_time, is_activity, machine_key,
                       same_agent, topic_keys, topic_matches)

COORD_PREFIX = "coordinator@"


@dataclass
class AgentView:
    """A top-level agent (a harness session: one channel) as the coordinator sees it."""
    name: str
    state: str  # stopped | dormant | limit | login | busy | background | idle (coordinator.agent_state names)
    keys: set[str] = field(default_factory=set)  # topic keys (worklog.topic_keys)
    bg_ok: bool = True  # its CLI runs background subagents
    busy_subs: set[str] = field(default_factory=set)  # its subagents that work now
    machine: str = ""

    def eligible(self, wake_dormant: bool, prefixes: tuple[str, ...] = ()) -> bool:
        if self.state in ("stopped", "limit", "login", "hold"):  # hold: a harness update is pending on its machine
            return False
        return self.state != "dormant" or wake_dormant or self.name.startswith(prefixes)


@dataclass
class Snapshot:
    now: float
    wl: Worklog
    agents: dict[str, AgentView]
    last_real: dict[int, tuple[float, str]]  # item -> (time, who) of the last real activity on it
    first_real: dict[int, float]  # item -> first real activity by an agent (not its source script)
    worker_real: dict[str, float]  # worker -> its last real activity
    releases: dict[int, list[float]]  # item -> times of harness releases
    jobs: dict[int, float] = field(default_factory=dict)  # item -> last change of a linked job
    commits: dict[int, float] = field(default_factory=dict)  # item -> last commit that names it
    files: dict[int, float] = field(default_factory=dict)  # item -> last file change in its local worktrees (#2313)
    working: dict[int, float] = field(default_factory=dict)  # item -> a subagent works on it now (idle monitor)
    last_worker: dict[int, tuple[float, str]] = field(default_factory=dict)  # item -> (time, who) of the last agent
    #                                                                         work on it (no pass, no source script)
    remote: dict[str, AgentView] = field(default_factory=dict)  # agents on other machines (worklog registry): their
    #                                       items are not orphans here (12-10 act mode: #1175 of simlauncher@arcade)

    machine: str = ""  # this coordinator's machine (worklog.machine_key); "" in the replay and old tests: one machine
    views: dict[str, dict] = field(default_factory=dict)  # covered machine -> its fresh agent view (#1811)
    machine_seen: dict[str, float] = field(default_factory=dict)  # machine -> the last event of any of its workers

    def agent_of(self, worker: str) -> str:
        return worker.split("/")[0]


class Feed:
    """Applies worklog events in id order and records the activity facts."""

    def __init__(self, events: list[tuple[int, dict]]):
        self.events = events
        self.pos = 0
        self.wl = Worklog()
        self.last_real: dict[int, tuple[float, str]] = {}
        self.first_real: dict[int, float] = {}
        self.worker_real: dict[str, float] = {}
        self.releases: dict[int, list[float]] = {}
        self.added: dict[int, float] = {}
        self.last_checkin: dict[int, str] = {}
        self.last_worker: dict[int, tuple[float, str]] = {}

    def upto(self, t: float) -> None:
        while self.pos < len(self.events):
            eid, ev = self.events[self.pos]
            et = event_time(eid)
            if et > t:
                break
            self.pos += 1
            self._apply(eid, ev, et)

    def _apply(self, eid: int, ev: dict, t: float) -> None:
        before = max(self.wl.tasks) if self.wl.tasks else 0
        ok, _ = self.wl.apply(eid, ev)
        if not ok:
            return
        op, by, num = ev.get("op"), str(ev.get("by", "")), ev.get("task")
        if op == "add":
            num = max(self.wl.tasks) if self.wl.tasks and max(self.wl.tasks) > before else None
            if num:
                self.added[num] = t
            return
        if not isinstance(num, int) or num not in self.wl.tasks:
            if is_activity(ev) and not by.startswith(("harness@", COORD_PREFIX)):
                self.worker_real[by] = t
            return
        if op == "release" and (ev.get("harness") or by.startswith("harness@")):
            self.releases.setdefault(num, []).append(t)
        repeat = op == "checkin" and str(ev.get("text", "")).strip() == self.last_checkin.get(num)
        if op == "checkin":
            self.last_checkin[num] = str(ev.get("text", "")).strip()
        if real_activity(ev) and not repeat:  # the same check-in line again is not progress (no_progress)
            self.worker_real[by] = t
            self.last_real[num] = (t, by)
            task = self.wl.tasks[num]
            # The source script's own events right after the add (owner claim, "From N reports" note) are
            # not agent work.
            if not (by == task.created_by and t - self.added.get(num, 0) < 60):
                if num not in self.first_real:
                    self.first_real[num] = t
                if op != "pass":
                    self.last_worker[num] = (t, by)


def real_activity(ev: dict) -> bool:
    """An event that shows real work on its item: worklog.is_activity without sends (a message is not work on the
    item) and without the coordinator's and the harness's own events."""
    by = str(ev.get("by", ""))
    if by.startswith(("harness@", COORD_PREFIX)) or ev.get("harness"):
        return False
    if ev.get("op") == "send":
        return False
    if ev.get("op") == "note" and str(ev.get("text", "")).startswith(("[waste monitor]", "[idlemon")):
        return False
    return is_activity(ev)


def load_events(db: str) -> list[tuple[int, dict]]:
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return [(i, json.loads(j)) for i, j in c.execute("select id, json from events order by id")]
    finally:
        c.close()


# ------------------------------------------------------------------ agents

def agents_from_idlemon(snap_json: dict, wl: Worklog, aliases: dict | None = None) -> dict[str, AgentView]:
    """Agents from the idle monitor's snapshot (data/idle/idlemon.json): raw state, background ability and the
    subagents that work now."""
    out: dict[str, AgentView] = {}
    for a in snap_json.get("agents", []):
        name = a.get("name", "")
        w = wl.workers.get(name)
        out[name] = AgentView(name, a.get("raw") or "idle",
                              topic_keys(w, aliases) if w else set(), bool(a.get("bg_ok", True)),
                              machine=w.machine if w else "")
    for s in snap_json.get("subagents", []):
        parent = s.get("parent", "")
        if parent in out and s.get("state") == "working":
            out[parent].busy_subs.add(s.get("name", ""))
    return out


def agents_from_sample(sample: dict, wl: Worklog, worker_real: dict[str, float], now: float, busy_s: float,
                       aliases: dict | None = None) -> dict[str, AgentView]:
    """Agents from one idle-check sample (data/idle/YYYY-MM.jsonl, for the replay): state from the sample, busy
    subagents from real worklog activity in the last busy_s seconds."""
    out: dict[str, AgentView] = {}
    for a in sample.get("agents", []):
        name = a.get("w", "")
        w = wl.workers.get(name)
        out[name] = AgentView(name, a.get("s") or "idle", topic_keys(w, aliases) if w else set(),
                              machine=w.machine if w else "")
    for worker, t in worker_real.items():
        parent = worker.split("/")[0]
        if "/" in worker and parent in out and now - t < busy_s:
            out[parent].busy_subs.add(worker)
    return out


def agents_elsewhere(wl: Worklog, local: dict[str, AgentView], machine: str, now: float, seen_s: float,
                     aliases: dict | None = None) -> dict[str, AgentView]:
    """The top-level agents that registered on another machine and were seen in the last seen_s seconds. The
    coordinator does not assign their items (the bot of their machine does), and it does not call such an item an
    orphan."""
    out: dict[str, AgentView] = {}
    for name, w in wl.workers.items():
        if ("/" in name or "@" not in name or name in local or not w.machine
                or machine_key(w.machine) == machine_key(machine)
                or name.startswith(("harness@", COORD_PREFIX, "human:")) or now - w.seen > seen_s):
            continue
        out[name] = AgentView(name, "remote", topic_keys(w, aliases), machine=w.machine)
    return out


def agents_from_views(wl: Worklog, views: dict[str, dict], aliases: dict | None = None) -> dict[str, AgentView]:
    """The agents of other machines from their bots' "agents" events (#1811; idlemon.agent_view)."""
    out: dict[str, AgentView] = {}
    for m, view in views.items():
        for a in view.get("agents", []):
            name = str(a.get("n", ""))
            if "@" not in name or "/" in name:
                continue
            w = wl.workers.get(name)
            state = "hold" if view.get("hold") else str(a.get("s") or "idle")
            out[name] = AgentView(name, state, topic_keys(w, aliases) if w else set(), bool(a.get("bg", 1)),
                                  busy_subs={f"{name}/{b}" for b in a.get("b", [])}, machine=m)
    return out


def machines_seen(wl: Worklog) -> dict[str, float]:
    """machine -> the time of the last event of any of its workers (agents, subagents, its bot)."""
    out: dict[str, float] = {}
    for name, w in wl.workers.items():
        m = wl.machine_of(name)
        if m and w.seen > out.get(m, 0):
            out[m] = w.seen
    return out


def project_of(task, wl: Worklog, prefixes: tuple[str, ...]) -> str:
    """The project prefix the item belongs to (its topic path starts with it), or ""."""
    path = wl.topic_path(task.topic).lower() if task.topic else ""
    return next((p for p in prefixes if path.startswith(p)), "")


def matches(task, agent: AgentView, wl: Worklog, prefixes: tuple[str, ...] = ()) -> bool:
    """The agent takes the item: its topic matches, and a project item (prefixes) goes only to that project's agents."""
    project = project_of(task, wl, prefixes)
    if project and not agent.name.startswith(project):
        return False
    return topic_matches(task.topic, agent.keys, wl.topic_parents)


# ------------------------------------------------------------------ other progress sources

def linked_job_changes(path: str, now: float | None = None) -> dict[int, float]:
    """item -> the progress time of its linked jobs (harness/linkjobs.py state, data/idle/linkjobs.json).
    A job that is active (not ended, not missing) counts as progress now, also when it is quiet: a deploy that
    waits in a queue or for a lock writes nothing for a long time (#2313: #2272 waited 90 min). An ended job
    counts at its end time; a link to nothing (missing) is no progress."""
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    now = time.time() if now is None else now
    if now - float(data.get("t") or 0) > LINKJOBS_FRESH:
        now = 0.0  # an old poll: it cannot say that a job is active now; only the change times count
    out: dict[int, float] = {}
    for job in data.get("jobs", {}).values():
        n = job.get("task")
        if not isinstance(n, int) or job.get("missing"):
            continue
        at = float(job.get("changed") or 0)
        if not job.get("ended"):
            at = max(at, now)
        out[n] = max(out.get(n, 0), at)
    return out


LINKJOBS_FRESH = 10 * 60  # seconds: as linkjobs.FRESH


def working_items(snap_json: dict, now: float) -> dict[int, float]:
    """item -> now, for each item a working subagent of the idle monitor has (its task file writes)."""
    return {s["item"]: now for s in snap_json.get("subagents", [])
            if s.get("state") == "working" and isinstance(s.get("item"), int)}


# A commit names its item as "#N" or "work item N" (a subject must not start with "#": the agents write
# "(work item N)", #2313).
_REF = re.compile(r"(?:#|\bwork items? )(\d{2,5})\b", re.I)
# A worktree of one item: <repo>-wt-<N>, also with a suffix (-server, -dl, b) or "sub-" (pf-wt-sub-1117).
WT_RE = re.compile(r"-wt-(?:sub-?)?(\d{2,5})(?:[a-z]|[-_.].*)?$")


def item_refs(text: str) -> set[int]:
    return {int(n) for n in _REF.findall(text)}


def worktrees(roots: list[str]) -> dict[int, list[str]]:
    """item -> the folders <root>/*-wt-<N>* that are git worktrees or checkouts (they have .git)."""
    out: dict[int, list[str]] = {}
    for root in roots:
        root = os.path.expanduser(root)
        try:
            names = sorted(os.listdir(root))
        except OSError:
            continue
        for name in names:
            m = WT_RE.search(name)
            path = os.path.join(root, name)
            if m and os.path.exists(os.path.join(path, ".git")):
                out.setdefault(int(m.group(1)), []).append(path)
    return out


def _git(args: list[str], timeout: float = 20) -> str:
    try:
        return subprocess.run(["git", *args], capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def commit_log(repos: list[str], since_h: float = 24) -> list[tuple[float, int]]:
    """(commit time, item) of each commit (any branch, the HEAD of each worktree and the reflogs: `git log --all
    --reflog`) whose subject names the item, in these repos and worktrees. Worktrees of one repo share its history: each
    repository is read once."""
    seen: set[str] = set()
    out: list[tuple[float, int]] = []
    for repo in repos:
        repo = os.path.expanduser(repo)
        common = _git(["-C", repo, "rev-parse", "--path-format=absolute", "--git-common-dir"], 5).strip()
        if not common or common in seen:
            continue
        seen.add(common)
        # --reflog: a commit that a rebase replaced is still work at its time (#2313: 908505eb of #2302).
        log = _git(["-C", repo, "log", "--all", "--reflog", f"--since={int(since_h * 3600)} seconds ago",
                    "--format=%ct %s"])
        for line in log.splitlines():
            ts, _, subject = line.partition(" ")
            try:
                t = float(ts)
            except ValueError:
                continue
            out += [(t, n) for n in item_refs(subject)]
    out.sort()
    return out


def commits_upto(log: list[tuple[float, int]], t: float) -> dict[int, float]:
    """item -> the newest commit in the log at or before t."""
    out: dict[int, float] = {}
    for at, n in log:
        if at <= t and at > out.get(n, 0):
            out[n] = at
    return out


def commit_refs(repos: list[str], since_h: float = 24) -> dict[int, float]:
    """item -> the time of the newest commit that names it (commit_log)."""
    return commits_upto(commit_log(repos, since_h), float("inf"))


def worktree_file_times(path: str) -> list[float]:
    """The mtimes of the changed and untracked files of a worktree (`git status`: ignored files such as build output
    do not count)."""
    raw = _git(["-C", path, "status", "--porcelain=v1", "-z", "--untracked-files=normal"])
    out: list[float] = []
    entries = raw.split("\0")
    i = 0
    while i < len(entries):
        e = entries[i]
        i += 1
        if len(e) < 4:
            continue
        if e[0] in "RC":
            i += 1  # a rename or copy has the old path after it
        try:
            out.append(os.lstat(os.path.join(path, e[3:])).st_mtime)
        except OSError:
            continue
    return out


def worktree_mtime(path: str, now: float) -> float:
    """The newest file change of a worktree (worktree_file_times) not after now; 0 when nothing is changed (a file
    with a time in the future counts as now)."""
    return max((min(t, now) for t in worktree_file_times(path) if t <= now + 60), default=0.0)


def worktree_changes(items: set[int], roots: list[str], now: float) -> dict[int, float]:
    """item -> the newest file change in its local worktrees (worktrees(), worktree_mtime()), for these items only
    (the claims on this machine: a git status per worktree)."""
    out: dict[int, float] = {}
    for n, paths in worktrees(roots).items():
        if n not in items:
            continue
        for p in paths:
            t = worktree_mtime(p, now)
            if t > out.get(n, 0):
                out[n] = t
    return out


def heartbeat_or_wait(text: str) -> bool:
    return text == HEARTBEAT_TEXT or bool(WAIT_RE.search(text))


__all__ = ["AgentView", "Snapshot", "Feed", "load_events", "agents_from_idlemon", "agents_elsewhere", "agents_from_sample",
           "agents_from_views", "machines_seen", "machine_key", "matches",
           "linked_job_changes", "working_items", "commit_refs", "commit_log", "commits_upto", "item_refs",
           "worktrees", "worktree_changes", "real_activity", "same_agent", "DISPATCHED_TEXT",
           "time"]
