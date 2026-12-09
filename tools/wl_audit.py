"""Audit of the worklog history for stalls (#1115).

Replays the worklog events (data/worklog.db, read-only) with harness.worklog.Worklog and
counts the coordination failure patterns in a time window. Also reads the bot log (WAKE_LIMIT
inbox drops) and the idle monitor samples (idle agents while ready work waited).

    python tools/wl_audit.py [--days 4] [--db data/worklog.db] [--json out.json] [--examples 3]

Each pattern gives: count, hours lost (definition in PATTERNS) and examples (work item numbers).
"""

from __future__ import annotations

import argparse
import collections
import glob
import json
import os
import re
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from harness.worklog import (DISPATCHED_TEXT, HEARTBEAT_TEXT, WAIT_RE, Worklog,  # noqa: E402
                             event_time)
from harness.worklog import same_agent as same  # noqa: E402

PATTERNS = {
    "report_no_agent": "report or dashboard problem with no agent work for >15 min after it was filed "
                       "(hours: time beyond 15 min until the first agent note/check-in/claim/done)",
    "heartbeat_only": "claim kept alive >30 min with no progress: automatic heartbeats or the same check-in line "
                      "again (hours: the stretch beyond 30 min)",
    "release_loop": "work item released by the harness 2+ times (release, re-claim, release ...) "
                    "(hours: first release to last re-claim)",
    "lost_dispatch": "harness dispatch whose claim was released with no agent activity "
                     "(the dispatch turn did nothing) "
                     "(hours: dispatch to release)",
    "inbox_drop": "a worklog message (dispatch, 'is yours', reminder, reply) left in the inbox by WAKE_LIMIT "
                  "(12 deliveries per agent per hour): no turn, no signal to the sender (bot.log)",
    "dispatch_refused": "harness dispatch that the agent passed on at once (wrong agent for the item; "
                        "a pass hides the item from that agent for good)",
    "duplicate": "two open work items for the same thing (same source key, or title words >=60% alike), "
                 "or an item closed as a duplicate (hours: overlap of the two open spans)",
    "dep_done_or_missing": "item that depends on a missing work item, or stays blocked/waiting on #N after "
                           "#N was done (hours: from the dependency's end to unblock or now)",
    "blocked_no_user_action": "item blocked without 'ACTION for you' and no open dependency "
                              "(hours: blocked time in the window)",
    "sub_lapse_while_working": "a subagent's claim released by the harness while it still worked "
                               "(same subagent re-claims or checks in within 60 min) (hours: release to re-claim)",
    "linked_job_not_progress": "a harness release or stall on an item with a linked job "
                               "(wl link) (hours: none counted, overlaps sub_lapse)",
    "deploy_collision": "notes/messages that report two deploys or builds colliding "
                        "(hours: not measured)",
    "main_behind": "notes/messages that report a shared main checkout behind origin "
                   "(hours: not measured)",
    "endless_wait": "claim whose check-ins only said it waits for >2 h (hours: beyond 2 h)",
    "idle_with_ready": "agent idle (idle monitor sample) while ready work items waited in its topics "
                       "(hours: agent-hours of such samples)",
}

REPORT_RE = re.compile(r"^(Web report|App report|Dashboard problem|\[waste:)", re.I)
DUP_RE = re.compile(r"\b(duplicate|dup of|same as #|already (covered|fixed|done) (in|by) #)", re.I)
COLLIDE_RE = re.compile(r"(deploy|build|install)[^.\n]{0,80}(collid|collision|clobber|overwr|race|at the same time|"
                        r"concurrent|in parallel with another|second deploy|two deploys)", re.I)
BEHIND_RE = re.compile(r"(main|checkout)[^.\n]{0,60}(behind origin|fell behind|was behind|not up to date|"
                       r"stale checkout|diverged)", re.I)
REF_RE = re.compile(r"#(\d{2,5})")
WORD_RE = re.compile(r"[a-z0-9]{3,}")
STOP = set("the and for with from that this into when are not its was has have all one per"
           " app web report dashboard problem map maps".split())


def load_events(db: str) -> list[tuple[int, dict]]:
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    return [(i, json.loads(j)) for i, j in c.execute("select id, json from events order by id")]


