"""Idle checker: how many agents are idle and how many work items wait (health telemetry).

The bot's health loop calls Watcher.tick() once per minute.

- SAMPLE (each minute): one JSON line in data/idle/<month>.jsonl. For each agent this bot runs: its state
  (busy, background = its turn only waits for subagents, idle, limit = waits for the usage limit,
  dormant = its channel was not used lately, stopped), idle seconds, the ready work items in its
  topics, its claims, and why the harness does not offer it work now. For the worklog: the counts of
  open, ready, claimed and blocked work items, the to-do (blocked on the user), lapsed claims; the
  topics with ready work items and how many agents (any machine) take each; each claim and the age of
  its last real check-in. No message text or secrets.
- ANALYZE (every WINDOW minutes, over the last WINDOW samples): see analyze(). The result goes to
  data/idle/report-latest.json (and .txt); each analysis is a line in data/idle/reports.jsonl.
- REPORT: notable findings go in one short message to the health agent's channel (a post, no agent
  turn; also with WORKLOG_CHANNEL_ECHO off), together with the idle monitor's alerts
  (harness/idlemon.py, which also acts on idle claims and unclaimed work items). The same finding
  is not sent again for REPEAT seconds (TODO_REPEAT for the to-do).
- ACT: when the offer gap (worklog_service.OFFER_GAP) was the only reason an idle agent got no offer
  for ready work in its topics, the gap is cleared, so the next duty check (within a minute) offers
  it the best ready work item through the normal offer path.

`bin/idle-report` shows the latest analysis and the last samples.
"""

from __future__ import annotations

import json
import logging
import time
from collections import Counter
from pathlib import Path

from . import config
from .worklog import (CHECKIN_EVERY, HEARTBEAT_TEXT, Worklog, norm_topic, topic_keys, topic_leaf,  # noqa: F401
                      topic_matches)

log = logging.getLogger("idlewatch")

DIR: Path = config.DATA_DIR / "idle"
EVERY = 60  # seconds between samples
WINDOW = 30  # samples (minutes) in one analysis; also the minutes between analyses
MIN_SAMPLES = 20  # analyze only with at least this many samples in the window (not just after a restart)
IDLE_MIN = 20  # minutes an agent is idle with ready work in its topics before it is a finding
BUSY_MIN = 28  # minutes busy in the window (with a growing ready queue) for an overloaded agent
STALE_MIN = 5  # minutes a claim must be stale in the window before it is a finding
HEARTBEAT_STALE = 3600  # seconds a claim lives only on automatic heartbeats before it is stale
SUB_ORPHAN_MIN = 10  # minutes a subagent holds a claim while its agent has no turn
TODO_OLD = 24 * 3600  # a work item blocked on the user this long is a finding
REPEAT = 2 * 3600  # do not send the same finding again within this time
TODO_REPEAT = 24 * 3600  # ... for the to-do finding
NO_TOPIC = "(no topic)"
SHOW = 5  # work item numbers kept per list in a sample
MESSAGE_FINDINGS = 6  # findings shown in one Discord message (all are in the report)
TAIL_BYTES = 2_000_000  # recent() reads at most this much of the end of a month file

IDLE_STATES = ("idle", "background")  # the states the harness offers work in

# Why the harness does not offer an agent work now (the "block" field of a sample).
BLOCKS = {
    "": "an offer was due, but none was made (check the duty loop and WAKE_LIMIT)",
    "gap": "the offer gap (one offer per agent per OFFER_GAP) held the offer back",
    "claim": "it holds a claim, so it gets no offer",
    "quiet": "it was not idle for OFFER_AFTER in one stretch",
    "new": "the work items were too new (OFFER_NEW_AFTER)",
    "offered": "the work items were offered to another agent (OFFER_WAIT)",
    "off": "offers are off (WORKLOG_OFFERS=0)",
}
# With dispatch on, the coordinator's reasons (coordinator.REASONS) replace "claim" and "gap".
from .coordinator import REASONS as _REASONS  # noqa: E402

BLOCKS.update(_REASONS)


