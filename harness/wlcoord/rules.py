"""The coordinator's rules: pure functions of a Snapshot and the coordinator's own memory (CoordState).

decide() returns the actions of one tick, in this order: acks and retries of earlier dispatches, dedupe,
dependencies and blocks, claim progress (nudge, park, release, escalate), then assignment by capacity.
Nothing here reads files or posts events: run.py does that, so the replay over history and the tests use
the same rules as the live tick.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field

from ..progress import item_ref_list
from ..worklog import HEARTBEAT_TEXT, WAIT_RE, machine_key, same_agent
from .settings import Settings
from .snapshot import AgentView, Snapshot, matches, project_of

DAY = 86400.0


@dataclass
class Action:
    kind: str  # dispatch | resend | reassign | nudge | park | warn | release | escalate | duplicate | dup_flag |
    #            dep_missing | unblock | block_no_ask | orphan
    task: int | None
    agent: str = ""
    why: str = ""
    tasks: list[int] = field(default_factory=list)  # dispatch: all items of one message
    mode: str = ""  # "shadow": for an agent of a machine in shadow mode (#1811): logged, not posted

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v not in ("", [], None) or k == "task"}


@dataclass
class CoordState:
    """The coordinator's memory between ticks (data/wlcoord/state.json)."""
    # item -> {"agent", "at", "attempts", "tried": [agents], "first": first dispatch time}
    assigned: dict[int, dict] = field(default_factory=dict)
    nudged: dict[str, float] = field(default_factory=dict)  # "task|owner|since" -> when
    escalated: dict[str, float] = field(default_factory=dict)  # "task|reason" -> when
    flagged: dict[str, float] = field(default_factory=dict)  # one-time findings (dedupe, deps, blocks, parks)
    acks: list[tuple[int, float]] = field(default_factory=list)  # (item, seconds from first dispatch to ack)
    # item -> the last time the idle monitor showed a working subagent on it. The snapshot shows "working" only
    # while it is so; without this memory, the progress age jumped from 0 to the age of the claim when the subagent
    # stopped writing (for example while it waited for a deploy), and the claim was released with no nudge (#2313).
    working_seen: dict[int, float] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: dict) -> CoordState:
        st = cls()
        st.assigned = {int(k): v for k, v in d.get("assigned", {}).items()}
        st.nudged = dict(d.get("nudged", {}))
        st.escalated = dict(d.get("escalated", {}))
        st.flagged = dict(d.get("flagged", {}))
        st.acks = [tuple(x) for x in d.get("acks", [])][-500:]
        st.working_seen = {int(k): float(v) for k, v in d.get("working_seen", {}).items()}
        return st

    def to_dict(self) -> dict:
        return {"assigned": self.assigned, "nudged": self.nudged, "escalated": self.escalated,
                "flagged": self.flagged, "acks": self.acks[-500:], "working_seen": self.working_seen}

    def prune(self, now: float) -> None:
        for d in (self.nudged, self.escalated, self.flagged):
            for k in [k for k, t in d.items() if now - t > 3 * DAY]:
                del d[k]
        for k in [k for k, t in self.working_seen.items() if now - t > 3 * DAY]:
            del self.working_seen[k]

    def remember_working(self, snap: Snapshot) -> None:
        """Keep the last time of each working subagent, and give the snapshot the remembered times (#2313)."""
        for n, t in snap.working.items():
            self.working_seen[n] = max(self.working_seen.get(n, 0.0), t)
        for n, t in self.working_seen.items():
            if t > snap.working.get(n, 0.0):
                snap.working[n] = t


# ------------------------------------------------------------------ machines (#1811)

def machine_mode(snap: Snapshot, s: Settings, machine: str) -> str:
    """How this coordinator covers a machine: "local" (its own machine, or one machine only: the replay and the old
    tests), "act" or "shadow" (Settings.machines), or "" (not covered: its own bot runs the old logic)."""
    if not snap.machine or not machine or machine == snap.machine:
        return "local"
    return s.machines.get(machine, "")


def offline(snap: Snapshot, s: Settings, machine: str) -> bool:
    """No worklog event from any worker of the machine (agents, subagents, its bot) for offline_min."""
    return snap.now - snap.machine_seen.get(machine, 0) > s.offline_min * 60


