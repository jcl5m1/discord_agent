"""Idle monitor: idle seconds of each agent and subagent, unclaimed time of each open work item,
and the actions when a limit is passed (placeframe request 12-08).

Terms: an agent is a harness session (placeframe, harness-2, ...). A subagent is a background helper
that an agent started (`agent/sub-x` in the worklog). Working and idle follow real activity.

MEASURE (each minute, from the bot's health loop; the result is data/idle/idlemon.json, which
`wl agents` and the dashboard show):
- idle_s of an agent: seconds since its last real activity: provider output of its running
  turn (a tool call or text), the end of its last turn, or a real worklog event
  (worklog.is_activity: not a heartbeat, not a "waits" check-in, not a dispatch claim).
  An agent whose turn only waits for its subagents is idle (its subagents can work).
- idle_s of a subagent: seconds since its last real worklog event (`--as agent/sub-x`). The
  Claude task output files of the agent's session (only their times are read, never their content)
  tell how many subagents write now; they cannot tell which one. When more files change now than
  named subagents work, the extra ones count first as the named subagents with the newest worklog
  activity ("task file"), then as "(unnamed)" subagents.
- unclaimed_s of an open work item: seconds since it was created, released or reopened, or since
  the last work item it waits for was done (Task.open_since), or since its "not before" time
  (`wl defer`; a deferred item is not ready). A claim stops the clock.
- idle_s of a claim (claimed but idle): seconds since the last real progress on that work item
  (worklog.no_progress: a note, a new check-in that does not say it waits). When the holder holds
  only this one claim, the holder's own activity counts as progress too. A linked job of the work item
  (`wl link N --unit U | --job ID | --watch FILE`, harness/linkjobs.py) that is active is progress now;
  a linked job that ended (or a watched file that stalled) counts from its last change (harness/progress.py,
  the rule that the worklog coordinator and the worklog stall check use too, #2328).

ACT (IDLEMON on; the limits are in config.py, IDLEMON_*):
1. A claim of this bot's agent (or its subagent) idle for IDLEMON_CLAIM_IDLE_MIN: one prompt to the
   agent (one message for all its idle claims). After IDLEMON_CLAIM_GRACE_MIN more with no progress:
   the claim is released, and the agent and the work item's creator get a note. Except: a claim whose
   holder keeps checking in that it waits (kind "waits", the claim not lapsed) is kept, not released —
   the hold is deliberate (a window, a dependency). The agent gets one message per such claim; the
   release happens when the holder stops checking in and the claim lapses (#1188).
2. A ready work item in a topic of this bot's agents, unclaimed for longer than the limit of its
   priority (IDLEMON_P1/P2/P3_UNCLAIMED_MIN), that the dispatcher (coordinator.plan) did not give
   out: when an agent of its topic can run subagents and has a free subagent slot (fewer than
   IDLEMON_SUBAGENT_CAP working), that agent gets one message "start a subagent for #N". When the
   item is still unclaimed IDLEMON_ESCALATE_MIN later, or no agent can take it (dispatch retries
   used up, every agent passed, its agents are dormant or signed out), the health agent gets one escalation.
   A signed-out agent (USER_CAUSES) waits for a person: no review work item for it (#1463).
   Capacity causes (SLOT_REASONS: its agents are busy or have their dispatches in flight) are normal
   back-pressure, not a failure (#834): after the "start a subagent" message, nothing more is sent while
   the agents of its topic show progress (an agent or subagent works, or a claim was made or finished in
   IDLEMON_ESCALATE_MIN), until the item is unclaimed IDLEMON_CAPACITY_REMIND_X times its limit. Then (or
   at once when they show no progress) the owning agent gets one reminder. Only at
   IDLEMON_CAPACITY_ESCALATE_X times its limit does the health agent get it (and a review event).
   Nothing is sent for the states that end by themselves (offered, file overlap, backoff, wake
   limit, no free slot, an idle agent that ended a turn just now), nothing while a harness update is
   pending (no new work then) or in the HOLD_GRACE_S after it (the dispatcher goes first), and nothing
   for a work item released with a note that says it waits, for IDLEMON_UPDATE_MAX_MIN after the
   release. A work item for a human owner (worklog Task.for_person) is not ready: it has no clock.
3. A pending harness update, or a held message, older than IDLEMON_UPDATE_MAX_MIN (the drain's own
   time limit has failed): an alert, and the update is dropped (as /update cancel), so the held
   messages go out and work starts again.
4. A linked job of a claim of this bot's agents (polled each minute on the machine that runs it) that
   shows no change for IDLEMON_LINK_STALL_<KIND>_MIN: one flag with the job's own evidence (a note on
   the work item, a message to the agent, an alert). A linked job that ends: one message to the agent.
   A linked job that is not found (a `--job` id with no job folder, #850) or cannot be read (#938): one message
   to the agent at once, never a stall.
5. A stale block (#885): a block is for the user only. A blocked work item of this bot's agent (or its subagent,
   also one that is gone) blocked for WORKLOG_BLOCK_STALE_HOURS, whose block text has no ask for the user
   (worklog_dashboard.user_ask: the dashboard To-do's own rule): when the text says it waits (WAIT_RE, "revisit",
   "until", work items it depends on, ...), the agent gets one message to use `wl depends` / `wl defer` /
   `wl link`, and WORKLOG_BLOCK_GRACE_MIN later the harness moves it back to open with a note; with no wait in
   the text it goes back to open at once. An unsure text (a To-do group that names a user action, but no clear
   ask) stays blocked: the agent gets one message. A clear ask, a work item of a human owner, and a block by a
   person are never touched. WORKLOG_BLOCK_DRY (the default for the first runs): only log what it would do.
Each prompt respects the worklog's WAKE_LIMIT (it waits for the next minute when the limit is used).

COORDINATOR (#1811): while the worklog coordinator's lease covers this machine (worklog.COORD_LEASE), each tick also
posts this machine's agent view (agent_view, worklog_service.publish_agents) for the coordinator on the other machine.
On a machine it covers in act mode, actions 1, 2 and 5 stand down (the coordinator owns them); 3 and 4 run.

REVIEW: each final action (a release, an escalation, a dropped update) is an event of a cause pattern
(for example "claim-idle:subagent" or "unclaimed:retries"). Each pattern has ONE review work item
(title tag "[idlemon:<pattern>]", topic IDLEMON_REVIEW_TOPIC) that asks for the root cause and a
preventive fix. A repeat adds to that work item: at most one note per IDLEMON_REVIEW_NOTE_MIN with
the events since the last note. A repeat after the review item was closed makes a new one that
names the old one.

The alerts go to the harness log only (not to Discord); escalations go to
the health agent as a prompt (one per cause, through the worklog report).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path

from . import config, linkjobs, progress
from .worklog import (CHECKIN_EVERY, GONE_AFTER_SUB, PERSON_RE, WAIT_RE, Worklog, harness_release, no_progress,  # noqa: F401
                      topic_keys, topic_matches)
from .worklog_dashboard import _blocked_at, user_ask

log = logging.getLogger("idlemon")

DIR: Path = config.DATA_DIR / "idle"
SNAPSHOT = "idlemon.json"
STATE = "idlemon-state.json"
TASKS_ROOT = Path("/tmp")  # Claude Code: /tmp/claude-<uid>/<project>/<session>/tasks/<id>.output
SUB_KNOWN = 30 * 60  # a subagent with real activity in this time (or a claim) is listed
TAG = "[idlemon:{}]"

# Reasons of coordinator.plan that end by themselves: no message for them.
SELF_ENDING = {"offered", "files", "backoff", "wake-limit", "settling"}
# After a harness update hold ends (done or dropped), the dispatcher gets this long to give out the work
# that piled up while nothing was dispatched, before the unclaimed limits act again (#806).
HOLD_GRACE_S = 5 * 60
# Context of a release: a note by the releasing agent this long before the release says why.
RELEASE_NOTE_S = 10 * 60
# Reasons that ask the topic's agent to start a subagent (when it has a free slot).
SLOT_REASONS = {"busy", "agent-limit"}
# Reasons that no agent message fixes: the health agent gets an escalation at once.
ESCALATE_NOW = {"retries", "passed", "dormant", "machine-limit", "login"}
# Causes that only a person's action ends (a sign-in, #1371): the health agent gets one escalation (it tells the
# user), and the harness already sent its own notice. No review work item: it is not a harness failure (#1463).
USER_CAUSES = {"login"}
REASON_TEXT = {
    "busy": "the agents of its topic are busy",
    "agent-limit": "its agents have WORKLOG_DISPATCH_MAX_PER_AGENT dispatches in flight",
    "retries": "its dispatch retries are used up",
    "passed": "every agent of its topic passed on it",
    "dormant": "the agents of its topic on this machine are dormant, stopped or limited",
    "settling": "its idle agents ended a turn just now or talk with the user",
    "machine-limit": "this machine's dispatches in flight reached WORKLOG_DISPATCH_MAX",
    "login": "the agents of its topic on this machine are signed out of their provider: a person must sign in "
             "again (/login, or `claude auth login` on the machine)",
}
PATTERN_TEXT = {
    "claim-idle:agent": "an agent kept a claim with no progress until the harness released it",
    "claim-idle:subagent": "a subagent's claim had no progress until the harness released it "
                           "(the subagent ended, stopped, or waits without a note)",
    "update-stuck": "a harness update stayed pending past its time limit (the drain did not end it)",
    "held-mail": "agent mail stayed held for a pending harness update past the time limit",
    "block-stale": "an agent blocked a work item on something that is not the user (no ask for the user) and the "
                   "harness moved it back to open",
}
# A block text that waits for something other than the user (#885): besides WAIT_RE.
BLOCK_WAIT_RE = re.compile(r"\b(until|revisit|tabled|parked|later|after #?\d+|depends on|blocked on|blocked by)\b",
                           re.I)


def fmt_s(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    s = int(max(0, seconds))
    if s < 120:
        return f"{s}s"
    if s < 2 * 3600:
        return f"{s // 60}m"
    if s < 2 * 86400:
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"
    return f"{s // 86400}d"


def _stale(service, now: float) -> bool:
    """The bot's worklog view may miss events (worklog_service.view_stale): release nothing now (#1115)."""
    check = getattr(service, "view_stale", None)
    return bool(check and check(now))