# ------------------------------------------------------------------ sampling

def _real_checkin(task, now: float) -> tuple[float, bool]:
    """(seconds since the owner's last check-in that is not an automatic heartbeat, heartbeat now)."""
    if task.progress != HEARTBEAT_TEXT:
        return now - task.checkin_at, False
    since = task.checkin_at
    for at, by, text in reversed(task.notes):  # the start of the trailing run of heartbeats
        if not text.startswith("[check-in]"):
            continue
        if HEARTBEAT_TEXT not in text:
            break
        since = at
    return now - since, True


def _blocked_at(task) -> float:
    return next((at for at, _, text in reversed(task.notes) if text.startswith("[blocked]")), task.updated)


def _topic(state: Worklog, topic: str) -> str:
    return state.topic_path(topic) if topic else NO_TOPIC


def sample(service, agents: list[dict], now: float | None = None) -> dict:
    """One sample. service: the WorklogService (state, my_workers, live_workers, machine, _offered,
    _offers). agents: [{"worker", "state", "idle"}] for each instance this bot runs (see bot.py)."""
    from .worklog_service import OFFER_AFTER, OFFER_GAP, OFFER_NEW_AFTER, OFFER_WAIT

    now = time.time() if now is None else now
    state: Worklog = service.state
    parents = state.topic_parents
    aliases = config.WORKLOG_TOPIC_ALIASES
    live = service.live_workers()
    existing = [w for w, rec in state.workers.items()
                if rec.bot and "/" not in w and not state.is_gone(w, now, live, service.machine)]
    keys = {w: topic_keys(state.workers[w], aliases) for w in existing}
    tasks = list(state.tasks.values())
    ready_all = state.ready(now=now)

    rows = []
    for a in agents:
        w, st = a["worker"], a["state"]
        rec = state.workers.get(w)
        mine = [t for t in state.ready(w, now) if rec and topic_matches(t.topic, keys.get(w) or topic_keys(rec, aliases),
                                                                   parents)]
        claims = [t.num for t in state.owned_by(w)]
        gap = max(0, int(OFFER_GAP - (now - service._offered.get(w, 0))))
        offerable = [t for t in mine if now - t.created >= OFFER_NEW_AFTER]
        free = [t for t in offerable if not (t.num in service._offers and service._offers[t.num][0] != w
                                             and now - service._offers[t.num][1] < OFFER_WAIT)]
        if not config.WORKLOG_OFFERS:
            block = "off"
        elif st not in IDLE_STATES:
            block = st
        elif claims:
            block = "claim"
        elif not mine:
            block = "none"
        elif gap:
            block = "gap"
        elif (a.get("idle") or 0) < OFFER_AFTER:
            block = "quiet"
        elif not offerable:
            block = "new"
        elif not free:
            block = "offered"
        else:
            block = ""
        if (config.WORKLOG_DISPATCH and mine and hasattr(service, "blocks")
                and block in ("claim", "gap", "quiet", "new", "offered", "")):
            # Dispatch ignores the agent's own claims and the offer gap: show the coordinator's reason.
            block = service.blocks.get(w, block if block in ("quiet", "new") else "")
        rows.append({"w": w, "s": st, "idle": None if a.get("idle") is None else int(a["idle"]),
                     "ready": len(mine), "first": [t.num for t in mine[:SHOW]], "claims": claims,
                     "block": block, "gap": gap})

    by_topic: dict[str, list[int]] = {}
    for t in ready_all:
        by_topic.setdefault(t.topic, []).append(t.num)
    topics = []
    for topic, nums in sorted(by_topic.items()):
        takers = [w for w in existing if topic and topic_matches(topic, keys[w], parents)]
        topics.append({"topic": _topic(state, topic), "ready": len(nums), "nums": nums[:SHOW], "agents": len(takers)})

    states = {a["w"]: a["s"] for a in rows}
    claims = []
    for t in sorted((t for t in tasks if t.status == "claimed"), key=lambda t: t.num):
        age, hb = _real_checkin(t, now)
        row = {"n": t.num, "o": t.owner, "age": int(age), "hb": hb, "lapsed": t.lapsed(now)}
        parent = t.owner.split("/")[0]
        if "/" in t.owner and parent in states:
            row["parent"] = states[parent]
        claims.append(row)

    finished = {"done", "dropped"}
    todo = [t for t in tasks if t.status == "blocked"
            and not any(n in state.tasks and state.tasks[n].status not in finished for n in t.after)]
    oldest = min(todo, key=_blocked_at, default=None)
    count = Counter(t.status for t in tasks)
    return {
        "t": int(now),
        "agents": rows,
        "wl": {"open": count["open"], "ready": len(ready_all), "claimed": count["claimed"],
               "blocked": count["blocked"], "todo": len(todo),
               "todo_oldest": oldest.num if oldest else None,
               "todo_age": int(now - _blocked_at(oldest)) if oldest else 0,
               "stale": sum(t.lapsed(now) for t in tasks)},
        "topics": topics,
        "claims": claims,
    }