def words(title: str) -> set[str]:
    return {w for w in WORD_RE.findall(title.lower()) if w not in STOP}


class Audit:
    def __init__(self, start: float, end: float):
        self.start, self.end = start, end
        self.found: dict[str, list[dict]] = collections.defaultdict(list)
        self.ttfa: list[tuple[int, str, float]] = []  # report items: (num, source, seconds to first agent work)

    def add(self, kind: str, task: int | None, hours: float, at: float, why: str) -> None:
        self.found[kind].append({"task": task, "hours": round(max(0.0, hours), 2), "at": at, "why": why})

    def clip(self, a: float, b: float) -> float:
        """Hours of [a, b] inside the window."""
        return max(0.0, min(b, self.end) - max(a, self.start)) / 3600


def replay(events, audit: Audit) -> Worklog:
    wl = Worklog()
    first_work: dict[int, float] = {}
    added: dict[int, float] = {}
    hb_since: dict[int, tuple[float, str]] = {}  # task -> (last real progress, owner) while claimed
    wait_since: dict[int, float] = {}
    releases: dict[int, list[tuple[float, str]]] = collections.defaultdict(list)
    dispatched: dict[int, tuple[float, str]] = {}
    open_spans: dict[int, list[float]] = {}
    closed_dup: set[int] = set()
    blocked_at: dict[int, tuple[float, str]] = {}
    hb_seen: set[int] = set()  # a heartbeat (or a repeated check-in line) renewed the claim in the current stretch
    last_checkin: dict[int, str] = {}
    last_work: dict[int, float] = {}
    for eid, ev in events:
        t = event_time(eid)
        if t > audit.end:
            break
        op, by, num = ev.get("op"), ev.get("by", ""), ev.get("task")
        before = wl.tasks.get(num) if isinstance(num, int) else None
        prev_owner = before.owner if before else ""
        prev_status = before.status if before else ""
        ok, _ = wl.apply(eid, ev)
        if not ok:
            continue
        task = wl.tasks.get(num) if isinstance(num, int) else None
        if op == "add":
            task = wl.tasks[max(wl.tasks)]
            num = task.num
            added[num] = t
            open_spans[num] = [t, 0]
            if ev.get("owner"):
                hb_since[num] = (t, ev["owner"])
            continue
        if task is None:
            continue
        text = str(ev.get("text", "")).strip()
        harness = bool(ev.get("harness")) or by.startswith("harness@")
        real = False
        repeat = op == "checkin" and text == last_checkin.get(num)
        if op == "checkin":
            last_checkin[num] = text
        if op == "checkin" and (text == HEARTBEAT_TEXT or repeat) and num in hb_since:
            hb_seen.add(num)  # an automatic heartbeat, or the same line again (worklog.no_progress: not progress)
        if op == "checkin":
            if text == HEARTBEAT_TEXT or WAIT_RE.search(text) or repeat:
                if WAIT_RE.search(text) and text != HEARTBEAT_TEXT:
                    wait_since.setdefault(num, t)
            else:
                real = True
                wait_since.pop(num, None)
        elif op == "claim":
            real = text != DISPATCHED_TEXT and not harness
            if text == DISPATCHED_TEXT:
                dispatched[num] = (t, task.owner)
        elif op in ("note", "done", "block", "drop") and not harness:
            real = not text.startswith("[waste monitor]") and not text.startswith("From the dashboard banner")
        # the source script's own events right after the add (owner claim, "From N issue report(s)" note)
        # are not agent work
        if real:
            last_work[num] = t
        if op == "pass" and num in dispatched and same(dispatched[num][1], by) and t - dispatched[num][0] < 900:
            d0, who = dispatched.pop(num)
            if d0 >= audit.start:
                audit.add("dispatch_refused", num, 0, d0, f"dispatched to {who}, passed at once: {text[:80]}")
        if real and num not in first_work and not (by == task.created_by and t - added.get(num, 0) < 60):
            first_work[num] = t
            if num in added and REPORT_RE.match(task.title) and added[num] >= audit.start:
                lag = t - added[num]
                audit.ttfa.append((num, REPORT_RE.match(task.title).group(1), lag))
                if lag > 900:
                    audit.add("report_no_agent", num, (lag - 900) / 3600, added[num],
                              f"first agent work after {lag / 60:.0f} min ({task.title[:70]})")
        # heartbeat-only / endless waits: measured at the end of each stretch
        if op == "claim" and not harness:
            hb_since[num] = (t, task.owner)
        if real and num in hb_since:
            since, owner = hb_since[num]
            if t - since > 1800 and op != "claim" and num in hb_seen:
                audit.add("heartbeat_only", num, audit.clip(since + 1800, t), since,
                          f"{owner}: {(t - since) / 3600:.1f} h without real progress, claim kept")
            hb_since[num] = (t, task.owner)
            hb_seen.discard(num)
        if op in ("release", "done", "block", "drop") or (op == "claim" and prev_owner and prev_owner != by):
            if num in hb_since:
                since, owner = hb_since.pop(num)
                if t - since > 1800 and num in hb_seen:
                    audit.add("heartbeat_only", num, audit.clip(since + 1800, t), since,
                              f"{owner}: {(t - since) / 3600:.1f} h without real progress until {op}")
            if num in wait_since:
                w0 = wait_since.pop(num)
                if t - w0 > 7200:
                    audit.add("endless_wait", num, audit.clip(w0 + 7200, t), w0,
                              f"check-ins said 'waits' for {(t - w0) / 3600:.1f} h")
            hb_seen.discard(num)
            if op == "claim":
                hb_since[num] = (t, by)
        if op == "release" and harness:
            releases[num].append((t, prev_owner))
            if num in dispatched and last_work.get(num, 0) < dispatched[num][0]:
                d0, who = dispatched.pop(num)
                audit.add("lost_dispatch", num, audit.clip(d0, t), d0,
                          f"dispatched to {who}, no agent activity, released after {(t - d0) / 60:.0f} min")
            if task.links:
                audit.add("linked_job_not_progress", num, 0, t,
                          f"released from {prev_owner} with linked job {task.links[-1].get('target')}")
        if op in ("claim", "checkin", "note") and not harness and releases.get(num):
            rt, rowner = releases[num][-1]
            if rowner == by and 0 < t - rt < 3600 and rowner.count("/sub-"):
                audit.add("sub_lapse_while_working", num, audit.clip(rt, t), rt,
                          f"{rowner} released at {time.strftime('%m-%d %H:%M', time.localtime(rt))}, "
                          f"back after {(t - rt) / 60:.0f} min")
                releases[num][-1] = (rt, "")  # count once
        if op in ("done", "drop") and DUP_RE.search(text):
            closed_dup.add(num)
            ref = REF_RE.search(text)
            audit.add("duplicate", num, audit.clip(open_spans.get(num, [t])[0], t), t,
                      f"closed as duplicate{(' of #' + ref.group(1)) if ref else ''}: {text[:80]}")
        if op in ("done", "drop") and num in open_spans:
            open_spans[num][1] = t
        if op == "block":
            blocked_at[num] = (t, text)
        elif num in blocked_at and op in ("release", "done", "drop", "reopen", "claim"):
            b0, btext = blocked_at.pop(num)
            judge_block(audit, wl, task, b0, t, btext)
        for kind, rx in (("deploy_collision", COLLIDE_RE), ("main_behind", BEHIND_RE)):
            if op in ("note", "send", "done", "block", "checkin") and t >= audit.start and rx.search(text):
                audit.add(kind, num if isinstance(num, int) else None, 0, t, f"{by}: {text[:120]}")
    now = min(audit.end, time.time())
    for num, t0 in added.items():
        task = wl.tasks[num]
        if t0 >= audit.start and num not in first_work and REPORT_RE.match(task.title):
            # never touched by an agent: still open, or closed by its source (incident resolved by itself)
            lag = (now if task.status in ("open", "claimed", "blocked") else task.updated) - t0
            audit.ttfa.append((num, REPORT_RE.match(task.title).group(1) + " (no agent)", lag))
            if task.status in ("open", "claimed", "blocked") and lag > 900:
                audit.add("report_no_agent", num, audit.clip(t0 + 900, now), t0,
                          f"no agent work yet after {lag / 60:.0f} min ({task.title[:70]})")
    for num, (b0, btext) in blocked_at.items():
        task = wl.tasks[num]
        if task.status == "blocked":
            judge_block(audit, wl, task, b0, now, btext)
    for num, (since, owner) in hb_since.items():
        task = wl.tasks[num]
        if task.status == "claimed" and now - since > 1800 and num in hb_seen:
            audit.add("heartbeat_only", num, audit.clip(since + 1800, now), since,
                      f"{owner}: {(now - since) / 3600:.1f} h without real progress (still claimed)")
    for num, rel in releases.items():
        inwin = [r for r in rel if r[0] >= audit.start]
        if len(inwin) >= 2:
            audit.add("release_loop", num, audit.clip(inwin[0][0], inwin[-1][0]), inwin[0][0],
                      f"{len(inwin)} harness releases ({', '.join(sorted({o for _, o in inwin if o}))})")
    duplicates(audit, wl, added, open_spans, closed_dup)
    for task in wl.tasks.values():
        missing = [n for n in task.after if n not in wl.tasks]
        if missing and task.status in ("open", "blocked") and task.updated >= audit.start:
            audit.add("dep_done_or_missing", task.num, 0, task.updated, f"depends on missing #{missing}")
    return wl