def unclaimed_limit(prio: int) -> float:
    """Seconds an open work item of this priority may stay unclaimed (0: no limit)."""
    minutes = {1: config.IDLEMON_P1_UNCLAIMED_MIN, 2: config.IDLEMON_P2_UNCLAIMED_MIN}.get(
        prio, config.IDLEMON_P3_UNCLAIMED_MIN)
    return max(0.0, minutes * 60)


def released_to_wait(task, now: float) -> bool:
    """The work item was released less than IDLEMON_UPDATE_MAX_MIN ago with a note that says it waits
    (for example "waits for the harness update": the harness's "update dropped" prompt asks an agent to
    release a claim that only waits for an update). Its unclaimed limit does not act in that time (#797)."""
    since = task.open_since
    if not since or now - since >= config.IDLEMON_UPDATE_MAX_MIN * 60:
        return False
    for at, _, text in reversed(task.notes):
        if at > since:
            continue
        if since - at > RELEASE_NOTE_S:
            return False
        if text.startswith("[") and not text.startswith("[released] "):
            continue  # a check-in, a pass, ... is not the reason of the release
        return bool(WAIT_RE.search(text))
    return False


# ------------------------------------------------------------------ measure

def task_files(session: str, now: float, root: Path = TASKS_ROOT) -> list[float]:
    """The change times of the session's subagent task output files that changed in the last
    SUB_KNOWN (newest first). Only the file times are read, never the content."""
    if not session:
        return []
    out = []
    for path in root.glob(f"claude-*/*/{session}/tasks/*.output"):
        try:
            if "/subagents/" not in os.readlink(path):
                continue  # a background shell command's output
            changed = path.stat().st_mtime
        except OSError:
            continue
        if now - changed <= SUB_KNOWN:
            out.append(changed)
    return sorted(out, reverse=True)


def _current(claims: list) -> int | None:
    """The work item an agent works on now: its latest claim."""
    return max(claims, key=lambda t: (t.claimed_at, t.num)).num if claims else None