def claim_mode(owner: str, snap: Snapshot, s: Settings) -> str:
    """Who decides on a claim: "act" (this coordinator), "shadow" (log only: the bot of its machine still runs its
    claim clock) or "skip" (not covered: the bot of its machine runs its 30-min clock, as the agent brief says). The
    dead claims of an offline machine are released here in all cases: its bot runs no clock."""
    m = snap.wl.machine_of(owner)
    mode = machine_mode(snap, s, m)
    if mode in ("local", "act") or offline(snap, s, m):
        return "act"
    return mode or "skip"


def tag_shadow(actions: list, snap: Snapshot, s: Settings) -> None:
    """Mark the actions for the agents of a machine in shadow mode: logged, not posted."""
    for a in actions:
        if not a.agent or a.kind == "escalate":
            continue
        if a.kind in ("nudge", "park", "warn", "release"):
            shadow = claim_mode(a.agent, snap, s) == "shadow"
        else:
            shadow = machine_mode(snap, s, snap.wl.machine_of(a.agent)) == "shadow"
        if shadow:
            a.mode = "shadow"


def check_views(snap: Snapshot, st: CoordState, s: Settings) -> list[Action]:
    """A covered machine that is online (its workers post events) but posts no agent view: its bot runs code from
    before #1811, or the view fails. Escalate once per repeat_min, after 15 min of coverage (the first view comes a
    minute after the lease names the machine). A machine with no worker event in the last remote_fresh_min is not
    escalated: it went silent as a whole (shut down, asleep, off the network), its view is stale for that reason, and
    it gets no dispatch. The offline() limit (offline_min, 2 h) is for its claims, not for this check."""
    out: list[Action] = []
    for m, mode in sorted(s.machines.items()):
        if m == snap.machine:
            continue
        st.flagged.setdefault(f"cover|{m}", snap.now)
        silent = snap.now - snap.machine_seen.get(m, 0) > s.remote_fresh_min * 60
        if m in snap.views or silent or snap.now - st.flagged[f"cover|{m}"] < 15 * 60:
            continue
        out += escalate(st, snap.now, s, None, f"view|{m}",
                        f"{m} is covered by the worklog coordinator ({mode}) but posted no agent view for "
                        f"{s.remote_fresh_min:.0f} min while its workers post events: update its harness "
                        "(`wl update`), or take it out of COORD_MACHINES")
    return out


# ------------------------------------------------------------------ progress

def progress_at(task, snap: Snapshot) -> tuple[float, str]:
    """(time of the last real progress on a claimed item, its source). Progress: the claim itself, a note or a
    real check-in by the owner's agent or subagent, done/block, a commit that names the item ("#N" or "work item
    N", any branch or worktree) after the claim, a linked job (an active job is progress now), a working subagent
    on it (idle monitor; CoordState keeps its last time), a file change in a local worktree of the item
    (<repo>-wt-<N>, after the claim; #2313). Never a heartbeat or a check-in that only says it waits."""
    best, src = task.claimed_at or task.checkin_at, "claim"
    last = snap.last_real.get(task.num)
    if last and same_agent(last[1], task.owner) and last[0] > best:
        best, src = last[0], "activity"
    for t, name in ((snap.jobs.get(task.num, 0), "linked job"), (snap.commits.get(task.num, 0), "commit"),
                    (snap.working.get(task.num, 0), "working subagent"),
                    (snap.files.get(task.num, 0), "worktree files")):
        if t > best and (name not in ("commit", "worktree files") or t >= (task.claimed_at or 0)):
            best, src = t, name
    return best, src


def only_waits_since(task, since: float) -> tuple[bool, float]:
    """(the owner's check-ins since `since` only say it waits, when the first such check-in was)."""
    first, prev = 0.0, None
    for at, by, text in task.notes:
        if at < since or not text.startswith("[check-in] "):
            continue
        line = text[len("[check-in] "):]
        if line == HEARTBEAT_TEXT:
            continue
        repeat, prev = line == prev, line
        if WAIT_RE.search(line) or (repeat and first):
            first = first or at
        else:
            return False, 0.0
    return bool(first), first


def subagent_started(task, snap: Snapshot, since: float) -> bool:
    """A subagent of the owner's agent works on the item (activity on it since `since`, or the idle monitor)."""
    last = snap.last_real.get(task.num)
    if last and "/" in last[1] and same_agent(last[1], task.owner) and last[0] >= since:
        return True
    return snap.working.get(task.num, 0) >= since