def judge_block(audit: Audit, wl: Worklog, task, b0: float, b1: float, text: str) -> None:
    if b1 < audit.start:
        return
    deps = [n for n in task.after if n in wl.tasks]
    refs = [int(n) for n in REF_RE.findall(text) if int(n) in wl.tasks and int(n) != task.num]
    ended = [wl.tasks[n] for n in set(deps + refs)
             if wl.tasks[n].status in ("done", "dropped") and wl.tasks[n].updated < b1]
    waits_word = re.search(r"\b(after|wait|waits|until|once|depends|blocked (on|by))\b", text, re.I)
    if ended and (deps or waits_word):
        d = max(x.updated for x in ended)
        audit.add("dep_done_or_missing", task.num, audit.clip(max(d, b0), b1), b0,
                  f"blocked on #{','.join(str(x.num) for x in ended)} which ended "
                  f"{time.strftime('%m-%d %H:%M', time.localtime(d))}")
    user = re.search(r"ACTION for you|\buser\b|owner: .*human|johnny|arnab|\bD\d\b|decision", text + " " + task.title,
                     re.I)
    if not user and not any(wl.tasks[n].status not in ("done", "dropped") for n in deps):
        audit.add("blocked_no_user_action", task.num, audit.clip(b0, b1), b0, f"block text: {text[:90]}")