def measure(state: Worklog, agents: list[dict], now: float, root: Path = TASKS_ROOT,
            jobs: dict[str, dict] | None = None) -> dict:
    """The snapshot. agents: this bot's agents, each {"worker", "state" (coordinator state), "idle"
    (coordinator idle seconds or None), "last_event" (provider output of a foreground turn),
    "turn_end", "session", "bg_ok"}. jobs: the linked jobs' poll state (linkjobs.Poller.jobs)."""
    jobs = jobs or {}
    job_progress = progress.claim_progress(jobs, now)  # the one linked-job rule (#2328)
    job_rows: dict[int, list[dict]] = {}
    for rec in jobs.values():
        job_rows.setdefault(rec["task"], []).append(
            {"kind": rec.get("kind"), "target": rec.get("target"), "changed": int(rec.get("changed", 0)),
             "state": ("not found" if rec.get("missing") else "ended" if rec.get("ended")
                       else "stalled" if rec.get("stalled") else "running"),
             "stage": str(rec.get("stage", ""))[:120]})
    working_s = config.IDLEMON_WORKING_S
    owned: dict[str, list] = {}
    for t in state.tasks.values():
        if t.status == "claimed":
            owned.setdefault(t.owner, []).append(t)
    rows, subs = [], []
    mine = {a["worker"] for a in agents}
    for a in agents:
        w = a["worker"]
        rec = state.workers.get(w)
        marks = [x for x in (a.get("last_event"), a.get("turn_end"), rec.active if rec else 0) if x]
        if a["state"] == "busy" and a.get("last_event"):
            idle = now - a["last_event"]
        elif a["state"] == "busy":
            idle = 0.0  # a turn is starting
        else:
            idle = now - max(marks) if marks else None
            if a.get("idle") is not None:
                idle = a["idle"] if idle is None else min(idle, a["idle"])
        files = task_files(a.get("session") or "", now, root)
        writing = sum(now - m <= working_s for m in files)
        named = []
        for name, sw in state.workers.items():
            if "/" not in name or name.split("/")[0] != w:
                continue
            claims = owned.get(name, [])
            last = max(sw.active, max((t.claimed_at for t in claims), default=0))
            if not claims and now - (sw.active or 0) > SUB_KNOWN:
                continue
            named.append({"name": name, "parent": w, "idle_s": now - last if last else None,
                          "claims": sorted(t.num for t in claims), "item": _current(claims), "source": "wl"})
        # More task files change now than named subagents work: the extra ones are most likely the named
        # subagents with the newest worklog activity (a file has no name), then subagents not in `wl`.
        quiet = sorted((s for s in named if s["idle_s"] is None or s["idle_s"] >= working_s),
                       key=lambda s: (s["idle_s"] is None, s["idle_s"] or 0))
        extra = max(0, writing - (len(named) - len(quiet)))
        for s in quiet[:extra]:
            s["idle_s"], s["source"] = 0.0, "task file"
        n_working = sum(s["idle_s"] is not None and s["idle_s"] < working_s for s in named)
        for k in range(max(0, writing - n_working)):
            named.append({"name": f"{w}/(unnamed {k + 1})", "parent": w, "idle_s": 0.0, "claims": [], "item": None,
                          "source": "task file"})
        for s in named:
            s["state"] = "working" if s["idle_s"] is not None and s["idle_s"] < working_s else "idle"
        subs += named
        n_subs_working = sum(s["state"] == "working" for s in named)
        claims = owned.get(w, [])
        rows.append({
            "name": w, "raw": a["state"], "idle_s": idle,
            "state": ("stopped" if a["state"] == "stopped" else
                      "working" if idle is not None and idle < working_s and a["state"] == "busy" else "idle"),
            "claims": sorted(t.num for t in claims), "item": _current(claims),
            "subagents": len(named), "subagents_working": n_subs_working, "task_files_writing": writing,
            "bg_ok": bool(a.get("bg_ok", True)),
            "slots_free": max(0, config.IDLEMON_SUBAGENT_CAP - n_subs_working) if a.get("bg_ok", True) else 0,
        })

    claims = []
    for t in sorted((t for t in state.tasks.values() if t.status == "claimed"), key=lambda t: t.num):
        age, kind = no_progress(t, now)
        since = now - age
        if job_progress.get(t.num, 0) > since:  # a linked job progressed
            since, kind = job_progress[t.num], ""
        holder = t.owner
        base = holder.split("/")[0]
        # The holder's own activity is progress on its only claim. Not for a priority-1 claim of an agent itself
        # (placeframe #1114): a busy main agent works on other things; only a note or check-in on the item counts.
        p1_agent = t.prio == 1 and "/" not in holder
        if len(owned.get(holder, [])) == 1 and not p1_agent:
            if "/" in holder:
                sub = next((s for s in subs if s["name"] == holder), None)
                if sub and sub["idle_s"] is not None:
                    since = max(since, now - sub["idle_s"])
            else:
                row = next((r for r in rows if r["name"] == holder), None)
                if row and row["idle_s"] is not None and row["raw"] == "busy":
                    since = max(since, now - row["idle_s"])
        claims.append({"n": t.num, "owner": holder, "agent": base, "mine": base in mine, "prio": t.prio,
                       "p1_agent": p1_agent,
                       "idle_s": now - since, "since": int(since), "kind": kind, "title": t.title[:80],
                       "jobs": job_rows.get(t.num, [])})

    open_items = []
    for t in state.tasks.values():
        if t.status != "open":
            continue
        since = t.open_since or t.created
        if not state.waiting_on(t) and t.after:
            since = max([since] + [state.tasks[n].updated for n in t.after if n in state.tasks])
        if t.until:  # `wl defer`: not ready before t.until; the clock starts then
            since = max(since, t.until)
        # Deferred, after open items, or for a human owner: not ready (Worklog.waits).
        open_items.append({"n": t.num, "prio": t.prio, "topic": state.topic_path(t.topic) if t.topic else "",
                           "title": t.title[:80], "ready": not state.waits(t, now),
                           "since": int(since),
                           "unclaimed_s": now - since, "limit_s": unclaimed_limit(t.prio)})
    open_items.sort(key=lambda o: (not o["ready"], -o["unclaimed_s"]))
    working = sum(r["state"] == "working" for r in rows) + sum(s["state"] == "working" for s in subs)
    counted = [r for r in rows if r["state"] != "stopped"]
    return {
        "t": int(now), "working_s": working_s, "agents": rows, "subagents": subs, "claims": claims,
        "open": open_items,
        "totals": {"agents": len(counted), "subagents": len(subs), "working": working,
                   "idle": len(counted) + len(subs) - working},
    }


PUBLISH_STATES = ("stopped", "limit", "login", "dormant")  # the agent states the coordinator needs as they are
VIEW_MAX = 1500  # characters of the "agents" event's view (one Discord message holds 1700 of event JSON)


def agent_view(snap: dict, jobs: dict[str, dict] | None, now: float, hold: bool = False) -> dict:
    """This machine's agents for the worklog coordinator on another machine (#1811; the "agents" event): per agent
    its state (busy, background and idle are all "idle": the coordinator dispatches to each of them), whether its
    CLI runs background subagents, and its working subagents (the part after "/"); the items that a working subagent
    has; the last progress of each claim's linked jobs (progress.claim_progress); and "hold" while a harness update is
    pending here (no new work then)."""
    agents = []
    for a in snap.get("agents", []):
        raw = a.get("raw") or "idle"
        busy = sorted(x["name"].split("/", 1)[1] for x in snap.get("subagents", [])
                      if x.get("parent") == a["name"] and x.get("state") == "working" and "/" in x["name"])
        row = {"n": a["name"], "s": raw if raw in PUBLISH_STATES else "idle"}
        if not a.get("bg_ok", True):
            row["bg"] = 0
        if busy:
            row["b"] = busy
        agents.append(row)
    working = sorted({x["item"] for x in snap.get("subagents", [])
                      if x.get("state") == "working" and isinstance(x.get("item"), int)})
    view = {"agents": agents, "working": working,
            "jobs": {str(n): int(t) for n, t in sorted(progress.claim_progress(jobs or {}, now).items())}}
    if hold:
        view["hold"] = 1
    # One Discord message: long subagent lists become placeholders of the same count, then old jobs go.
    if len(json.dumps(view, separators=(",", ":"))) > VIEW_MAX:
        for row in agents:
            if "b" in row:
                row["b"] = [str(i) for i in range(len(row["b"]))]
    while len(json.dumps(view, separators=(",", ":"))) > VIEW_MAX and view["jobs"]:
        view["jobs"].pop(min(view["jobs"], key=lambda k: view["jobs"][k]))
    return view


def totals_text(snap: dict) -> str:
    t = snap["totals"]

    def n(k, word):
        return f"{k} {word}" + ("" if k == 1 else "s")
    return f"{n(t['agents'], 'agent')}, {n(t['subagents'], 'subagent')}: {t['working']} working, {t['idle']} idle"