# ------------------------------------------------------------------ dedupe

REPORT_ID = re.compile(r"\b(20\d{6}-\d{6}-[0-9a-f]{6})\b")
TAG = re.compile(r"^\[(waste|idlemon):([^\]]+)\]")
PROBLEM = re.compile(r"^Dashboard problem \(([\w-]+)\):\s*(.*)$")
UPSTREAM = re.compile(r"^\[upstream\] Answer .* on ([\w./-]+#\d+)")
WORD = re.compile(r"[a-z0-9]{3,}")
STOP = set("the and for with from that this into when are not its was has have all one per app web report "
           "dashboard problem map maps".split())


def source_key(task) -> str:
    """The key of the thing an item is about, when a source filed it: one item per key."""
    m = TAG.match(task.title)
    if m:
        return f"{m.group(1)}:{m.group(2)}"
    m = UPSTREAM.match(task.title)
    if m:
        return f"github:{m.group(1)}"
    m = PROBLEM.match(task.title)
    if m:
        summary = m.group(2).split(". Find")[0]  # attention_watch.key_of: the part before ". Find"
        summary = re.sub(r"\b(?![0-9a-f]{8,}\b)\d+(\.\d+)?\b", "#", summary)
        return f"problem:{m.group(1)}:{summary[:120]}"
    ids = REPORT_ID.findall(task.title + " " + task.desc + " " + " ".join(n[2][:300] for n in task.notes[:2]))
    if ids and task.title.startswith(("Web report", "App report", "[dev] Web report", "[dev] App report")):
        return "report:" + ",".join(sorted(set(ids)))
    return ""


def title_words(title: str) -> set[str]:
    return {w for w in WORD.findall(title.lower()) if w not in STOP}


def likeness(a: str, b: str) -> float:
    wa, wb = title_words(a), title_words(b)
    if len(wa) < 3 or len(wb) < 3:
        return 0.0
    return len(wa & wb) / len(wa | wb)


def dedupe(snap: Snapshot, st: CoordState, s: Settings) -> list[Action]:
    out: list[Action] = []
    live = [t for t in snap.wl.tasks.values() if t.status in ("open", "claimed", "blocked")
            and snap.now - t.created < s.dup_window_h * 3600]
    older = sorted((t for t in snap.wl.tasks.values() if t.status in ("open", "claimed", "blocked")),
                   key=lambda t: t.num)
    keys: dict[str, int] = {}
    for t in older:
        k = source_key(t)
        if k and k not in keys:
            keys[k] = t.num
    for t in sorted(live, key=lambda t: t.num):
        k = source_key(t)
        first = keys.get(k) if k else None
        if first and first != t.num:
            key = f"dup|{t.num}"
            if key not in st.flagged:
                st.flagged[key] = snap.now
                st.flagged[f"dupdrop|{t.num}"] = snap.now
                out.append(Action("duplicate", t.num, why=f"same source as #{first} ({k[:60]})", tasks=[first]))
            continue
        for o in older:
            if o.num >= t.num or o.topic != t.topic:
                continue
            if k and source_key(o):
                continue  # both have a source key and the keys differ: not the same item (#2310 vs #2309, #2313)
            j = likeness(o.title, t.title)
            if j < s.dup_flag:
                continue
            both_free = t.status == "open" and o.status in ("open", "claimed")
            kind = "duplicate" if j >= s.dup_drop and both_free else "dup_flag"
            key = f"dup|{t.num}"
            if key not in st.flagged:
                st.flagged[key] = snap.now
                if kind == "duplicate":
                    st.flagged[f"dupdrop|{t.num}"] = snap.now
                out.append(Action(kind, t.num, why=f"title words {j:.0%} like #{o.num}", tasks=[o.num]))
            break
    return out


# ------------------------------------------------------------------ dependencies, dates, blocks

DATE = re.compile(r"\b(20\d\d-\d\d-\d\d)(?:[T ](\d\d:\d\d))?")
BLOCK_WAIT = re.compile(r"\b(wait|waits|waiting|until|after|once|revisit|tabled|parked|later|depends on|"
                        r"blocked (on|by))\b", re.I)