# ------------------------------------------------------------------ storage

def _month_file(t: float, d: Path) -> Path:
    return d / f"{time.strftime('%Y-%m', time.localtime(t))}.jsonl"


def append(s: dict, d: Path | None = None) -> None:
    d = d or DIR
    d.mkdir(parents=True, exist_ok=True)
    with open(_month_file(s["t"], d), "a") as f:
        f.write(json.dumps(s, separators=(",", ":")) + "\n")


def recent(now: float, minutes: int = WINDOW, d: Path | None = None) -> list[dict]:
    """The samples of the last `minutes`, oldest first (reads the end of this and last month's files)."""
    d = d or DIR
    out = []
    for path in sorted({_month_file(now - minutes * 60, d), _month_file(now, d)}):
        try:
            with open(path, "rb") as f:
                size = f.seek(0, 2)
                start = max(0, size - TAIL_BYTES)
                f.seek(start)
                lines = f.read().decode(errors="replace").splitlines()
                if start:
                    lines = lines[1:]  # the first line is cut
        except OSError:
            continue
        for line in lines:
            try:
                s = json.loads(line)
            except ValueError:
                continue
            if now - minutes * 60 < s.get("t", 0) <= now + 5:
                out.append(s)
    return sorted(out, key=lambda s: s["t"])


# ------------------------------------------------------------------ analysis

def _mins(seconds: float) -> str:
    seconds = int(seconds)
    if seconds >= 2 * 86400:
        return f"{seconds // 86400} days"
    if seconds >= 3 * 3600:
        return f"{seconds // 3600} h"
    return f"{seconds // 60} min"