def text(snap: dict, items: int = 15) -> str:
    """`wl agents`: each agent and subagent, the claims with no progress, the open work items."""
    if not snap:
        return "No idle data yet: the harness measures it each minute (data/idle/idlemon.json)."
    when = time.strftime("%H:%M", time.localtime(snap["t"]))
    lines = [f"Agents on this machine at {when}: {totals_text(snap)}",
             f"(working: real activity in the last {snap['working_s']}s; idle = seconds since the last real activity)"]
    for r in snap["agents"]:
        item = f"  on #{r['item']}" if r["item"] else ""
        claims = f"  claims {', '.join(f'#{n}' for n in r['claims'])}" if r["claims"] else ""
        slots = f"  subagents {r['subagents_working']} working/{r['subagents']}" if r["subagents"] else ""
        lines.append(f"  {r['name']:<42} {r['state']:<8} idle {fmt_s(r['idle_s']):>6}{item}{claims}{slots}")
        for s in (s for s in snap["subagents"] if s["parent"] == r["name"]):
            item = f"  on #{s['item']}" if s["item"] else ""
            lines.append(f"    {s['name'][len(r['name']):]:<40} {s['state']:<8} idle {fmt_s(s['idle_s']):>6}{item}"
                         f"  ({s['source']})")
    idle_claims = [c for c in snap["claims"] if c["idle_s"] >= 15 * 60]
    if idle_claims:
        lines.append("Claims with no progress (claimed but idle):")
        for c in sorted(idle_claims, key=lambda c: -c["idle_s"])[:items]:
            lines.append(f"  #{c['n']:<4} p{c['prio']} {c['owner']:<44} idle {fmt_s(c['idle_s']):>6}"
                         + (f" ({c['kind']} only)" if c["kind"] else ""))
    linked = [c for c in snap["claims"] if c.get("jobs")]
    if linked:
        lines.append("Linked jobs (`wl link`):")
        for c in linked:
            for j in c["jobs"]:
                lines.append(f"  #{c['n']:<4} {j['kind']} {j['target']}: {j['state']}, changed "
                             f"{fmt_s(snap['t'] - j['changed'])} ago; {j['stage']}")
    ready = [o for o in snap["open"] if o["ready"]]
    if ready:
        lines.append("Open work items, unclaimed longest first:")
        for o in ready[:items]:
            over = "  OVER LIMIT" if o["limit_s"] and o["unclaimed_s"] >= o["limit_s"] else ""
            lines.append(f"  #{o['n']:<4} p{o['prio']} unclaimed {fmt_s(o['unclaimed_s']):>6}"
                         f" (limit {fmt_s(o['limit_s']) if o['limit_s'] else 'none'}){over}"
                         f"  [{o['topic'] or 'no topic'}] {o['title']}")
    return "\n".join(lines)


def latest(d: Path | None = None) -> dict:
    try:
        return json.loads(((d or DIR) / SNAPSHOT).read_text())
    except (OSError, ValueError):
        return {}


FRESH = 180  # seconds: the bot's snapshot is used while it is this new


def view(state: Worklog, now: float | None = None, d: Path | None = None, root: Path = TASKS_ROOT) -> dict:
    """The snapshot for `wl agents` and the dashboard: the bot's own (it knows each turn's last
    output) while it is fresh; else measured now from the worklog state and the idle checker's last
    sample of the agents' states (the dashboard server runs without the bot)."""
    now = time.time() if now is None else now
    d = d or DIR
    snap = latest(d)
    if snap and now - snap.get("t", 0) <= FRESH:
        return snap
    from . import idlewatch  # local import: idlewatch imports the worklog service's constants

    sample = next(iter(reversed(idlewatch.recent(now, 10, d))), None)
    if sample is None:
        return {}
    agents = []
    for a in sample.get("agents", []):
        rec = state.workers.get(a.get("w", ""))
        agents.append({"worker": a.get("w", ""), "state": a.get("s", "idle"), "idle": a.get("idle"),
                       "session": rec.session if rec else "", "bg_ok": True})
    return measure(state, [a for a in agents if a["worker"]], now, root, _fresh_jobs(d, now))


def _fresh_jobs(d: Path, now: float) -> dict:
    """The linked jobs' last poll state while it is fresh (linkjobs.FRESH)."""
    try:
        s = json.loads((d / linkjobs.STATE).read_text())
    except (OSError, ValueError):
        return {}
    return s.get("jobs", {}) if now - s.get("t", 0) <= linkjobs.FRESH else {}


def _human(name: str) -> bool:
    """A person, not an agent: an agent's name is <agent>@<machine>[/sub]."""
    return not name or bool(PERSON_RE.match(name)) or "@" not in name


def stale_blocks(state: Worklog, now: float, limit: float) -> list[dict]:
    """The blocked work items blocked for `limit` seconds or longer, each {"n", "owner", "agent" (the owner's main
    agent), "since" (the block time), "age_s", "kind", "gone" (the blocking subagent is gone), "deps" (unfinished
    work items it depends on), "reason"}. kind: "human" (a human owner, or a person blocked it), "ask" (the text
    asks the user), "unsure", "wait" (no ask; it waits for something else) or "none" (no ask, no wait)."""
    out = []
    for t in sorted(state.tasks.values(), key=lambda t: t.num):
        if t.status != "blocked":
            continue
        since = _blocked_at(t)
        if now - since < limit:
            continue
        reason = (t.result or t.progress or "").strip()
        blocker = next((by for _, by, text in reversed(t.notes) if text.startswith("[blocked]")), t.owner)
        deps = [n for n in t.after if n in state.tasks and state.tasks[n].status not in ("done", "dropped")]
        if t.for_person() or _human(t.owner) or PERSON_RE.match(blocker or ""):
            kind = "human"
        else:
            ask = user_ask(reason)
            kind = (ask if ask else
                    "wait" if deps or WAIT_RE.search(reason) or BLOCK_WAIT_RE.search(reason) else "none")
        out.append({"n": t.num, "owner": t.owner, "agent": t.owner.split("/")[0], "since": int(since),
                    "age_s": now - since, "kind": kind, "deps": deps, "reason": reason,
                    "gone": "/" in t.owner and state.is_gone(t.owner, now)})
    return out


# ------------------------------------------------------------------ act