def user_ask(text: str) -> str:
    """The dashboard's own rule (worklog_dashboard.user_ask): "ask", "unsure" or ""."""
    try:
        from ..worklog_dashboard import user_ask as dash_user_ask
        return dash_user_ask(text)
    except Exception:  # noqa: BLE001 - the dashboard module needs aiohttp; tests may not have it
        return "ask" if re.search(r"ACTION for you|needs? your|\buser\b", text or "", re.I) else ""


def deps_and_blocks(snap: Snapshot, st: CoordState) -> list[Action]:
    out: list[Action] = []
    tasks = snap.wl.tasks
    for t in tasks.values():
        if t.status not in ("open", "blocked", "claimed"):
            continue
        missing = [n for n in t.after if n not in tasks]
        if missing and f"dep|{t.num}" not in st.flagged:
            st.flagged[f"dep|{t.num}"] = snap.now
            out.append(Action("dep_missing", t.num, why=f"depends on missing #{missing}", tasks=missing))
        if t.status != "blocked" or t.for_person():
            continue
        if any(n in tasks and tasks[n].status not in ("done", "dropped") for n in t.after):
            continue  # it waits for open work: `wl depends` keeps it out of the pool, that is right
        text = t.result or ""
        refs = [n for n in item_ref_list(text) if n in tasks and n != t.num]
        ended = [n for n in set(refs + list(t.after)) if n in tasks and tasks[n].status in ("done", "dropped")]
        key = f"block|{t.num}|{t.updated}"
        if key in st.flagged:
            continue
        ask = user_ask(text)
        if ended and BLOCK_WAIT.search(text) and ask != "ask":
            st.flagged[key] = snap.now
            out.append(Action("unblock", t.num, why=f"blocked on #{','.join(map(str, sorted(ended)))}, now ended: "
                                                     "reopen", tasks=sorted(ended)))
        elif not ask:
            st.flagged[key] = snap.now
            date = DATE.search(text)
            open_refs = [n for n in refs if tasks[n].status not in ("done", "dropped")]
            fix = (f"defer --until {date.group(1)}" if date else
                   f"depends --on {','.join(map(str, open_refs))}" if open_refs else
                   "defer to a date, or link the job it waits for" if BLOCK_WAIT.search(text) else
                   "reopen (a block is for a user action)")
            out.append(Action("block_no_ask", t.num, why=f"block has no user ask: {fix}"))
    return out


# ------------------------------------------------------------------ claims