def analyze(samples: list[dict], now: float | None = None) -> dict:
    """Findings over the samples (one per minute, oldest first). Each finding: kind, key (for the repeat
    limit), text, suggest (what to do), and for "idle": worker, act ("early-offer" when the offer gap was
    the only cause)."""
    now = time.time() if now is None else now
    n = len(samples)
    report = {"t": int(now), "samples": n, "from": samples[0]["t"] if samples else None,
              "to": samples[-1]["t"] if samples else None, "findings": [], "summary": {}}
    if n < MIN_SAMPLES:
        report["note"] = f"only {n} samples in the window (at least {MIN_SAMPLES} needed): no analysis"
        return report
    last = samples[-1]
    states = Counter(a["s"] for s in samples for a in s["agents"])
    report["summary"] = {
        "agent_minutes": dict(states),
        "avg_idle_agents": round(sum(sum(a["s"] in IDLE_STATES for a in s["agents"]) for s in samples) / n, 1),
        "avg_busy_agents": round(sum(sum(a["s"] == "busy" for a in s["agents"]) for s in samples) / n, 1),
        "avg_ready": round(sum(s["wl"]["ready"] for s in samples) / n, 1),
        "avg_claimed": round(sum(s["wl"]["claimed"] for s in samples) / n, 1),
        "open": last["wl"]["open"], "ready": last["wl"]["ready"], "claimed": last["wl"]["claimed"],
        "blocked": last["wl"]["blocked"], "todo": last["wl"]["todo"],
    }
    findings = report["findings"]
    workers = sorted({a["w"] for s in samples for a in s["agents"]})

    # 1. Idle agents while ready work waited in their topics.
    for w in workers:
        rows = [a for s in samples for a in s["agents"] if a["w"] == w]
        waiting = [a for a in rows if a["s"] in IDLE_STATES and a["ready"] >= 1]
        if len(waiting) < IDLE_MIN:
            continue
        causes = Counter(a["block"] for a in waiting)
        cause, _ = causes.most_common(1)[0]
        nums = waiting[-1]["first"]
        why = "; ".join(f"{BLOCKS.get(c, c)} ({m} min)" for c, m in causes.most_common())
        f = {"kind": "idle", "key": f"idle:{w}", "worker": w, "minutes": len(waiting),
             "ready": waiting[-1]["ready"], "causes": dict(causes),
             "text": (f"{w} was idle {len(waiting)} of {n} min while {waiting[-1]['ready']} ready work item(s) "
                      f"waited in its topics ({', '.join(f'#{x}' for x in nums)}). Cause: {why}."),
             "suggest": f'offer #{nums[0]} to {w} now: wl send {w} "Please take #{nums[0]}: wl claim {nums[0]}"'}
        if cause == "gap" and set(causes) <= {"gap", "quiet"}:
            f["act"] = "early-offer"
            f["suggest"] = ("the harness clears the offer gap now, so it offers the work in the next minute. "
                            "OFFER_GAP (60 min) is too long while work waits: consider a shorter gap when "
                            "the agent did not pass on its last offer")
        elif cause == "claim":
            held = waiting[-1]["claims"]
            f["suggest"] = (f"ask {w} to finish or release {', '.join(f'#{x}' for x in held)} "
                            f"(wl release <id>), or to give it to a subagent")
        findings.append(f)

    # 2. Ready work items in topics that no agent takes, for the whole window.
    seen = Counter(t["topic"] for s in samples for t in s["topics"] if t["ready"] and not t["agents"])
    for topic, m in sorted(seen.items()):
        if m < n:
            continue
        t = next(x for x in last["topics"] if x["topic"] == topic)
        nums = ", ".join(f"#{x}" for x in t["nums"])
        if topic == NO_TOPIC:
            suggest = f"give each a topic: wl topic-set {t['nums'][0]} <topic>"
            text = f"{t['ready']} ready work item(s) have no topic ({nums}), so no agent is offered them."
        else:
            suggest = (f'add the topic to an agent: wl topics <its topics>,{topic_leaf(topic)} --as <agent>, '
                       f"or move the work items to a topic an agent takes (wl topic-set)")
            text = f"topic {topic}: {t['ready']} ready work item(s) ({nums}) for {n} min, and no agent takes it."
        findings.append({"kind": "orphan-topic", "key": f"orphan:{norm_topic(topic) or 'none'}",
                         "topic": topic, "ready": t["ready"], "text": text, "suggest": suggest})

    # 3. Agents busy the whole window while their ready queue grows.
    for w in workers:
        rows = [a for s in samples for a in s["agents"] if a["w"] == w]
        busy = sum(a["s"] == "busy" for a in rows)
        if busy < BUSY_MIN or not rows or rows[-1]["ready"] <= rows[0]["ready"]:
            continue
        idle = sorted({a["w"] for a in last["agents"] if a["s"] in IDLE_STATES and not a["claims"]})
        findings.append({
            "kind": "overloaded", "key": f"busy:{w}", "worker": w, "minutes": busy,
            "text": (f"{w} was busy {busy} of {n} min, and the ready work items in its topics grew from "
                     f"{rows[0]['ready']} to {rows[-1]['ready']}."),
            "suggest": (f"ask {w} to give #{rows[-1]['first'][0]} to a background subagent"
                        + (f", or add its topic to an idle agent ({', '.join(idle[:3])}): wl topics ... --as <agent>"
                           if idle else ""))})

    # 4. Stale claims: lapsed, alive only on automatic heartbeats, or held by a subagent whose agent has no turn.
    stale, orphan = Counter(), Counter()
    for s in samples:
        for c in s["claims"]:
            if c["lapsed"] or (c["hb"] and c["age"] >= HEARTBEAT_STALE):
                stale[(c["n"], c["o"])] += 1
            if c.get("parent") in ("idle", "dormant", "stopped", "limit", "login"):
                orphan[(c["n"], c["o"])] += 1
    current = {(c["n"], c["o"]): c for c in last["claims"]}
    for (num, owner), m in sorted(stale.items()):
        c = current.get((num, owner))
        if m < STALE_MIN or c is None:
            continue
        how = "lapsed" if c["lapsed"] else "kept only by automatic heartbeats"
        findings.append({"kind": "stale-claim", "key": f"stale:{num}", "task": num, "owner": owner,
                         "text": f"#{num} held by {owner}: no real check-in for {_mins(c['age'])} ({how}).",
                         "suggest": f'wl send {owner.split("/")[0]} "Check in on #{num} or release it"'})
    for (num, owner), m in sorted(orphan.items()):
        c = current.get((num, owner))
        if m < SUB_ORPHAN_MIN or c is None or c.get("parent") not in ("idle", "dormant", "stopped", "limit", "login"):
            continue
        parent = owner.split("/")[0]
        findings.append({"kind": "sub-claim", "key": f"sub:{num}", "task": num, "owner": owner,
                         "text": f"#{num} is held by the subagent {owner}, but {parent} had no turn for {m} min.",
                         "suggest": f'wl send {parent} "Your subagent holds #{num}: continue it or release it"'})

    # 5. Work items blocked on the user for a long time.
    wl = last["wl"]
    if wl["todo"] and wl["todo_age"] >= TODO_OLD:
        findings.append({"kind": "todo", "key": "todo", "count": wl["todo"],
                         "text": (f"{wl['todo']} work item(s) wait for the user; the oldest, "
                                  f"#{wl['todo_oldest']}, for {_mins(wl['todo_age'])}."),
                         "suggest": "answer them on the worklog dashboard (Work items for you), or drop them"})

    # 6. All agents idle and nothing ready: nothing to do (no finding).
    if not findings and all(s["wl"]["ready"] == 0 for s in samples):
        report["note"] = "nothing ready to do: no finding"
    return report