class Monitor:
    """The actions (see the module text). The bot's health loop calls tick() each minute."""

    def __init__(self, d: Path | None = None, root: Path = TASKS_ROOT):
        self.dir = d or DIR
        self.root = root
        s = self._load()
        self.prompted: dict[str, float] = s.get("prompted", {})  # "num|owner|since" -> prompt time
        self.waited: dict[str, float] = s.get("waited", {})  # "num|owner|since" -> "only waits" message time
        self.acted: dict[str, float] = s.get("acted", {})  # "num|since" -> "start a subagent" time
        self.escalated: dict[str, float] = s.get("escalated", {})  # "num|since" -> escalation time
        self.asked: dict[str, str] = s.get("asked", {})  # "num|since" -> the agent asked to start a subagent
        self.reminded: dict[str, float] = s.get("reminded", {})  # "num|since" -> capacity reminder time (#834)
        self.updates: dict[str, float] = s.get("updates", {})  # "since" -> alert time
        self.reviews: dict[str, dict] = s.get("reviews", {})  # pattern -> {"num", "noted", "pending": []}
        self.held: float = float(s.get("held", 0.0))  # the last tick while a harness update was pending
        self.blocks: dict[str, dict] = s.get("blocks", {})  # "num|blocked at" -> {"asked", "dry"} (#885)
        self.events: list[tuple[str, str]] = []  # this tick: (pattern, event text)
        self.poller = linkjobs.Poller(self.dir)

    def _load(self) -> dict:
        try:
            return json.loads((self.dir / STATE).read_text())
        except (OSError, ValueError):
            return {}

    def _save(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / (STATE + ".tmp")
        tmp.write_text(json.dumps({"prompted": self.prompted, "acted": self.acted, "escalated": self.escalated,
                                   "asked": self.asked, "reminded": self.reminded, "waited": self.waited,
                                   "updates": self.updates, "reviews": self.reviews,
                                   "held": self.held, "blocks": self.blocks}))
        tmp.replace(self.dir / STATE)

    async def tick(self, service, agents: list[dict], now: float | None = None, cancel_update=None,
                   update_rec: dict | None = None) -> list[str]:
        """Measure, write the snapshot, act. Returns the alert lines to post in the health agent's channel.
        cancel_update(why): drops the pending update (bot._cancel_queued_update). update_rec: the pending
        update record (update_queue.active())."""
        now = time.time() if now is None else now
        try:
            job_events = await asyncio.to_thread(self.poller.tick, service.state, service.machine, now)
        except Exception:
            log.exception("idle monitor: linked jobs poll failed")
            job_events = []
        snap = measure(service.state, agents, now, self.root, self.poller.jobs)
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / (SNAPSHOT + ".tmp")
        tmp.write_text(json.dumps(snap))
        tmp.replace(self.dir / SNAPSHOT)
        publish = getattr(service, "publish_agents", None)
        if publish is not None:  # the worklog coordinator on another machine reads it (#1811)
            try:
                await publish(agent_view(snap, self.poller.jobs, now, hold=update_rec is not None), now)
            except Exception:
                log.exception("idle monitor: agent view not published")
        if not config.IDLEMON:
            self.poller.save(now)
            return []
        # The worklog coordinator covers this machine (#1811): it owns claim progress, dispatch and stale blocks.
        coordinated = bool(getattr(service, "coordinated", lambda now=None: False)(now))
        self.events = []
        alerts: list[str] = []
        escalations: list[str] = []
        await self._linked(service, job_events, now, alerts)
        self.poller.save(now)
        if not coordinated:
            await self._claims(service, snap, now, alerts)
        holding = update_rec is not None
        if holding:
            self.held = now
        elif now - self.held >= HOLD_GRACE_S and not coordinated:  # after a hold, the dispatcher goes first
            await self._unclaimed(service, snap, now, alerts, escalations)
        await self._update(update_rec, now, alerts, cancel_update)
        if not coordinated:
            await self._blocked(service, now, alerts)
        if escalations and service.report is not None:
            await service.report("[Idle monitor: work items that stay unclaimed]\n"
                                 + "\n".join(f"- {x}" for x in escalations) + "\n"
                                 "Find why no agent takes them and fix the cause (a topic for an agent, a free "
                                 "subagent slot, a release of a parked claim), or tell the user which agent must "
                                 "take them.")
        await self._file_reviews(service, now, alerts)
        self._save()
        return alerts

    # 1. Claims with no progress
    async def _claims(self, service, snap: dict, now: float, alerts: list[str]) -> None:
        limit = config.IDLEMON_CLAIM_IDLE_MIN * 60
        if limit <= 0:
            return
        grace = config.IDLEMON_CLAIM_GRACE_MIN * 60
        mine = service.my_workers()
        prompts: dict[str, list[str]] = {}
        released: dict[str, list[str]] = {}
        waits: dict[str, list[tuple[str, str]]] = {}
        live = set()
        p1_limit = config.IDLEMON_P1_AGENT_CLAIM_IDLE_MIN * 60
        urgent: set[str] = set()
        for c in snap["claims"]:
            own = p1_limit if c.get("p1_agent") and p1_limit > 0 else limit
            if c["agent"] not in mine or c["idle_s"] < own or service.focus_of(c["agent"], now):
                continue
            key = f"{c['n']}|{c['owner']}|{c['since']}"
            live.add(key)
            what = f"#{c['n']} ({c['owner']}): no progress for {fmt_s(c['idle_s'])}" + (
                f" ({c['kind']} only)" if c["kind"] else "")
            if key not in self.prompted:
                prompts.setdefault(c["agent"], []).append((key, what))
                if c.get("p1_agent"):
                    urgent.add(c["agent"])
            elif now - self.prompted[key] >= grace:
                task = service.state.tasks.get(c["n"])
                if task is None or _stale(service, now):
                    continue
                if c["kind"] == "waits" and not task.lapsed(now):
                    # The holder checks in that it waits (a window, a dependency): alive and
                    # deliberate. Keep the claim; tell the agent once (#1188). When the check-ins
                    # stop, the claim lapses and the release below proceeds.
                    if key not in self.waited:
                        waits.setdefault(c["agent"], []).append((key, what))
                    continue
                ok, _ = await service.post(harness_release(service.machine, task,
                                                           f"idle claim: no progress for {fmt_s(c['idle_s'])}"))
                if not ok:
                    continue
                self.prompted.pop(key, None)
                log.warning("idle monitor: #%d released from %s (no progress for %s)", c["n"], c["owner"],
                            fmt_s(c["idle_s"]))
                released.setdefault(c["agent"], []).append(what)
                alerts.append(f"#{c['n']} released from {c['owner']}: no progress for {fmt_s(c['idle_s'])}.")
                kind = "subagent" if "/" in c["owner"] else "agent"
                self.events.append((f"claim-idle:{kind}", f"#{c['n']} released from {c['owner']} after "
                                    f"{fmt_s(c['idle_s'])} with no progress"))
                if task is not None and hasattr(service, "_tell_creator"):
                    await service._tell_creator(task, c["owner"], (
                        f"#{c['n']} '{task.title[:80]}' was released from {c['owner']}: no progress for "
                        f"{fmt_s(c['idle_s'])}. It is open again."))
        for agent, items in sorted(prompts.items()):
            if not service._may_wake(agent, urgent=agent in urgent):
                continue  # WAKE_LIMIT: try again next minute (a priority-1 claim of the agent itself: not held)
            for key, _ in items:
                self.prompted[key] = now
            log.warning("idle monitor: %d idle claim(s) of %s: agent prompted", len(items), agent)
            alerts.append(f"{agent}: {len(items)} claim(s) with no progress; prompt sent.")
            await service.deliver(agent, "harness", (
                "[Idle monitor: claims with no progress] These claims show no real progress (no note, no new "
                "check-in that is not a heartbeat or a \"waits\" line):\n" + "\n".join(f"- {w}" for _, w in items)
                + "\nFor each one: if a subagent holds it, check that the subagent still runs; if it does not, "
                "start a new one on it or release it. Write a note when you work on it (wl note N \"...\"), "
                "release it when you do not (wl release N), and when it waits for other work, a time or a job, "
                "use wl depends / wl defer / wl link and release it. "
                f"In {grace / 60:.0f} min the harness releases each claim that still shows no progress — except a "
                "claim whose holder keeps checking in that it waits: that one is kept and gets one more message, "
                "and is released only when the check-ins stop."))
        for agent, items in sorted(released.items()):
            await service.deliver(agent, "harness", (
                "[Idle monitor: claims released] These claims had no progress after the prompt; they are open "
                "again:\n" + "\n".join(f"- {w}" for w in items)
                + "\nClaim one again only when you (or a subagent) work on it now."))
        for agent, items in sorted(waits.items()):
            if not service._may_wake(agent):
                continue  # WAKE_LIMIT: try again next minute
            for key, _ in items:
                self.waited[key] = now
            log.warning("idle monitor: %d claim(s) of %s only wait (live check-ins); kept, agent told",
                        len(items), agent)
            alerts.append(f"{agent}: {len(items)} claim(s) only wait (live check-ins); kept, not released.")
            await service.deliver(agent, "harness", (
                "[Idle monitor: claims that only wait] These claims show no progress, but the holder keeps "
                "checking in that it waits, so the harness keeps them (it releases a claim only when the "
                "check-ins stop):\n" + "\n".join(f"- {w}" for _, w in items)
                + "\nFor each one: when it waits for other work items, a time or a job, use `wl depends N --on M` "
                "/ `wl defer N --until DATE` / `wl link N ...` and `wl release N` — the dispatcher gives it out "
                "again when it is ready. When the wait ends, do the work or release the claim yourself."))
        self.prompted = {k: v for k, v in self.prompted.items() if k in live}
        self.waited = {k: v for k, v in self.waited.items() if k in live}

    # 4. Linked jobs that stall or end
    async def _linked(self, service, events: list[dict], now: float, alerts: list[str]) -> None:
        mine = service.my_workers()
        for e in events:
            task = service.state.tasks.get(e["task"])
            if task is None or task.status != "claimed":
                continue
            rec, link = e["rec"], e["link"]
            agent = task.owner.split("/")[0]
            if agent not in mine and not link.get("machine"):
                self.poller.mark(e)  # a link with no machine: the bot of the claim's agent acts
                continue
            what = f"{link['kind']} {link['target']}"
            if e["kind"] == "stalled":
                head = (f"linked job {what} is stalled: no change for {fmt_s(now - rec['changed'])} "
                        f"(limit {fmt_s(linkjobs.stall_limit(link['kind']))})")
                tell = (f"[Idle monitor: linked job stalled] #{task.num} ({task.owner}): {head}.\n"
                        f"Evidence: {rec['evidence']}\n"
                        "Check the job now: fix or restart it and write a note (wl note N \"...\"), or remove the "
                        f"link (wl link {task.num} --off --{link['kind']} {link['target']}) and release or block the "
                        "work item. The claim's idle clock runs from the job's last change.")
            elif e["kind"] == "missing":
                head = f"linked job {what} is not found or cannot be read: the link gives no progress"
                tell = (f"[Idle monitor: linked job not found] #{task.num} ({task.owner}): {head}.\n"
                        f"Evidence: {rec['evidence']}\n"
                        f"Link the job folder instead: wl link {task.num} --off --{link['kind']} {link['target']}, "
                        f"then wl link {task.num} --job <job id> (the folder name in IDLEMON_JOB_DIRS) or "
                        "--unit/--watch. Until then the claim's idle clock runs.")
            else:
                head = f"linked job {what} ended"
                tell = (f"[Idle monitor: linked job ended] #{task.num} ({task.owner}): {head}.\n"
                        f"Evidence: {rec['evidence']}\n"
                        "Continue the work item now (check the result, write a note), or release it. The claim's "
                        "idle clock runs from now.")
            if agent in mine:
                if not service._may_wake(agent):
                    continue  # WAKE_LIMIT: try again next minute
                await service.deliver(agent, "harness", tell)
            if e["kind"] == "stalled":
                await service.post({"op": "note", "by": f"harness@{service.machine}", "task": task.num,
                                    "harness": True, "text": f"[idle monitor] {head}. Evidence: {rec['evidence']}"})
                alerts.append(f"#{task.num} ({task.owner}): {head}. {rec['evidence'][:300]}")
                log.warning("idle monitor: #%d %s", task.num, head)
            self.poller.mark(e)

    # 2. Open work items that stay unclaimed
    def _targets(self, service, snap: dict, task, now: float, prev: str | None = None) -> list[dict]:
        """This bot's agents of the work item's topic that can start a subagent now, best first. `prev`:
        every agent of its topic passed, and this agent last worked on it (coordinator.last_worker)."""
        state = service.state
        out = []
        for r in snap["agents"]:
            rec = state.workers.get(r["name"])
            if (rec is None or r["raw"] in ("stopped", "dormant", "limit", "login") or not r["bg_ok"] or r["slots_free"] <= 0
                    or service.focus_of(r["name"], now)):
                continue
            if r["name"] == prev or (task.topic and topic_matches(
                    task.topic, topic_keys(rec, config.WORKLOG_TOPIC_ALIASES), state.topic_parents)
                    and r["name"] not in task.passes):
                out.append(r)
        return sorted(out, key=lambda r: (r["raw"] == "busy", -r["slots_free"], r["name"]))

    def _owners(self, service, snap: dict, task, first: str | None, prev: str | None = None) -> list[str]:
        """This bot's agents of the work item's topic that did not pass on it and are not stopped
        (the agent asked to start a subagent first); `prev` too (see _targets)."""
        state = service.state
        out = []
        for r in snap["agents"]:
            rec = state.workers.get(r["name"])
            if rec is None or r["raw"] == "stopped":
                continue
            if r["name"] == prev:
                out.append(r["name"])
            elif r["name"] not in task.passes and task.topic and topic_matches(
                    task.topic, topic_keys(rec, config.WORKLOG_TOPIC_ALIASES), state.topic_parents):
                out.append(r["name"])
        return sorted(out, key=lambda w: (w != first, w))

    @staticmethod
    def _progress(service, snap: dict, owners: list[str], now: float, window: float) -> bool:
        """The owning agents make progress: one of them or one of their subagents works now, or one of
        them (or a subagent) claimed or finished a work item in the window. Then a capacity wait is
        normal back-pressure (#834)."""
        own = set(owners)
        if any(r["name"] in own and r["state"] == "working" for r in snap["agents"]):
            return True
        if any(s["parent"] in own and s["state"] == "working" for s in snap["subagents"]):
            return True
        for t in service.state.tasks.values():
            if not t.owner or t.owner.split("/")[0] not in own:
                continue
            if t.status == "claimed" and now - (t.claimed_at or 0) < window:
                return True
            if t.status == "done" and now - (t.updated or 0) < window:
                return True
        return False

    async def _unclaimed(self, service, snap: dict, now: float, alerts: list[str], escalations: list[str]) -> None:
        try:
            plan = service._plan(now)
        except Exception:
            log.exception("idle monitor: no dispatch plan")
            return
        reasons = {f.task: f.reason for f in plan.findings}
        assigned = {t.num for _, t in plan.assign}
        wait = config.IDLEMON_ESCALATE_MIN * 60
        asks: dict[str, list[str]] = {}
        reminders: dict[str, list] = {}
        live = set()
        for o in snap["open"]:
            if not o["ready"] or not o["limit_s"] or o["unclaimed_s"] < o["limit_s"]:
                continue
            reason = reasons.get(o["n"])
            if reason is None or o["n"] in assigned or reason in SELF_ENDING:
                continue  # not in this bot's topics, dispatched now, or it ends by itself
            key = f"{o['n']}|{o['since']}"
            live.add(key)
            if key in self.escalated:
                continue
            task = service.state.tasks[o["n"]]
            if released_to_wait(task, now):
                continue  # released on purpose: it waits (for an update, ...); not unclaimed work
            line = (f"#{o['n']} p{o['prio']} unclaimed for {fmt_s(o['unclaimed_s'])} (limit "
                    f"{fmt_s(o['limit_s'])}): {REASON_TEXT.get(reason, reason)}")
            if reason in SLOT_REASONS:
                if key in self.acted:
                    # Capacity is back-pressure, not a failure (#834): the owning agent first, the health
                    # agent only when the wait lasts much longer than the limit.
                    asked_ago = now - self.acted[key]
                    if asked_ago < wait:
                        continue
                    over = o["unclaimed_s"] / o["limit_s"]
                    if key in self.reminded:
                        top = config.IDLEMON_CAPACITY_ESCALATE_X
                        if top > 0 and over >= top and now - self.reminded[key] >= wait:
                            self.escalated[key] = now
                            escalations.append(line + f"; a subagent was asked for {fmt_s(asked_ago)} ago, and its "
                                               f"agent was reminded {fmt_s(now - self.reminded[key])} ago")
                            self.events.append((f"unclaimed:{reason}", line))
                        continue
                    owners = self._owners(service, snap, task, self.asked.get(key), plan.fallback.get(task.num))
                    prog = self._progress(service, snap, owners, now, wait)
                    remind_x = config.IDLEMON_CAPACITY_REMIND_X
                    if prog and (remind_x <= 0 or over < remind_x):
                        continue  # the agents work through their queue: normal back-pressure
                    if not owners:
                        self.reminded[key] = now  # no agent to remind: the health agent at the further limit
                        continue
                    reminders.setdefault(owners[0], []).append((key, o, prog))
                    continue
                targets = self._targets(service, snap, task, now, plan.fallback.get(task.num))
                if not targets:
                    continue  # no free subagent slot: the agents are full; it ends by itself
                asks.setdefault(targets[0]["name"], []).append((key, o, task))
                self.asked[key] = targets[0]["name"]
            elif reason in ESCALATE_NOW:
                self.escalated[key] = now
                escalations.append(line)
                if reason not in USER_CAUSES:
                    self.events.append((f"unclaimed:{reason}", line))
        for agent, items in sorted(asks.items()):
            if not service._may_wake(agent):
                continue
            for key, _, _ in items:
                self.acted[key] = now
            log.warning("idle monitor: %s asked to start subagents for %s", agent,
                        ", ".join(f"#{o['n']}" for _, o, _ in items))
            alerts.append(f"{agent}: asked to start a subagent for " + ", ".join(f"#{o['n']}" for _, o, _ in items)
                          + " (unclaimed over the limit while subagent slots are free).")
            lines = "\n".join(f"- #{o['n']} p{o['prio']} [{o['topic']}] {o['title']} (unclaimed "
                              f"{fmt_s(o['unclaimed_s'])})" for _, o, _ in items)
            await service.deliver(agent, "harness", (
                "[Idle monitor: start a subagent] These ready work items in your topics are unclaimed longer than "
                f"their limit, and you have free subagent slots:\n{lines}\n"
                f"For each one: start a background subagent now (its `wl` commands use `--as {agent}/sub-<name>`); "
                "it claims the work item first (wl claim N), reads it (wl show N) and does the work. If a work item "
                "is not yours, pass on it: wl pass N \"why\". When no slot is free, it waits for one; you get a "
                "reminder when it waits much longer than its limit."))
        for agent, items in sorted(reminders.items()):
            if not service._may_wake(agent):
                continue  # WAKE_LIMIT: try again next minute
            for key, _, _ in items:
                self.reminded[key] = now
            nums = ", ".join(f"#{o['n']}" for _, o, _ in items)
            log.warning("idle monitor: %s reminded of unclaimed work items %s", agent, nums)
            alerts.append(f"{agent}: reminded of {nums} (unclaimed long past the limit; its topic's agents are full).")
            lines = "\n".join(f"- #{o['n']} p{o['prio']} [{o['topic']}] {o['title']} (unclaimed "
                              f"{fmt_s(o['unclaimed_s'])}, limit {fmt_s(o['limit_s'])}"
                              + ("" if progress else "; no progress by your agents or subagents") + ")"
                              for _, o, progress in items)
            top = config.IDLEMON_CAPACITY_ESCALATE_X
            await service.deliver(agent, "harness", (
                "[Idle monitor: work items wait for a free slot] These ready work items in your topics are still "
                f"unclaimed, long after a subagent was asked for:\n{lines}\n"
                "For each one: start a subagent on it when a slot frees (it claims it first: wl claim N), or pass on "
                "it (wl pass N \"why\"), or defer it (wl defer N ...) or block it when it waits for something."
                + (f" If it stays unclaimed past {top:g}x its limit, the health agent gets it." if top > 0 else "")))
        self.acted = {k: v for k, v in self.acted.items() if k in live}
        self.asked = {k: v for k, v in self.asked.items() if k in live}
        self.reminded = {k: v for k, v in self.reminded.items() if k in live}
        self.escalated = {k: v for k, v in self.escalated.items() if k in live}

    # 3. A pending harness update or held mail past the limit
    async def _update(self, rec: dict | None, now: float, alerts: list[str], cancel_update) -> None:
        limit = config.IDLEMON_UPDATE_MAX_MIN * 60
        if rec is None or limit <= 0:
            self.updates = {}
            return
        since = float(rec.get("since") or now)
        held = [h[3] for h in rec.get("held", []) if len(h) > 3 and isinstance(h[3], (int, float))]
        age, held_age = now - since, (now - min(held)) if held else 0.0
        if age < limit and held_age < limit:
            return
        key = str(int(since))
        if key in self.updates:
            return
        self.updates[key] = now
        pattern = "update-stuck" if age >= limit else "held-mail"
        what = (f"the harness update queued by {rec.get('by') or '?'} is pending for {fmt_s(age)} "
                f"(phase {rec.get('phase')}, waits for: {', '.join(rec.get('waiting') or []) or 'nothing'}); "
                f"{len(rec.get('held', []))} message(s) held" + (f", the oldest for {fmt_s(held_age)}" if held else ""))
        alerts.append(f"Harness update past the limit ({fmt_s(limit)}): {what}. It is dropped now; the held "
                      "messages go out.")
        self.events.append((pattern, what))
        log.warning("idle monitor: %s; dropping the update", what)
        if cancel_update is not None:
            try:
                await cancel_update(f"the idle monitor ({fmt_s(limit)} limit)")
            except Exception:
                log.exception("idle monitor: could not drop the pending update")

    # 5. Stale blocks: blocked on something that is not the user (#885)
    async def _blocked(self, service, now: float, alerts: list[str]) -> None:
        limit = config.WORKLOG_BLOCK_STALE_HOURS * 3600
        if limit <= 0:
            self.blocks = {}
            return
        grace = config.WORKLOG_BLOCK_GRACE_MIN * 60
        dry = config.WORKLOG_BLOCK_DRY
        mine = service.my_workers()
        asks: dict[str, list[tuple[str, dict]]] = {}
        reopened: dict[str, list[str]] = {}
        live = set()
        for r in stale_blocks(service.state, now, limit):
            if r["agent"] not in mine or r["kind"] in ("ask", "human"):
                continue  # another bot's agent, a clear ask for the user, or a human owner: never touched
            key = f"{r['n']}|{r['since']}"
            live.add(key)
            rec = self.blocks.setdefault(key, {})
            if r["kind"] == "none" or (r["kind"] == "wait" and "asked" in rec and now - rec["asked"] >= grace):
                action = "reopen"
            elif "asked" not in rec:
                action = "ask"
            else:
                continue  # asked; the grace time runs (or unsure: it stays blocked)
            who = r["owner"] + (" (gone)" if r["gone"] else "")
            if dry:
                if rec.get("dry") != action:
                    rec["dry"] = action
                    log.warning("idle monitor: stale block (dry run): #%d blocked %s by %s, %s: would %s. Text: %s",
                                r["n"], fmt_s(r["age_s"]), who, r["kind"] or "no ask",
                                "move it back to open" if action == "reopen" else
                                "ask its agent " + r["agent"] + (" (then reopen after the grace time)"
                                                                 if r["kind"] == "wait" else " (it stays blocked)"),
                                r["reason"][:200])
                continue
            if action == "ask":
                asks.setdefault(r["agent"], []).append((key, r))
                continue
            why = ("its block text has no ask for the user" + (", and it waits for something else (use wl depends, "
                   "wl defer or wl link for that)" if r["kind"] == "wait" else ", and no wait"))
            gone = f"; the subagent {r['owner']} that blocked it is gone" if r["gone"] else ""
            task = service.state.tasks.get(r["n"])
            if task is None or _stale(service, now):
                continue
            ok, _ = await service.post(harness_release(
                service.machine, task, f"[idle monitor] stale block: blocked {fmt_s(r['age_s'])} by "
                                       f"{r['owner']}{gone}; {why}. A block is for the user only, so it is open again."))
            if not ok:
                continue
            log.warning("idle monitor: #%d moved back to open from a stale block (%s, %s)", r["n"], who, r["kind"])
            alerts.append(f"#{r['n']} moved back to open: blocked {fmt_s(r['age_s'])} by {who} with no ask for "
                          "the user.")
            self.events.append(("block-stale", f"#{r['n']} blocked {fmt_s(r['age_s'])} by {who} with no ask for "
                                               f"the user ({r['kind'] or 'no wait'}): {r['reason'][:120]}"))
            reopened.setdefault(r["agent"], []).append(f"#{r['n']} (blocked by {who}): {r['reason'][:150]}")
        for agent, items in sorted(asks.items()):
            if not service._may_wake(agent):
                continue  # WAKE_LIMIT: try again next minute
            for key, _ in items:
                self.blocks[key]["asked"] = now
            waits = [r for _, r in items if r["kind"] == "wait"]
            unsure = [r for _, r in items if r["kind"] == "unsure"]

            def line(r):
                return (f"- #{r['n']} blocked {fmt_s(r['age_s'])} by {r['owner']}" + (" (gone)" if r["gone"] else "")
                        + (f", depends on {', '.join(f'#{n}' for n in r['deps'])}" if r["deps"] else "")
                        + f": {r['reason'][:200]}")
            parts = []
            if waits:
                parts.append(
                    "These work items are blocked, but their block text asks nothing of the user: they wait for "
                    "something else. A block is for the user only. For each one: wait for other work items with "
                    "`wl depends N --on M`, for a time with `wl defer N --until YYYY-MM-DD`, for a running job "
                    "with `wl link N --unit U | --job ID | --watch FILE`; then `wl release N`. If it does wait for "
                    "the user, block it again with a clear ask (\"ACTION for you: ...\"). In "
                    f"{grace / 60:.0f} min the harness moves each one that is still blocked back to open with a "
                    "note.\n" + "\n".join(line(r) for r in waits))
            if unsure:
                parts.append(
                    "These work items are blocked, but it is not clear that their block text asks the user for "
                    "something. If it does, block it again with a clear ask (\"ACTION for you: ...\" or \"Needs "
                    "user: ...\"). If it waits for other work, a time or a job, use `wl depends` / `wl defer` / "
                    "`wl link` and `wl release N`. The harness leaves them blocked.\n"
                    + "\n".join(line(r) for r in unsure))
            log.warning("idle monitor: %s asked about stale blocks %s", agent,
                        ", ".join(f"#{r['n']}" for _, r in items))
            alerts.append(f"{agent}: asked about blocked work items with no ask for the user: "
                          + ", ".join(f"#{r['n']}" for _, r in items) + ".")
            await service.deliver(agent, "harness", "[Idle monitor: blocks with no ask for the user]\n"
                                  + "\n\n".join(parts))
        for agent, items in sorted(reopened.items()):
            await service.deliver(agent, "harness", (
                "[Idle monitor: blocks moved back to open] These work items were blocked with no ask for the user; "
                "they are open again (a note on each says why):\n" + "\n".join(f"- {w}" for w in items)
                + "\nA block is for the user only. When a work item waits for other work, a time or a job, use "
                "`wl depends N --on M`, `wl defer N --until DATE` or `wl link N ...` instead."))
        self.blocks = {k: v for k, v in self.blocks.items() if k in live}

    # Review work items, one per cause pattern
    def _review_item(self, state: Worklog, pattern: str):
        """The newest work item of this pattern (any status), or None."""
        tag = TAG.format(pattern)
        found = [t for t in state.tasks.values() if t.title.startswith(tag)]
        return max(found, key=lambda t: t.num) if found else None

    async def _file_reviews(self, service, now: float, alerts: list[str]) -> None:
        by_pattern: dict[str, list[str]] = {}
        for pattern, event in self.events:
            by_pattern.setdefault(pattern, []).append(event)
        for pattern, rec in self.reviews.items():
            if rec.get("pending") and pattern not in by_pattern:
                by_pattern[pattern] = []
        for pattern, events in sorted(by_pattern.items()):
            rec = self.reviews.setdefault(pattern, {"num": 0, "noted": 0.0, "pending": [], "count": 0})
            rec["count"] = rec.get("count", 0) + len(events)
            stamp = time.strftime("%m-%d %H:%M", time.localtime(now))
            pending = rec.get("pending", []) + [f"{stamp} {e}" for e in events]
            item = self._review_item(service.state, pattern)
            if item is not None and item.status not in ("done", "dropped"):
                rec["num"] = item.num
                if now - rec.get("noted", 0) < config.IDLEMON_REVIEW_NOTE_MIN * 60:
                    rec["pending"] = pending[-50:]
                    continue
                if pending:
                    ok, _ = await service.post({"op": "note", "by": f"harness@{service.machine}", "task": item.num,
                                                "text": f"[idle monitor] {len(pending)} more event(s) of this cause:\n"
                                                        + "\n".join(f"- {p}" for p in pending[-20:])})
                    if ok:
                        rec["noted"], rec["pending"] = now, []
                continue
            title = f"{TAG.format(pattern)} Review: {PATTERN_TEXT.get(pattern) or _pattern_text(pattern)}"
            before = f"\nThis cause came back after #{item.num} was {item.status}.\n" if item is not None else ""
            desc = (f"The idle monitor (harness/idlemon.py) acted on this cause on {service.machine}. Events:\n"
                    + "\n".join(f"- {p}" for p in pending[-20:]) + "\n" + before
                    + "\nWork on this review item:\n"
                      "1. Find the root cause: why did the agent, subagent or harness not make it (logs: "
                      "journalctl --user -u discord-agent; `wl show` of each work item above; `wl agents`).\n"
                      "2. Make a preventive fix (code, config or an agent rule), so the same failure does not "
                      "repeat. A note alone is not a fix.\n"
                      "3. Close this item with the fix (commit) and how you checked it. Repeats of the same cause "
                      "are added here as notes while this item is open.")
            ok, out = await service.post({"op": "add", "by": f"harness@{service.machine}", "title": title[:200],
                                          "desc": desc, "topic": config.IDLEMON_REVIEW_TOPIC, "prio": 2})
            if ok:
                m = re.search(r"#(\d+)", out)
                rec["num"], rec["noted"], rec["pending"] = int(m.group(1)) if m else 0, now, []
                alerts.append(f"Review work item #{rec['num']} filed: {title}")
                log.warning("idle monitor: review item #%s filed for %s", rec["num"], pattern)
            else:
                rec["pending"] = pending[-50:]


def _pattern_text(pattern: str) -> str:
    kind, _, reason = pattern.partition(":")
    if kind == "unclaimed":
        return f"ready work items stay unclaimed past their limit ({REASON_TEXT.get(reason, reason)})"
    return pattern