def claims(snap: Snapshot, st: CoordState, s: Settings) -> list[Action]:
    out: list[Action] = []
    now = snap.now
    for t in sorted(snap.wl.tasks.values(), key=lambda t: (t.prio, t.num)):
        if t.status != "claimed" or not t.owner:
            continue
        if claim_mode(t.owner, snap, s) == "skip":
            continue  # the bot of the owner's machine runs its claim clock (#1811)
        p = min(max(t.prio, 1), 3)
        at, src = progress_at(t, snap)
        age = now - at
        owner_is_agent = "/" not in t.owner
        p1_key = f"p1|{t.num}|{t.owner}|{int(t.claimed_at)}"
        if (p == 1 and owner_is_agent and s.p1_agent_claim_is_unstarted and t.num not in st.assigned
                and p1_key not in st.flagged and at - t.claimed_at <= 60 and age > s.ack_min[p] * 60
                and not subagent_started(t, snap, at)):
            # A p1 item its agent holds with no work on it since the claim (only heartbeats; the agent's work on
            # other items does not count; its own note, check-in or linked job on the item more than 60 s after the
            # claim does; the source script note right after the add does not): not started (#1098, #1100).
            # Its agent gets it as a dispatch, once per claim (12-09 shadow: #1195-#1200 were dispatched again
            # each 21 min to the same holder).
            st.flagged[p1_key] = now
            out.append(Action("dispatch", t.num, t.owner, why=f"p1 held by {t.owner}, no work on it for "
                                                            f"{age / 60:.0f} min: start a subagent", tasks=[t.num]))
            st.assigned[t.num] = {"agent": t.owner, "at": now, "attempts": 1, "tried": [t.owner], "first": now}
            continue
        waits, w0 = only_waits_since(t, at)
        if waits and now - w0 > s.park_min * 60 and f"park|{t.num}|{w0}" not in st.flagged:
            st.flagged[f"park|{t.num}|{w0}"] = now
            out.append(Action("park", t.num, t.owner, why=f"check-ins only say it waits for {(now - w0) / 60:.0f} min:"
                                                         " use wl depends / defer / link, or release"))
        if age > s.release_min[p] * 60:
            key = f"rel|{t.num}|{t.owner}|{int(at)}"
            if key in st.flagged:
                continue  # shadow and replay: the release was decided already (act mode: it happened)
            # One warning to the claimant, then warn_min to show progress (a note, a commit that names the item, a
            # linked job, a file change in its worktree): new progress starts a new clock (#2313).
            wkey = f"warn|{t.num}|{t.owner}|{int(at)}"
            if s.warn_min > 0 and wkey not in st.flagged:
                st.flagged[wkey] = now
                out.append(Action("warn", t.num, t.owner,
                                  why=f"no progress for {age / 60:.0f} min (last: {src}): the coordinator releases "
                                      f"it in {s.warn_min:.0f} min"))
                continue
            if s.warn_min > 0 and now - st.flagged[wkey] < s.warn_min * 60:
                continue
            st.flagged[key] = now
            loops = [r for r in snap.releases.get(t.num, []) if now - r < DAY]
            warned = f", warned {(now - st.flagged[wkey]) / 60:.0f} min ago" if wkey in st.flagged else ""
            out.append(Action("release", t.num, t.owner,
                              why=f"no progress for {age / 60:.0f} min (last: {src}{warned})"))
            if len(loops) + 1 >= s.loop_releases:
                out += escalate(st, now, s, t.num, "loop", f"#{t.num} released {len(loops) + 1} times in 24 h",
                                to=escalation_target(t, snap, s))
        elif age > s.nudge_min[p] * 60:
            key = f"{t.num}|{t.owner}|{int(at)}"
            if key not in st.nudged:
                st.nudged[key] = now
                out.append(Action("nudge", t.num, t.owner, why=f"no progress for {age / 60:.0f} min (last: {src})"))
    return out


def escalate(st: CoordState, now: float, s: Settings, num: int | None, reason: str, why: str,
             to: str | None = None, repeat_min: float | None = None) -> list[Action]:
    """One escalation message, at most once per item and reason per repeat_min. `to`: the recipient (default
    s.escalate_to); "" = no agent may get it: nothing is sent (#2093)."""
    key = f"{num}|{reason}"
    if now - st.escalated.get(key, 0) < (s.repeat_min if repeat_min is None else repeat_min) * 60:
        return []
    st.escalated[key] = now
    to = s.escalate_to if to is None else to
    return [Action("escalate", num, to, why=why)] if to else []


def escalation_target(t, snap: Snapshot, s: Settings) -> str:
    """The agent that gets an item's escalation: an agent whose topics take the item and that did not pass on it
    (#2093, user 12-24: "Placeframe should not be handling autopilot requests"). The main session (s.escalate_to)
    first, then an agent of this machine that runs, then any agent of this machine, then an agent on another
    machine. "" = no such agent: the item shows on the dashboard only."""
    def ok(g: AgentView) -> bool:
        return (matches(t, g, snap.wl, s.project_prefixes)
                and not any(same_agent(g.name, p) for p in t.passes))
    local = [g for g in snap.agents.values() if ok(g)]
    remote = [g for g in snap.remote.values() if ok(g) and g.name not in snap.agents]
    if any(g.name == s.escalate_to for g in local + remote):
        return s.escalate_to
    for group in ([g for g in local if g.state not in ("stopped", "limit", "login", "hold")], local, remote):
        if group:
            return min(group, key=lambda g: (g.state == "dormant", g.name)).name
    return ""


# ------------------------------------------------------------------ acks and retries

def acked(num: int, a: dict, snap: Snapshot) -> bool:
    t = snap.wl.tasks.get(num)
    if t is None or t.status in ("done", "dropped", "blocked"):
        return True
    first = a.get("first", a["at"])
    new_claim = t.status == "claimed" and t.claimed_at >= first - 1  # claimed after the first dispatch
    last = snap.last_real.get(num)
    if last and last[0] >= a["at"] - 1 and (same_agent(last[1], a["agent"]) or new_claim):
        return True
    if new_claim and t.owner and not same_agent(t.owner, a["agent"]):
        return True  # another agent took it (a claim older than the dispatch is not an ack: 12-09 shadow, #1195)
    return snap.working.get(num, 0) >= a["at"]