def text(report: dict) -> str:
    """The report as readable text."""
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(report["t"]))
    lines = [f"Idle check {when}: {report['samples']} samples"]
    s = report.get("summary") or {}
    if s:
        lines.append(f"Agents on average: {s['avg_idle_agents']} idle, {s['avg_busy_agents']} busy. "
                     f"Work items: {s['open']} open ({s['ready']} ready, average {s['avg_ready']}), "
                     f"{s['claimed']} claimed, {s['blocked']} blocked ({s['todo']} wait for the user).")
    if report.get("note"):
        lines.append(report["note"])
    for f in report["findings"]:
        lines.append(f"- {f['text']}\n  Do: {f['suggest']}" + (f"\n  Done: {f['done']}" if f.get("done") else ""))
    if s and not report["findings"]:
        lines.append("No finding.")
    return "\n".join(lines)


# ------------------------------------------------------------------ the watcher

class Watcher:
    """Samples each minute and analyzes every WINDOW minutes; the bot's health loop calls tick()."""

    def __init__(self, d: Path | None = None, now: float | None = None):
        self.dir = d or DIR
        self.last_analysis = time.time() if now is None else now
        self._notified_path = self.dir / "notified.json"

    def _notified(self) -> dict[str, float]:
        try:
            return json.loads(self._notified_path.read_text())
        except (OSError, ValueError):
            return {}

    def due(self, findings: list[dict], now: float) -> list[dict]:
        """The findings not sent within their repeat time; marks them as sent."""
        sent = self._notified()
        out = [f for f in findings
               if now - sent.get(f["key"], 0) >= (TODO_REPEAT if f["kind"] == "todo" else REPEAT)]
        if out:
            sent.update({f["key"]: now for f in out})
            sent = {k: v for k, v in sent.items() if now - v < TODO_REPEAT}
            self.dir.mkdir(parents=True, exist_ok=True)
            self._notified_path.write_text(json.dumps(sent))
        return out

    def tick(self, service, agents: list[dict], now: float | None = None) -> str | None:
        """Sample; at each WINDOW, analyze and act. Returns the message to post, or None."""
        now = time.time() if now is None else now
        append(sample(service, agents, now), self.dir)
        if now - self.last_analysis < WINDOW * EVERY - 5:
            return None
        self.last_analysis = now
        report = analyze(recent(now, WINDOW, self.dir), now)
        new = self.due(report["findings"], now)
        for f in new:
            if f.get("act") == "early-offer" and config.WORKLOG_OFFERS:
                service._offered[f["worker"]] = 0  # the next duty check offers the work (worklog_service)
                f["done"] = "offer gap cleared: the harness offers the work within a minute"
                log.info("idle check: offer gap of %s cleared (idle with ready work)", f["worker"])
        report["sent"] = [f["key"] for f in new]
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "report-latest.json").write_text(json.dumps(report, indent=1))
        (self.dir / "report-latest.txt").write_text(text(report) + "\n")
        with open(self.dir / "reports.jsonl", "a") as f:
            f.write(json.dumps(report, separators=(",", ":")) + "\n")
        if not new:
            return None
        lines = [f"📊 **idle check** (last {report['samples']} min): {len(new)} finding(s)"]
        for f in new[:MESSAGE_FINDINGS]:
            lines.append(f"- {f['text']}\n  → {f.get('done') or f['suggest']}")
        if len(new) > MESSAGE_FINDINGS:
            lines.append(f"- and {len(new) - MESSAGE_FINDINGS} more")
        lines.append(f"-# Details: bin/idle-report ({self.dir / 'report-latest.txt'})")
        return "\n".join(lines)


