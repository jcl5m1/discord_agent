"""The coordinator's command line: one tick (shadow or act), the replay over history, and the comparison.

    python -m harness.wlcoord tick [--mode shadow|act]     one tick (the systemd timer runs this each minute)
    python -m harness.wlcoord replay [--days 4] [--step 300]   the rules over the worklog history (no effects)
    python -m harness.wlcoord compare [--hours 24]          the shadow log next to what the current logic did

Shadow mode changes nothing: each action goes to data/wlcoord/shadow.jsonl with what the current logic did
with the same item in the same minute. Act mode posts the actions through the local worklog API as
`coordinator@<machine>` (only with COORD_ACT=1 in the environment as a second key).
"""

from __future__ import annotations

import argparse
import collections
import glob
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from .. import config
from ..progress import job_active
from ..worklog import COORD_LEASE, DISPATCHED_TEXT, event_time, machine_key
from . import rules
from .settings import SETTINGS, Settings
from .snapshot import (Feed, Snapshot, agents_elsewhere, agents_from_idlemon, agents_from_sample, agents_from_views,
                       commit_log, commit_refs, commits_upto, linked_job_changes, load_events, machines_seen,
                       working_items, worktree_changes, worktree_file_times, worktrees)

ROOT = Path(__file__).resolve().parents[2]
DATA = Path(os.environ.get("COORD_DATA", ROOT / "data"))
OUT = Path(os.environ.get("COORD_OUT", DATA / "wlcoord"))
REPOS = [r for r in os.environ.get("COORD_REPOS", "~/github/placeframe-nav,~/github/placeframe,"
                                                    "~/github/placeframe-nav-app,~/github/placeframe-insta360,"
                                                    "~/github/jcl5m1/discord_agent").split(",") if r]
MACHINE = socket.gethostname()
FRESH = 180  # seconds: the idle monitor's snapshot is used while it is this new


def _jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        for r in rows:
            f.write(json.dumps(r, separators=(",", ":")) + "\n")


def load_state(path: Path) -> rules.CoordState:
    try:
        return rules.CoordState.from_dict(json.loads(path.read_text()))
    except (OSError, ValueError):
        return rules.CoordState()


def save_state(path: Path, st: rules.CoordState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(st.to_dict()))
    tmp.replace(path)


def live_snapshot(now: float | None = None, s: Settings = SETTINGS) -> Snapshot:
    now = time.time() if now is None else now
    feed = Feed(load_events(str(DATA / "worklog.db")))
    feed.upto(now + 1)
    try:
        idle = json.loads((DATA / "idle" / "idlemon.json").read_text())
    except (OSError, ValueError):
        idle = {}
    if now - idle.get("t", 0) > FRESH:
        idle = {}  # stale: no agents (the coordinator dispatches nothing on old facts)
    agents = agents_from_idlemon(idle, feed.wl, config.WORKLOG_TOPIC_ALIASES)
    jobs = linked_job_changes(str(DATA / "idle" / "linkjobs.json"), now)
    working = working_items(idle, now)
    # The covered machines' agents, linked jobs and working subagents, from their bots' "agents" events (#1811).
    # A view older than remote_fresh_min: the machine is offline (its agents get no dispatch).
    local = machine_key(MACHINE)
    views = {m: v for m, v in feed.wl.machine_views.items()
             if m in s.machines and m != local and now - v["at"] < s.remote_fresh_min * 60}
    for name, g in agents_from_views(feed.wl, views, config.WORKLOG_TOPIC_ALIASES).items():
        agents.setdefault(name, g)
    for v in views.values():
        for n, t in v["jobs"].items():
            jobs[n] = max(jobs.get(n, 0), t)
        for n in v["working"]:
            working[n] = now
    # Commits that name an item: the known repositories and the repositories of all local worktrees; file changes:
    # the worktrees of the items claimed on this machine (#2313).
    wts = worktrees(list(s.worktree_roots))
    repos = REPOS + [p for paths in wts.values() for p in paths]
    mine = {t.num for t in feed.wl.tasks.values() if t.status == "claimed" and t.owner
            and machine_key(feed.wl.machine_of(t.owner) or MACHINE) == local}
    return Snapshot(now, feed.wl, agents,
                    feed.last_real, feed.first_real, feed.worker_real, feed.releases,
                    jobs=jobs, commits=commit_refs(repos), working=working, last_worker=feed.last_worker,
                    files=worktree_changes(mine, list(s.worktree_roots), now),
                    remote=agents_elsewhere(feed.wl, agents, MACHINE, now, s.remote_seen_h * 3600,
                                            config.WORKLOG_TOPIC_ALIASES),
                    machine=local, views=views, machine_seen=machines_seen(feed.wl))