def not_ready(t, snap: Snapshot) -> bool:
    """An open item that left the pool after its dispatch: deferred, waits for open work, or for a person."""
    return t.status == "open" and bool(snap.wl.waits(t, snap.now))


def follow_up(snap: Snapshot, st: CoordState, s: Settings, eligible: list[AgentView]) -> list[Action]:
    out: list[Action] = []
    now = snap.now
    for num, a in list(st.assigned.items()):
        if acked(num, a, snap):
            st.acks.append((num, round(now - a.get("first", a["at"]))))
            st.flagged[f"acked|{num}"] = now  # no new dispatch while the acking agent starts it (assign)
            del st.assigned[num]
            continue
        t = snap.wl.tasks[num]
        if not_ready(t, snap):
            del st.assigned[num]  # 12-09 shadow: #1238 was deferred, the dispatch was still sent again
            continue
        p = min(max(t.prio, 1), 3)
        if now - a["at"] < s.ack_min[p] * 60:
            continue
        if a["attempts"] <= s.resends:
            a["attempts"] += 1
            a["at"] = now
            out.append(Action("resend", num, a["agent"], why=f"no ack in {s.ack_min[p]:.0f} min (attempt "
                                                              f"{a['attempts']})", tasks=[num]))
            continue
        others = [g for g in eligible if g.name not in a["tried"] and matches(t, g, snap.wl, s.project_prefixes)
                  and g.name not in t.passes]
        if others:
            g = min(others, key=lambda g: (g.state == "dormant", len(g.busy_subs)))
            prev = a["agent"]
            a.update(agent=g.name, at=now, attempts=1)
            a["tried"].append(g.name)
            if t.status == "claimed" and same_agent(t.owner, prev):
                # The p1 dispatch to its holder: free the claim, so that the next agent can claim it.
                out.append(Action("release", num, t.owner, why=f"no ack from {prev}: given to {g.name}"))
            out.append(Action("reassign", num, g.name, why=f"no ack from {prev}", tasks=[num]))
            continue
        del st.assigned[num]
        st.flagged[f"hold|{num}"] = now  # not dispatched again before the escalation's repeat time
        out += escalate(st, now, s, num, "no-ack", f"#{num}: no agent acked the dispatch ({', '.join(a['tried'])})",
                        to=escalation_target(t, snap, s))
    return out


# ------------------------------------------------------------------ assignment by capacity

def capacity(snap: Snapshot, st: CoordState, s: Settings) -> dict[str, dict]:
    """Per agent: busy subagents, dispatches in flight, its target and free slots; the machine cap is shared."""
    out = {}
    for g in snap.agents.values():
        flight = sum(1 for a in st.assigned.values() if a["agent"] == g.name)
        out[g.name] = {"busy": len(g.busy_subs), "in_flight": flight, "state": g.state}
    return out


def affine_agent(t, snap: Snapshot, eligible: list[AgentView], s: Settings) -> AgentView | None:
    """The eligible agent whose subagent (or itself) last worked on the item in the last affinity_h hours: it gets
    the item back (its branch, worktree and notes are there), also outside its topics. Not when it passed, and a
    project item only to that project's agents."""
    last = snap.last_worker.get(t.num)
    if not last or snap.now - last[0] > s.affinity_h * 3600:
        return None
    name = last[1].split("/")[0]
    g = next((g for g in eligible if g.name == name), None)
    if g is None or not g.bg_ok or name in t.passes:
        return None
    project = project_of(t, snap.wl, s.project_prefixes)
    return g if not project or name.startswith(project) else None