# ------------------------------------------------------------------ CLI (bin/idle-report)

def table(samples: list[dict]) -> str:
    """One line per sample: agent states and work item counts."""
    head = f"{'time':5}  {'idle':>4} {'busy':>4} {'bg':>3} {'other':>5}  {'open':>4} {'ready':>5} " \
           f"{'claim':>5} {'block':>5} {'todo':>4} {'stale':>5}  idle agents with ready work"
    lines = [head]
    for s in samples:
        st = Counter(a["s"] for a in s["agents"])
        other = sum(st.values()) - st["idle"] - st["busy"] - st["background"]
        wl = s["wl"]
        waiting = ", ".join(f"{a['w'].split('@')[0]}({a['ready']}{'/' + a['block'] if a['block'] else ''})"
                            for a in s["agents"] if a["s"] in IDLE_STATES and a["ready"])
        lines.append(f"{time.strftime('%H:%M', time.localtime(s['t']))}  {st['idle']:>4} {st['busy']:>4} "
                     f"{st['background']:>3} {other:>5}  {wl['open']:>4} {wl['ready']:>5} {wl['claimed']:>5} "
                     f"{wl['blocked']:>5} {wl['todo']:>4} {wl['stale']:>5}  {waiting}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import argparse

    p = argparse.ArgumentParser(prog="idle-report", description="The idle checker's latest analysis and samples.")
    p.add_argument("-n", type=int, default=WINDOW, help="minutes of samples to show (default %(default)s)")
    p.add_argument("--now", action="store_true", help="analyze the last 30 samples now (writes nothing)")
    a = p.parse_args(argv)
    now = time.time()
    if a.now:
        print(text(analyze(recent(now, WINDOW), now)))
    else:
        try:
            print(text(json.loads((DIR / "report-latest.json").read_text())))
        except (OSError, ValueError):
            print(f"No analysis yet ({DIR / 'report-latest.json'}); the first comes {WINDOW} min after the bot starts.")
    samples = recent(now, a.n)
    print()
    print(table(samples) if samples else f"No samples in the last {a.n} min ({DIR}).")
    return 0