def duplicates(audit: Audit, wl: Worklog, added, open_spans, closed_dup) -> None:
    items = [t for t in wl.tasks.values() if t.num in added and added[t.num] >= audit.start - 86400]
    seen = set()
    for i, a in enumerate(items):
        wa = words(a.title)
        if len(wa) < 3:
            continue
        for b in items[i + 1:]:
            if a.num in closed_dup or b.num in closed_dup:
                continue
            wb = words(b.title)
            if len(wb) < 3:
                continue
            j = len(wa & wb) / len(wa | wb)
            if j < 0.6:
                continue
            sa, sb = open_spans[a.num], open_spans[b.num]
            ea, eb = sa[1] or time.time(), sb[1] or time.time()
            overlap = min(ea, eb) - max(sa[0], sb[0])
            if overlap <= 0 or (a.num, b.num) in seen:
                continue
            seen.add((a.num, b.num))
            audit.add("duplicate", b.num, audit.clip(max(sa[0], sb[0]), min(ea, eb)), sb[0],
                      f"same as #{a.num} (title words {j:.0%} alike)")


def wake_drops(log_dir: str, audit: Audit) -> None:
    rx = re.compile(r"^(\S+ \S+),\d+ .*worklog: (\S+) has had \d+ deliveries this hour; message left in inbox")
    for path in sorted(glob.glob(os.path.join(log_dir, "bot.log*"))):
        with open(path, errors="replace") as f:
            for line in f:
                m = rx.match(line)
                if not m:
                    continue
                t = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
                if audit.start <= t <= audit.end:
                    audit.add("inbox_drop", None, 0, t, f"WAKE_LIMIT: message to {m.group(2)} left in inbox")