def assign(snap: Snapshot, st: CoordState, s: Settings, eligible: list[AgentView],
           released: set[int] = frozenset()) -> tuple[list[Action], dict]:
    """Ready items, best first, to the eligible agents of their topic with free subagent capacity (fewest busy
    first). `released`: items this tick releases (ready now; the worklog event comes later)."""
    now = snap.now
    cap = capacity(snap, st, s)

    def mkey(g: AgentView) -> str:
        return machine_key(g.machine) if snap.machine else ""

    # The subagent cap is per machine (user 12-07: 20 on a machine): each machine's agents share their own.
    free_machine: dict[str, int] = {}
    for g in snap.agents.values():
        free_machine.setdefault(mkey(g), s.subagent_cap)
        free_machine[mkey(g)] -= cap[g.name]["busy"] + cap[g.name]["in_flight"]
    claimed_files: set[str] = set()
    for t in snap.wl.tasks.values():
        if t.status == "claimed" and t.files:
            claimed_files |= {f.strip() for f in t.files.split(",") if f.strip()}
    batches: dict[str, list[int]] = {}
    out: list[Action] = []
    want: dict[str, int] = {g.name: 0 for g in eligible}
    ready = snap.wl.ready(now=now)
    for n in released:
        t = snap.wl.tasks[n]
        if not snap.wl.waits(t, now):
            ready.append(t)
    ready.sort(key=lambda t: (t.prio, t.num))
    for t in ready:
        if t.num in st.assigned or f"dupdrop|{t.num}" in st.flagged:
            continue  # in flight, or dropped as a duplicate
        if now - st.flagged.get(f"hold|{t.num}", 0) < s.repeat_min * 60:
            continue  # no agent acked it: escalated, held until the escalation repeats
        p = min(max(t.prio, 1), 3)
        if now - st.flagged.get(f"acked|{t.num}", 0) < s.ack_min[p] * 60:
            continue  # an agent acked it a moment ago and starts it (its claim comes next)
        if (not source_key(t) and not t.created_by.startswith(("harness@", "coordinator@"))
                and now - t.created < s.new_grace_min * 60):
            continue  # an agent filed it just now: it may start it itself
        topical = [g for g in snap.agents.values() if matches(t, g, snap.wl, s.project_prefixes)]
        open_to = [g for g in topical if g.name not in t.passes]
        cands = [g for g in eligible if g in open_to and g.bg_ok]
        prev = affine_agent(t, snap, eligible, s)
        if prev and prev not in cands:
            cands.append(prev)
        for g in cands:
            want[g.name] += 1
        files = {f.strip() for f in t.files.split(",") if f.strip()} if t.files else set()
        if files & claimed_files:
            continue  # protects the work: another claim edits these files
        if not cands and not open_to and elsewhere(t, snap, s):
            continue  # an agent on another machine takes it: its bot assigns it (not an orphan here)
        if not cands:
            reason = ("no agent takes its topic" if not topical else "every agent of its topic passed"
                      if not open_to else "its agents are stopped, dormant or at their limit")
            if now - (t.open_since or t.created) > s.ack_min[p] * 60:
                # #2093: only to an agent of its topic that did not pass; with no such agent, the orphan line on the
                # dashboard only. At most once per orphan_repeat_min (the 12 h re-sends were noise).
                to = escalation_target(t, snap, s)
                key = f"{t.num}|orphan"
                if now - st.escalated.get(key, 0) >= s.orphan_repeat_min * 60:
                    # the orphan line only with its escalation (12-09 shadow: 2 944 of 3 328 lines)
                    out += [Action("orphan", t.num, why=reason)] + escalate(
                        st, now, s, t.num, "orphan", f"#{t.num} has no agent: {reason}", to=to,
                        repeat_min=s.orphan_repeat_min)
            continue
        free = [g for g in cands if cap[g.name]["busy"] + cap[g.name]["in_flight"] < s.agent_cap
                and free_machine.get(mkey(g), 0) > 0]
        if not free:
            continue  # back-pressure: the agent or its machine is at its subagent cap
        # The agent that worked on it before; else the least loaded agent; on a tie an active agent before a
        # dormant one (D6: dormant placeframe* agents take work too).
        g = prev if prev in free else min(free, key=lambda g: (cap[g.name]["busy"] + cap[g.name]["in_flight"],
                                                              g.state == "dormant", g.state != "idle", g.name))
        cap[g.name]["in_flight"] += 1
        for c in cands:
            want[c.name] -= 1  # given out: no more demand from this item
        free_machine[mkey(g)] -= 1
        claimed_files |= files
        st.assigned[t.num] = {"agent": g.name, "at": now, "attempts": 1, "tried": [g.name], "first": now}
        batches.setdefault(g.name, []).append(t.num)
    for name, nums in batches.items():
        for i in range(0, len(nums), s.batch):
            part = nums[i:i + s.batch]
            out.append(Action("dispatch", part[0], name, why=f"start {len(part)} subagent(s)", tasks=part))
    for name in cap:
        c = cap[name]
        c["target"] = min(s.agent_cap, c["busy"] + c["in_flight"] + want.get(name, 0))
        c["signal"] = "up" if c["target"] > c["busy"] else "down" if c["busy"] > c["target"] else "hold"
    return out, cap