# ------------------------------------------------------------------ what the current logic did

def current_logic(events: list[tuple[int, dict]], t0: float, t1: float) -> dict[int, list[str]]:
    """item -> what the harness and the source scripts did with it in [t0, t1): dispatch claims, harness
    releases, "is yours" messages, check-in reminders (the logic the coordinator replaces)."""
    out: dict[int, list[str]] = collections.defaultdict(list)
    for eid, ev in events:
        t = event_time(eid)
        if t < t0:
            continue
        if t >= t1:
            break
        n, op, by, text = ev.get("task"), ev.get("op"), str(ev.get("by", "")), str(ev.get("text", ""))
        if not isinstance(n, int):
            continue
        if op == "claim" and text.strip() == DISPATCHED_TEXT:
            out[n].append(f"dispatch->{by}")
        elif op == "release" and (ev.get("harness") or by.startswith("harness@")):
            out[n].append("harness release")
        elif op == "send" and ("is yours" in text or "start a subagent" in text.lower()):
            out[n].append(f"send->{ev.get('to')}")
        elif op == "add" or (op == "claim" and by.count("/sub-")):
            out[n].append(f"{op} by {by}")
    return out


# ------------------------------------------------------------------ act mode

def wl_call(argv: list[str], worker: str) -> str:
    token = os.environ.get("WORKLOG_TOKEN") or (DATA / "worklog_token").read_text().strip()
    req = urllib.request.Request(os.environ.get("WORKLOG_URL", "http://127.0.0.1:8091") + "/wl",
                                 data=json.dumps({"argv": argv, "worker": worker}).encode(),
                                 headers={"Content-Type": "application/json", "X-Worklog-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            out = json.load(resp)
    except urllib.error.HTTPError as e:  # a refused command answers with an error status and the reason
        out = json.load(e)
    return ("" if out.get("ok") else "refused: ") + str(out.get("text", ""))


def dispatch_text(nums: list[int], snap: Snapshot, agent: str) -> str:
    lines = [f"[Coordinator: {len(nums)} work item(s) for you] Start one subagent per item now (cap "
             f"{SETTINGS.subagent_cap} on this machine). Each subagent claims its item first "
             f"(`wl claim N --as {agent}/sub-N`); that claim is the ack."]
    for n in nums:
        t = snap.wl.tasks[n]
        lines.append(f"- #{n} (p{t.prio}) {t.title[:160]}")
    lines.append("Progress is notes, real check-ins, commits that name #N or \"work item N\", file changes in a "
                 "worktree <repo>-wt-N, or a linked job (`wl link`); heartbeats are not progress. Not yours: "
                 "`wl pass N \"why\"`.")
    return "\n".join(lines)


def to_wl(a: rules.Action, snap: Snapshot) -> list[list[str]]:
    """The `wl` commands of one action (act mode)."""
    n = str(a.task)
    if a.kind in ("dispatch", "resend", "reassign"):
        return [["send", a.agent, dispatch_text(a.tasks or [a.task], snap, a.agent), "--task", n]]
    if a.kind == "nudge":
        return [["send", a.agent, f"#{n}: {a.why}. Note what you did (wl note {n} ...) or release it.", "--task", n]]
    if a.kind == "warn":
        return [["send", a.agent, f"#{n}: {a.why}. To keep it: note what you did (wl note {n} ...), commit with "
                                  f"'work item {n}' in the subject, or link the job you wait for (wl link {n} ...). "
                                  f"Not working on it: release it.", "--task", n]]
    if a.kind == "park":
        return [["send", a.agent, f"#{n}: {a.why}.", "--task", n]]
    if a.kind == "release":
        return [["release", n, "--force", f"coordinator: {a.why}"]]
    if a.kind == "duplicate":
        return [["note", str(a.tasks[0]), f"coordinator: #{n} is a duplicate of this item ({a.why})"],
                ["drop", n, "--force", f"coordinator: duplicate of #{a.tasks[0]} ({a.why})"]]
    if a.kind == "unblock":
        return [["reopen", n], ["note", n, f"coordinator: {a.why}"]]
    if a.kind in ("dup_flag", "dep_missing", "block_no_ask"):
        return [["note", n, f"coordinator: {a.why}"]]
    if a.kind == "escalate":
        return [["send", a.agent, f"[Coordinator escalation] {a.why}"] + (["--task", n] if a.task else [])]
    return []


def cover_text(s: Settings, local: str) -> str:
    """The coordinator lease's "why": the machines it covers (worklog.COORD_COVER_RE reads it on each bot)."""
    act = [local] + sorted(m for m, mode in s.machines.items() if mode == "act" and m != local)
    shadow = sorted(m for m, mode in s.machines.items() if mode == "shadow" and m != local)
    return ("worklog coordinator (#1811): act on " + ",".join(act)
            + (f"; shadow on {','.join(shadow)}" if shadow else ""))


def hold_lease(snap: Snapshot, s: Settings) -> tuple[bool, str]:
    """Take or renew the coordinator lease (worklog.COORD_LEASE): one coordinator acts, and the lease tells the
    covered machines' bots to post their agent view and (act) to stand down. (acts, why not): False when another
    coordinator holds the lease, or the worklog refused it."""
    me = f"coordinator@{MACHINE}"
    why = cover_text(s, snap.machine or machine_key(MACHINE))
    held = snap.wl.live_lease(COORD_LEASE, snap.now)
    if held and held.owner != me:
        return False, f"{held.owner} holds {COORD_LEASE}"
    if held and held.why == why and held.expires - snap.now > s.lease_renew_s:
        return True, ""
    out = wl_call(["lease", COORD_LEASE, "--ttl", str(int(s.lease_ttl_s)), "--why", why], me)
    return (False, out) if out.startswith("refused") else (True, "")


# ------------------------------------------------------------------ commands

def tick(mode: str, s: Settings = SETTINGS) -> dict:
    now = time.time()
    snap = live_snapshot(now, s)
    st = load_state(OUT / "state.json")
    actions, cap = rules.decide(snap, st, s)
    m = rules.metrics(snap, st, s, cap)
    events = load_events(str(DATA / "worklog.db"))
    did = current_logic(events, now - 120, now + 1)
    act = mode == "act" and os.environ.get("COORD_ACT") == "1"
    passive = ""
    if act:
        try:
            act, passive = hold_lease(snap, s)
        except Exception as e:  # noqa: BLE001 - no lease: post nothing this tick
            act, passive = False, f"lease: {e}"
    m["passive"] = passive or None

    def row_mode(a: rules.Action) -> str:
        return "shadow" if a.mode == "shadow" else "passive" if passive else mode

    rows = [{"t": round(now), **a.to_dict(), "mode": row_mode(a), "current": did.get(a.task, [])} for a in actions]
    posted = []
    if act:
        for a in actions:
            if a.mode == "shadow":
                continue  # a machine in shadow mode: its bot still dispatches and releases (#1811)
            for argv in to_wl(a, snap):
                try:
                    posted.append(wl_call(argv, f"coordinator@{MACHINE}")[:200])
                except Exception as e:  # noqa: BLE001 - one failed post must not stop the tick
                    posted.append(f"error: {e}")
    _jsonl(OUT / "shadow.jsonl", rows)
    _jsonl(OUT / "metrics.jsonl", [m])
    (OUT / "capacity.json").write_text(json.dumps({"t": round(now), "agents": cap, "metrics": m}, indent=1))
    save_state(OUT / "state.json", st)
    return {"actions": rows, "metrics": m, "posted": posted}


class Sources:
    """The other progress sources at a past time, for the replay (#2313): commits that name an item (commit time),
    file changes in the local worktrees (the mtimes of today's changed files: a file changed again later shows
    only its last change, so this is on the safe side) and linked jobs (active from the link event to the end
    that data/idle/linkjobs.json shows). The working subagents of the past are not known (no history)."""

    def __init__(self, events: list[tuple[int, dict]], start: float, end: float, s: Settings):
        wts = worktrees(list(s.worktree_roots))
        self.log = commit_log(REPOS + [p for paths in wts.values() for p in paths], (end - start) / 3600 + 24)
        self.ftimes = {n: sorted(t for p in paths for t in worktree_file_times(p)) for n, paths in wts.items()}
        try:
            jobs = json.loads((DATA / "idle" / "linkjobs.json").read_text()).get("jobs", {})
        except (OSError, ValueError):
            jobs = {}
        linked: dict[str, float] = {}
        for eid, ev in events:
            if ev.get("op") == "link" and isinstance(ev.get("task"), int):
                linked.setdefault(f"{ev['task']}|{ev.get('kind')}|{ev.get('target')}", event_time(eid))
        self.jobs: list[tuple[int, float, float]] = []  # (item, linked at, ended at or inf)
        for k, rec in jobs.items():  # the one active-job rule (harness/progress.py, #2328)
            if k in linked and not rec.get("missing"):
                self.jobs.append((rec["task"], linked[k], float("inf") if job_active(rec)
                                  else float(rec.get("changed") or 0)))

    def at(self, t: float) -> dict:
        files = {}
        for n, times in self.ftimes.items():
            past = [x for x in times if x <= t]
            if past:
                files[n] = past[-1]
        jobs: dict[int, float] = {}
        for n, a, b in self.jobs:
            if a <= t:
                jobs[n] = max(jobs.get(n, 0.0), min(t, b))
        return {"commits": commits_upto(self.log, t), "files": files, "jobs": jobs}


def replay(days: float, step: float, s: Settings = SETTINGS, end: float | None = None,
           sources: bool = False) -> dict:
    """The rules over the worklog history: a tick each `step` seconds, agents from the idle-check samples.
    No effects: what the coordinator would have done, and when, next to what happened. sources=True: also the
    commits, worktree file changes and linked jobs of that time (Sources)."""
    end = time.time() if end is None else end
    start = end - days * 86400
    events = load_events(str(DATA / "worklog.db"))
    src = Sources(events, start, end, s) if sources else None
    samples = []
    for path in sorted(glob.glob(str(DATA / "idle" / "20*.jsonl"))):
        with open(path) as f:
            for line in f:
                try:
                    x = json.loads(line)
                except ValueError:
                    continue
                if start - 600 <= x.get("t", 0) <= end:
                    samples.append(x)
    feed = Feed(events)
    st = rules.CoordState()
    first_dispatch: dict[int, float] = {}
    counts = collections.Counter()
    si = 0
    t = start
    rows = []
    while t <= end:
        feed.upto(t)
        while si + 1 < len(samples) and samples[si + 1]["t"] <= t:
            si += 1
        sample = samples[si] if samples and samples[si]["t"] <= t else {"agents": []}
        snap = Snapshot(t, feed.wl, agents_from_sample(sample, feed.wl, feed.worker_real, t, s.busy_s,
                                                       config.WORKLOG_TOPIC_ALIASES),
                        feed.last_real, feed.first_real, feed.worker_real, feed.releases,
                        last_worker=feed.last_worker, **(src.at(t) if src else {}))
        actions, cap = rules.decide(snap, st, s, followups=False)
        for a in actions:
            counts[a.kind] += 1
            for n in (a.tasks if a.kind == "dispatch" else []):
                if n not in first_dispatch:
                    task = feed.wl.tasks[n]
                    first_dispatch[n] = (t, t - (task.open_since or task.created))
            rows.append({"t": round(t), **a.to_dict()})
        t += step
    feed.upto(end)
    # Dispatch time vs the first real agent work that happened, per item.
    gains = []
    for n, (d, waited) in first_dispatch.items():
        fr = feed.first_real.get(n)
        if fr and fr > d:
            gains.append((n, (fr - d) / 60, waited / 60))
    gains.sort(key=lambda g: -g[1])
    return {"window": [start, end], "step": step, "counts": dict(counts),
            "dispatched_items": len(first_dispatch),
            "earlier_than_actual": {"items": len(gains), "over_15_min": sum(g[1] > 15 for g in gains),
                                    "hours_total": round(sum(g[1] for g in gains) / 60, 1),
                                    "median_min": round(gains[len(gains) // 2][1], 1) if gains else None,
                                    "top": [{"task": n, "min_earlier": round(m), "min_after_ready": round(w)}
                                            for n, m, w in gains[:8]]},
            "rows": rows}


def compare(hours: float) -> str:
    rows = []
    try:
        with open(OUT / "shadow.jsonl") as f:
            rows = [json.loads(x) for x in f]
    except OSError:
        pass
    now = time.time()
    since = now - hours * 3600
    rows = [r for r in rows if r["t"] >= since]
    by = collections.Counter(r["kind"] for r in rows)
    events = load_events(str(DATA / "worklog.db"))
    feed = Feed(events)
    feed.upto(now + 1)
    lines = [f"{len(rows)} shadow actions in {hours:g} h: " + ", ".join(f"{k} {v}" for k, v in by.most_common())]
    # Each item once (its first shadow action of each kind), next to what the current logic did in the 2 h after
    # it and when the first real agent work on it came.
    seen = set()
    earlier = []
    for r in rows:
        key = (r["kind"], r.get("task"))
        if key in seen:
            continue
        seen.add(key)
        n = r.get("task")
        did = current_logic(events, r["t"] - 60, r["t"] + 7200).get(n, []) if isinstance(n, int) else []
        fr = feed.first_real.get(n) if isinstance(n, int) else None
        work = [t for t, _ in [feed.last_real.get(n, (0, ""))] if t]
        if r["kind"] == "dispatch" and fr and fr > r["t"]:
            earlier.append((fr - r["t"]) / 60)
        lines.append(f"{time.strftime('%m-%d %H:%M', time.localtime(r['t']))} {r['kind']:12} #{n} "
                     f"{r.get('agent', '')[:30]} {r.get('why', '')[:70]} | current: {', '.join(did[:3]) or '-'}"
                     + (f" | first agent work {time.strftime('%H:%M', time.localtime(fr))}" if fr else "")
                     + (f" | last work {time.strftime('%H:%M', time.localtime(work[0]))}" if work else ""))
    if earlier:
        earlier.sort()
        lines.insert(1, f"dispatches before the first real agent work: {len(earlier)}, median "
                        f"{earlier[len(earlier) // 2]:.0f} min earlier")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="wlcoord")
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("tick")
    t.add_argument("--mode", choices=("shadow", "act"), default="shadow")
    r = sub.add_parser("replay")
    r.add_argument("--days", type=float, default=4)
    r.add_argument("--step", type=float, default=300)
    r.add_argument("--json")
    r.add_argument("--sources", action="store_true", help="also commits, worktree file changes and linked jobs")
    c = sub.add_parser("compare")
    c.add_argument("--hours", type=float, default=24)
    a = ap.parse_args(argv)
    if a.cmd == "tick":
        res = tick(a.mode)
        print(json.dumps({"metrics": res["metrics"], "actions": len(res["actions"])}))
        for row in res["actions"]:
            print(json.dumps(row)[:300])
    elif a.cmd == "replay":
        res = replay(a.days, a.step, sources=a.sources)
        if a.json:
            Path(a.json).write_text(json.dumps(res, indent=1))
        print(json.dumps({k: v for k, v in res.items() if k != "rows"}, indent=1))
    else:
        print(compare(a.hours))
    return 0


if __name__ == "__main__":
    sys.exit(main())