def idle_samples(idle_dir: str, audit: Audit) -> dict:
    """Agent-minutes idle while ready work waited in the agent's topics (idle monitor samples, ~60 s)."""
    per_agent = collections.Counter()
    blocks = collections.Counter()
    longest: dict[str, tuple[float, float]] = {}
    run: dict[str, float] = {}
    any_idle_ready = 0
    samples = 0
    prev_t = None
    for path in sorted(glob.glob(os.path.join(idle_dir, "20*.jsonl"))):
        with open(path) as f:
            for line in f:
                try:
                    s = json.loads(line)
                except ValueError:
                    continue
                t = s.get("t", 0)
                if not (audit.start <= t <= audit.end):
                    continue
                dt = min(120, t - prev_t) if prev_t else 60
                prev_t = t
                samples += 1
                hit = False
                for a in s.get("agents", []):
                    w = a.get("w")
                    if a.get("s") in ("idle", "background") and a.get("ready", 0) > 0:
                        per_agent[w] += dt
                        blocks[a.get("block") or "?"] += dt
                        hit = True
                        run.setdefault(w, t)
                    elif w in run:
                        r0 = run.pop(w)
                        if t - r0 > longest.get(w, (0, 0))[1] - longest.get(w, (0, 0))[0]:
                            longest[w] = (r0, t)
                if hit:
                    any_idle_ready += dt
    for w, sec in per_agent.items():
        r = longest.get(w)
        audit.add("idle_with_ready", None, sec / 3600, r[0] if r else audit.start,
                  f"{w}: {sec / 3600:.1f} h idle while ready work waited"
                  + (f"; longest stretch {(r[1] - r[0]) / 3600:.1f} h from "
                     f"{time.strftime('%m-%d %H:%M', time.localtime(r[0]))}" if r else ""))
    return {"samples": samples, "wall_hours_with_idle_and_ready": round(any_idle_ready / 3600, 1),
            "block_reason_hours": {k: round(v / 3600, 1) for k, v in blocks.most_common()}}


def ttfa_stats(audit: Audit) -> dict:
    """Time to first agent work per source: count, median and 90th percentile minutes, share over 15 min."""
    by: dict[str, list[float]] = collections.defaultdict(list)
    for _, src, lag in audit.ttfa:
        by[re.sub(r" \(.*?\)$", "", src) if "no agent" not in src else src].append(lag / 60)
    out = {}
    for src, v in sorted(by.items()):
        v.sort()
        out[src] = {"n": len(v), "median_min": round(v[len(v) // 2], 1), "p90_min": round(v[int(len(v) * 0.9)], 1),
                    "over_15_min": sum(x > 15 for x in v)}
    return out


def main(argv=None) -> int:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=4)
    ap.add_argument("--end", type=float, default=time.time())
    ap.add_argument("--data", default=os.environ.get("WL_AUDIT_DATA", os.path.join(root, "data")))
    ap.add_argument("--json")
    ap.add_argument("--examples", type=int, default=3)
    a = ap.parse_args(argv)
    audit = Audit(a.end - a.days * 86400, a.end)
    replay(load_events(os.path.join(a.data, "worklog.db")), audit)
    wake_drops(os.path.join(a.data, "logs"), audit)
    extra = idle_samples(os.path.join(a.data, "idle"), audit)
    out = {"window": [audit.start, audit.end], "patterns": {}, "idle": extra, "ttfa": ttfa_stats(audit)}
    for kind, desc in PATTERNS.items():
        rows = audit.found.get(kind, [])
        items = sorted({r["task"] for r in rows if r["task"]})
        ex = sorted(rows, key=lambda r: -r["hours"])[:a.examples]
        out["patterns"][kind] = {"desc": desc, "count": len(rows), "items": len(items),
                                 "hours": round(sum(r["hours"] for r in rows), 1), "examples": ex}
        print(f"{kind:26} count {len(rows):4}  items {len(items):3}  hours {sum(r['hours'] for r in rows):7.1f}")
        for r in ex:
            print(f"    #{r['task']} {r['hours']:.1f} h  {r['why']}")
    print("idle:", json.dumps(extra))
    print("time to first agent:", json.dumps(out["ttfa"]))
    if a.json:
        with open(a.json, "w") as f:
            json.dump({**out, "rows": audit.found}, f, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