def elsewhere(t, snap: Snapshot, s: Settings) -> bool:
    """No agent of this machine takes the item's topic (or every one passed on it, #2093), but an agent on another
    machine takes it and did not pass."""
    def open_to(g: AgentView) -> bool:
        return matches(t, g, snap.wl, s.project_prefixes) and not any(same_agent(g.name, p) for p in t.passes)
    if any(open_to(g) for g in snap.agents.values()):
        return False
    return any(open_to(g) for g in snap.remote.values())


# ------------------------------------------------------------------ one tick

def decide(snap: Snapshot, st: CoordState, s: Settings, followups: bool = True) -> tuple[list[Action], dict]:
    """All actions of one tick, and the capacity view (for the metrics and the dashboard).

    followups=False (the replay over history): a dispatch waits for its ack with no resend or reassign,
    because the history cannot answer a dispatch that was never sent."""
    st.prune(snap.now)
    st.remember_working(snap)
    eligible = [g for g in snap.agents.values() if g.eligible(s.wake_dormant, s.wake_dormant_prefixes)]
    if followups:
        actions = follow_up(snap, st, s, eligible)
    else:
        actions = []
        for num, a in list(st.assigned.items()):
            if acked(num, a, snap):
                st.acks.append((num, round(snap.now - a.get("first", a["at"]))))
                del st.assigned[num]
    actions += dedupe(snap, st, s)
    actions += deps_and_blocks(snap, st)
    actions += claims(snap, st, s)
    actions += check_views(snap, st, s)
    released = {a.task for a in actions if a.kind == "release"}
    more, cap = assign(snap, st, s, eligible, released)
    actions += more
    tag_shadow(actions, snap, s)
    return actions, cap


def metrics(snap: Snapshot, st: CoordState, s: Settings, cap: dict) -> dict:
    """The numbers of one tick (data/wlcoord/metrics.jsonl and the dashboard)."""
    now = snap.now
    tasks = snap.wl.tasks.values()
    ready_all = snap.wl.ready(now=now)
    ready = [t for t in ready_all if not elsewhere(t, snap, s)]  # other machines' items are not this one's backlog
    stall_h = 0.0
    for t in tasks:
        if t.status == "claimed":
            at, _ = progress_at(t, snap)
            stall_h += max(0.0, now - at - s.nudge_min[min(max(t.prio, 1), 3)] * 60) / 3600
    recent = [snap.first_real[n] - t.created for n, t in snap.wl.tasks.items()
              if n in snap.first_real and now - t.created < DAY]
    recent.sort()
    idle_with_ready = [n for n, c in cap.items() if c.get("signal") == "up" and c["busy"] == 0]
    return {
        "t": round(now), "open": sum(t.status == "open" for t in tasks),
        "claimed": sum(t.status == "claimed" for t in tasks), "blocked": sum(t.status == "blocked" for t in tasks),
        "ready": len(ready), "ready_elsewhere": len(ready_all) - len(ready), "ready_unassigned": sum(t.num not in st.assigned for t in ready),
        "oldest_ready_min": round(max((now - (t.open_since or t.created) for t in ready), default=0) / 60),
        "assigned_unacked": len(st.assigned),
        "busy_subagents": sum(c["busy"] for c in cap.values()),
        "agents_idle_with_ready": len(idle_with_ready),
        "stall_hours": round(stall_h, 2),
        "ttfa_median_min_24h": round(recent[len(recent) // 2] / 60, 1) if recent else None,
        "ack_median_min": (round(sorted(x for _, x in st.acks[-50:])[len(st.acks[-50:]) // 2] / 60, 1)
                           if st.acks else None),
        # Covered machines (#1811): mode, and "view" (agents dispatched to), "no view" (online, no view) or "offline".
        "machines": {m: {"mode": mode, "view": "view" if m in snap.views else
                         "offline" if offline(snap, s, m) else "no view"}
                     for m, mode in sorted(s.machines.items()) if snap.machine and m != snap.machine},
    }
