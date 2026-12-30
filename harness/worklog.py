"""Shared worklog: tasks, claims, check-ins, leases and messages for every agent.

All harness bots on a Discord server share one worklog. Each change is an
*event* posted to the #worklog channel (see worklog_service.py); every bot
replays the same events in the same order (Discord message ids are globally
ordered), so all machines agree on who holds what. This module is the part
with no Discord in it: the event rules (Worklog.apply) and the `wl` commands
agents run (run_command), which read local state and return events to post.

Rules worth knowing:
- a claim held by another worker is refused unless it has lapsed: no check-in
  for CHECKIN_EVERY seconds (the owning harness also releases it then);
- check-ins carry a progress line of at most CHECKIN_WORDS words;
- a lease held by someone else is refused until it expires, unless the request has a
  higher lease priority: then the holder is asked to yield (see LEASE_PRIOS).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shlex
import time
from datetime import datetime, timezone
from dataclasses import dataclass, field

from .progress import LinkSpan, spans_since

CHECKIN_EVERY = 30 * 60  # seconds a claim stays valid without a check-in
CHECKIN_WORDS = 10
GONE_AFTER = 3 * 86400  # status hides an agent not seen this long (and holding no claim)
GONE_AFTER_SUB = 2 * 3600  # ... and a subagent (`<agent>/sub-N`) after this long
GONE_AFTER_TERMINAL = 86400  # ... and a worker no harness bot runs (a terminal session) after this long
STALE_AFTER = CHECKIN_EVERY  # a worker not seen for this long (or holding a lapsed claim) is stale
DISCORD_EPOCH_MS = 1420070400000
OPS = {"register", "add", "claim", "checkin", "note", "done", "block", "release",
       "reopen", "drop", "lease", "unlease", "send", "depends", "pass", "update", "updated", "area",
       "part", "long", "area_set", "topic_parent", "topic", "topic_set", "focus", "defer", "link", "agents"}
# The worklog coordinator on other machines (#1811, docs/worklog_coordinator.md 2.11 and step 6). One coordinator
# (harness/wlcoord) holds the lease COORD_LEASE; its "why" names the machines it covers: "act on m1,m2; shadow on m3".
# The bot of a machine in that list posts its agent view as an "agents" event (Worklog.machine_views): the coordinator
# reads it and dispatches to that machine's agents. On an "act" machine the bot's own dispatch, offers, claim clock,
# stall check and idle-monitor actions 1, 2 and 5 stand down while the lease is live; when the lease ends (the
# coordinator stopped), they run again. A bot with older code refuses the "agents" event (unknown event).
COORD_LEASE = "wlcoord"
COORD_COVER_RE = re.compile(r"\b(act|shadow) on ([\w.,-]+)")
# Linked jobs (`wl link N --unit U | --job ID | --watch FILE`; Task.links; harness/linkjobs.py): the idle
# monitor of the machine that runs the job counts its progress as progress on the claim. A bot with older
# code refuses the "link" event (unknown event).
LINK_KINDS = ("unit", "job", "watch")
LINK_MAX = 10  # linked jobs per work item
# The events that can start or end a link span (Worklog.link_history, #2328): link, and the status changes.
LINK_SPAN_OPS = frozenset({"link", "done", "drop", "reopen", "release", "block", "claim"})
# A "not before" time of a work item (`wl defer N --until DATE`, `wl add --until DATE`): until then
# the item is not ready (dispatch, offers, `wl next`, the idle monitor skip it). A bot with older code
# refuses the "defer" event (unknown event) and ignores the "until" field of an "add" event.
# Focus (`wl focus`, the dashboard "Talk to <agent> now", `/focus`): a person asks a top-level
# agent to answer them first about one work item. It ends with "off", or FOCUS_IDLE_MIN (or the
# given minutes) after the person's last message to that agent.
FOCUS_IDLE_MIN = 30
TOPIC_MAX = 100  # characters in a work item's topic (`wl topic-set`)
# Topics (the "area" ops and fields in the wire events: the old names, kept so older
# bots keep working; "topic"/"topic_set" ops and "topic"/"topics" fields are taken too)
# can have a parent topic (`wl topic-parent`). The parents are state of the worklog
# (the "topic_parent" event), not part of the work items: a topic is shown as its path
# ("placeframe/app"), and a worker that takes work in a topic also takes work in all
# its subtopics.
TOPIC_DEPTH = 8  # at most this many parents above a topic
# A person, not an agent: a dashboard name (human:...) or a login with a domain
# (the Tailscale login, e.g. jo@example.com). Agent names end in a machine name, with no dot.
PERSON_RE = re.compile(r"^(human:.+|[^@/\s]+@[^@/\s]+\.[^@/\s]+)$")
# A work item for a person, not for an agent: its title names a human owner, e.g.
# "Review cloud migration (owner: arnab, human)". It is not ready work for agents (no dispatch,
# no offer, no idle-monitor clock).
HUMAN_OWNER_RE = re.compile(r"\bowner:\s*[^)\]\n]*\bhuman\b", re.I)
OWNER_NAME_RE = re.compile(r"\bowner:\s*([^,)\]\n]+)", re.I)  # the owner's name in such a title
# Characters in one message or note (`wl send`, `wl note`, a dashboard reply) and in a
# work item description (`wl add --desc`, the dashboard New work item form).
TEXT_MAX = 20_000
# An event too long for one Discord message goes to #worklog in parts (see split_event).
# These events become a "long" event that old bots refuse (they must not show half a
# message); the value is the field that is split.
LONG_FIELDS = {"send": "text", "note": "text", "area": "note", "topic": "note"}
# These events keep their op and carry the start of the field, so an old bot applies
# them too (with the shorter text) and every bot counts work items and states the same.
INLINE_FIELDS = {"add": "desc", "done": "text", "block": "text", "release": "text",
                 "drop": "text", "pass": "text"}
PREVIEW = 500  # wire characters of the field that an inline long event keeps
# Lease priorities (`wl lease NAME --prio P`, #993). A lease event with no "prio" is "normal" (old `wl`,
# old events). A request with a higher priority than the live lease's is a yield request: the holder gets a
# message and the flag (`wl lease-check NAME` exits LEASE_CHECK_YIELD; the bot writes LEASE_FLAG_DIR/<NAME>),
# and the lease ends LEASE_YIELD_GRACE after the request even if the holder does not release it. After that
# the resource is kept for the requester for LEASE_RESERVE seconds. A bot with older code ignores "prio" and
# refuses the request (the lease is held), so the holder's lease runs to its own end there.
LEASE_PRIOS = {"research": 1, "normal": 2, "user-test": 3}
LEASE_PRIO_ALIASES = {"low": "research", "measure": "research", "measurement": "research",
                      "default": "normal", "user": "user-test", "high": "user-test"}
LEASE_RESEARCH_MAX = 20 * 60  # longest research lease (and renewal); a higher-priority request stops renewals
LEASE_YIELD_GRACE = 2 * 60  # a yield request ends the lease this long after it at the latest
LEASE_RESERVE = 10 * 60  # after the grace, only the requester (or a higher priority) can take the resource
LEASE_CHECK_YIELD = 3  # `wl lease-check` exit code: a yield is requested; stop at the next safe point
LEASE_CHECK_LOST = 4  # `wl lease-check --as W` exit code: W does not hold the lease (ended or taken)


# A release never reopens a finished work item (#1115, 12-09: harness@arcade-rtx5070 woke from sleep with a 30-hour-old
# view, released 16 claims it thought lapsed, and so reopened 13 done items). Only `wl reopen` reopens. For events from
# this time on; older events replay with the old rule, so the history does not change.
RELEASE_DONE_FROM = 1796832000.0  # 2026-12-09 16:00 UTC (#1361: was 1797508800, 12-17 12:00 UTC)

# The worklog canon (#1340): fixes to the event history, the same on every machine. Item numbers count the "add"
# events in id order, so a bot that lost an event, or had one more, gave other numbers to all later items. In
# 12-07..12-11 28palomas-rtx3090 lacked 3 add events (it re-posted them) and acerhelios300 lacked 1; their agents
# used their own numbers. The canon makes every machine count like 28palomas-rtx3090:
# - "skip": ids of events that are not applied (the 3 add events that 28palomas-rtx3090 never had, and 2 releases
#   by another machine of 28palomas-rtx3090 claims that 28palomas-rtx3090 never had: they would reopen done items);
# - "renumber": per bot ("via"), item number ranges [first, last, delta]: an item number in an event from that bot
#   becomes number + delta. It applies only to events posted with an older canon ("canon" field < version):
#   bots with this code put "canon": CANON.version in each event they post.
#   A harness release of another machine's agent's claim (and its "was released" message) is about the item that
#   agent claimed, so the rules of that agent's machine apply (28palomas-rtx3090: none).
CANON_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "worklog_canon.json")


@dataclass(frozen=True)
class Canon:
    version: int = 0
    skip: frozenset = frozenset()
    renumber: dict = field(default_factory=dict)  # via (bot id) -> [(first, last, delta)]
    machines: dict = field(default_factory=dict)  # machine name -> via (bot id), for the bots in renumber

    @classmethod
    def load(cls, path: str = CANON_FILE) -> Canon:
        try:
            with open(path) as f:
                data = json.load(f)
        except FileNotFoundError:
            return cls()
        rules = data.get("renumber", [])
        return cls(int(data.get("version", 0)), frozenset(int(i) for i in data.get("skip", {})),
                   {int(r["via"]): [tuple(int(x) for x in span) for span in r["ranges"]] for r in rules},
                   {str(r["machine"]): int(r["via"]) for r in rules if r.get("machine")})

    def num(self, via, n: int) -> int:
        for first, last, delta in self.renumber.get(via, ()):
            if first <= n <= last:
                return n + delta
        return n

    def fix(self, ev: dict) -> dict:
        """The event with its item numbers in the canon numbering."""
        if _int(ev.get("canon")) >= self.version:
            return ev
        via = _int(ev.get("via"))
        by = str(ev.get("by", ""))
        if by.startswith("harness@"):
            subject = ""
            if ev.get("op") == "release":
                m = re.match(r"no check-in from (\S+)", str(ev.get("text", "")))
                subject = str(ev.get("owner") or (m.group(1) if m else ""))
            elif ev.get("op") == "send" and "was released" in str(ev.get("text", "")):
                subject = str(ev.get("to", ""))
            machine = subject.split("/")[0].partition("@")[2]
            if machine and machine != by.partition("@")[2]:
                via = self.machines.get(machine, 0)
        if via not in self.renumber:
            return ev
        out = dict(ev)
        if _int(ev.get("task")):
            out["task"] = self.num(via, _int(ev["task"]))
        if ev.get("after"):
            out["after"] = [self.num(via, n) for n in _nums(ev["after"])]
        return out


CANON = Canon.load()


def harness_release(machine: str, task, text: str) -> dict:
    """A release event that a harness duty posts. It names the claim it releases (owner and status as this bot sees
    them): a bot with a stale view (asleep, disconnected) posts a release that every bot refuses."""
    return {"op": "release", "by": f"harness@{machine}", "task": task.num, "harness": True, "text": text,
            "owner": task.owner, "expect": task.status}


def event_time(event_id: int) -> float:
    """Unix time of a Discord message id (a snowflake)."""
    return ((event_id >> 22) + DISCORD_EPOCH_MS) / 1000


def fmt_time(t: float | None) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(t)) if t else "-"


HEARTBEAT_TEXT = "provider process active; automatic heartbeat"
DISPATCHED_TEXT = "dispatched by the harness"  # the text of the claim that a dispatch posts
# A check-in that says the work waits (for an update, memory, production, ...) is not progress.
WAIT_RE = re.compile(r"\b(wait|waits|waiting|queued|pending|starts after|resumes after|start after)\b", re.I)
# A pass reason that says the user paused or stopped the work item (#1479): that is a block, depends or defer.
PAUSED_RE = re.compile(r"\b(user\b[^.;]*\b(paus\w*|stopp?(ed|s)?|halt\w*)\b"
                       r"|(paus\w*|stopp(ed)?|halted)\b[^.;]*\bby (the )?user\b"
                       r"|(only )?(when|until) the user (says|tells|gives|asks|wants))", re.I)


def no_progress(task: Task, now: float) -> tuple[float, str]:
    """(seconds since the owner's last real progress on its claim, the kind of the check-ins since then).

    Real progress: the claim, a note by the owner (or its agent or subagent) with content, or a
    check-in that is not an automatic heartbeat, does not say it waits, and is not the same text as
    the check-in before it. Kind: "heartbeat" (only automatic heartbeats keep the claim), "waits"
    (the check-ins only say it waits), or "" (the last event was real progress)."""
    since, kind, prev = task.claimed_at or task.checkin_at, "", None
    for at, by, text in task.notes:
        if at < since or not same_agent(task.owner, by):
            continue
        if not text.startswith("[check-in] "):
            if not text.startswith("["):  # a note with content ([done]/[blocked]/... are not notes)
                since, kind = at, ""
            continue
        line = text[len("[check-in] "):]
        if line == HEARTBEAT_TEXT:
            kind = kind or "heartbeat"
        elif WAIT_RE.search(line) or line == prev:
            kind = "waits"
        else:
            since, kind = at, ""
        prev = line
    return max(0.0, now - since), kind


# The events that show real work by their sender (an agent or a subagent). Not: register, focus, the
# parts of a long event, update events; and not a check-in that is an automatic heartbeat or only
# says that the work waits (no_progress uses the same rule).
ACTIVITY_OPS = frozenset({"add", "claim", "note", "done", "block", "release", "drop", "reopen", "depends", "defer",
                          "pass", "send", "topic", "topic_set", "area", "area_set", "lease", "unlease", "long",
                          "link"})


def is_activity(ev: dict) -> bool:
    """The event shows real activity of its sender (for idle seconds)."""
    op = ev.get("op")
    if ev.get("harness"):
        return False
    if op == "claim" and str(ev.get("text", "")).strip() == DISPATCHED_TEXT:
        return False  # the harness claims a dispatched work item in the agent's name
    if op == "checkin":
        line = str(ev.get("text", "")).strip()
        return bool(line) and line != HEARTBEAT_TEXT and not WAIT_RE.search(line)
    return op in ACTIVITY_OPS


def same_agent(a: str, b: str) -> bool:
    """a and b are one agent: the same worker, or an agent and its subagent (agent/sub-x), or two
    subagents of one agent."""
    return bool(a) and bool(b) and a.split("/")[0] == b.split("/")[0]


def lease_prio(value) -> int | None:
    """The lease priority of an event's "prio" (a name, an alias or a number); None: not one."""
    if value in (None, ""):
        return LEASE_PRIOS["normal"]
    if isinstance(value, int) and not isinstance(value, bool):
        return value if value in LEASE_PRIOS.values() else None
    name = str(value).strip().lower()
    return LEASE_PRIOS.get(LEASE_PRIO_ALIASES.get(name, name))


def prio_name(prio: int) -> str:
    return next((k for k, v in LEASE_PRIOS.items() if v == prio), str(prio))


def words(text: str) -> int:
    return len(text.split())


@dataclass
class Worker:
    name: str
    machine: str = ""
    bot: int = 0  # Discord user id of the harness bot running this worker (0: none)
    channel: int = 0  # its Discord channel for harness notifications
    desc: str = ""
    session: str = ""
    seen: float = 0.0
    topics: list[str] = field(default_factory=list)  # extra topics it takes work in (`wl topics`)
    active: float = 0.0  # its last real activity (is_activity): the idle monitor's idle seconds


@dataclass
class Task:
    num: int
    title: str
    desc: str = ""
    topic: str = ""
    files: str = ""
    prio: int = 2
    status: str = "open"  # open | claimed | blocked | done | dropped
    owner: str = ""
    last_owner: str = ""  # the latest claimant; kept after a release (coordinator.last_worker, #1263)
    created_by: str = ""
    created: float = 0.0
    updated: float = 0.0
    checkin_at: float = 0.0  # last claim or check-in by the owner
    claimed_at: float = 0.0  # when the current owner claimed it
    open_since: float = 0.0  # when it became open with no owner (created, released, reopened)
    progress: str = ""  # the owner's latest check-in line
    via: int = 0  # the bot that posted the latest claim or check-in (it releases a lapsed one)
    result: str = ""
    result_at: float = 0.0  # when `result` was set (wl done / wl block with a text)
    blocked_at: float = 0.0  # the latest `wl block`, with or without a text (#2650: a stale result)
    notes: list[tuple[float, str, str]] = field(default_factory=list)
    after: list[int] = field(default_factory=list)  # tasks that must be done (or dropped) before this one
    passes: dict[str, str] = field(default_factory=dict)  # worker -> why it didn't take this task
    until: float = 0.0  # "not before": the item is not ready before this time (0: none; `wl defer`)
    links: list[dict] = field(default_factory=list)  # linked jobs: {"kind", "target", "machine", "by", "at"}

    def deferred(self, now: float) -> bool:
        """The item has a "not before" time that is still in the future."""
        return self.until > now

    def for_person(self) -> bool:
        """The work item is for a human owner (HUMAN_OWNER_RE in its title): agents do not take it."""
        return bool(HUMAN_OWNER_RE.search(self.title))

    def person(self) -> str:
        """The human owner's name in the title ("owner: arnab, human" -> "arnab"), or "" when none."""
        if not self.for_person():
            return ""
        m = OWNER_NAME_RE.search(self.title)
        name = m.group(1).strip() if m else ""
        return "" if name.lower() == "human" else name

    def lapsed(self, now: float) -> bool:
        return self.status == "claimed" and now - self.checkin_at > CHECKIN_EVERY


@dataclass
class Lease:
    resource: str
    owner: str
    why: str
    since: float
    expires: float
    prio: int = LEASE_PRIOS["normal"]


@dataclass
class LeaseWait:
    """A higher-priority request for a held lease (a yield request), kept until the requester takes it."""
    by: str
    prio: int
    why: str
    at: float
    deadline: float  # the holder's lease ends at this time at the latest
    until: float  # the resource is kept for the requester until this time


class CodedText(str):
    """Command output with its own exit code for `wl` (`wl lease-check`)."""
    code: int = 0

    def __new__(cls, text: str, code: int) -> CodedText:
        obj = super().__new__(cls, text)
        obj.code = code
        return obj


@dataclass
class Message:
    id: int  # the event id
    sender: str
    to: str
    task: int | None
    at: float
    text: str


class Worklog:
    """State rebuilt by applying events in id order; nothing else changes it."""

    def __init__(self, canon: Canon | None = None) -> None:
        self.canon = CANON if canon is None else canon
        self.workers: dict[str, Worker] = {}
        self.tasks: dict[int, Task] = {}
        self.leases: dict[str, Lease] = {}
        self.lease_waits: dict[str, LeaseWait] = {}  # resource -> its yield request (LEASE_PRIOS)
        self.messages: list[Message] = []
        self.history: list[tuple[float, str, str]] = []  # (time, who, what)
        self.results: dict[int, tuple[bool, str]] = {}  # event id -> outcome
        # `/update all` requests, by event id: who asked, when, where to report, and
        # each machine's result ({machine: {"ok", "text", "old", "new", "at"}}).
        self.updates: dict[int, dict] = {}
        # Details per topic (the key is topic_key(topic)): web links (label -> URL)
        # and notes [(time, by, text)].
        self.topics: dict[str, dict] = {}
        # The parent of each topic that has one: norm_topic(topic) -> norm_topic(parent).
        self.topic_parents: dict[str, str] = {}
        # Focus per top-level agent: {"task", "by", "since", "until", "minutes"} (see focus_of).
        self.focus: dict[str, dict] = {}
        # The agent view of each machine's bot ("agents" events, #1811): machine -> {"at", "by", "agents", "working",
        # "jobs", "hold"}. Only the latest view per machine.
        self.machine_views: dict[str, dict] = {}
        # The spans of each `wl link` (#2328, harness/progress.py): also of done items and removed links.
        self.link_history: list[LinkSpan] = []
        self._open_links: dict[tuple[int, str, str], LinkSpan] = {}
        self.last_id = 0
        self._event_id = 0
        self._parts: dict[tuple[str, str], dict[int, str]] = {}  # (by, group) -> {k: text}

    # ------------------------------------------------------------------ rules
    def apply(self, event_id: int, ev: dict) -> tuple[bool, str]:
        """Apply one event; returns (accepted, outcome text) and records it."""
        t = event_time(event_id)
        self.last_id = max(self.last_id, event_id)
        if event_id in self.canon.skip:
            return self._done(event_id, False, "left out by the worklog canon (#1340)")
        ev = self.canon.fix(ev)
        by = str(ev.get("by", ""))
        op = ev.get("op")
        if op not in OPS or not by:
            return self._done(event_id, False, f"unknown event {op!r}")
        w = self.workers.setdefault(by, Worker(by))
        w.seen = max(w.seen, t)
        self._event_id = event_id
        if op in INLINE_FIELDS and ev.get("group"):
            ev = self._join_inline(by, op, ev)
        ok, text = getattr(self, f"_op_{op}")(by, t, ev)
        if ok and op in LINK_SPAN_OPS:
            task = self._task(ev)
            if task is not None:
                self._sync_links(task, t)
        if ok and is_activity(ev):
            w.active = max(w.active, t)
        if ok and op != "part":
            self.history.append((t, by, text))
        return self._done(event_id, ok, text)

    def _sync_links(self, task: Task, t: float) -> None:
        """Keep link_history in step with the item's links: a link that is gone (`--off`), or all links of a done or
        dropped item, end at t; a link with no open span (a new link, or a reopen) starts one at t."""
        live = {} if task.status in ("done", "dropped") else {(task.num, x["kind"], x["target"]): x for x in task.links}
        for k in [k for k in self._open_links if k[0] == task.num and k not in live]:
            self._open_links.pop(k).end = t
        for k, x in live.items():
            if k not in self._open_links:
                span = LinkSpan(task.num, x["kind"], x["target"], str(x.get("machine", "")), str(x.get("by", "")), t)
                self._open_links[k] = span
                self.link_history.append(span)

    def links_since(self, since: float = 0.0, kind: str = "", task: int | None = None,
                    target: str = "") -> list[LinkSpan]:
        """The link spans live at or after `since` (progress.spans_since)."""
        return spans_since(self.link_history, since, kind, task, target)

    def _done(self, event_id: int, ok: bool, text: str) -> tuple[bool, str]:
        self.results[event_id] = (ok, text)
        return ok, text

    def _task(self, ev: dict) -> Task | None:
        try:
            return self.tasks.get(int(ev.get("task")))
        except (TypeError, ValueError):
            return None

    def _op_register(self, by, t, ev):
        w = self.workers[by]
        for key in ("machine", "desc", "session"):
            if ev.get(key):
                setattr(w, key, str(ev[key]))
        for key in ("bot", "channel"):
            if ev.get(key):
                setattr(w, key, int(ev[key]))
        topics = ev["topics"] if "topics" in ev else ev.get("areas")  # "areas": the old field name
        if isinstance(topics, list):
            w.topics = [norm_topic(a) for a in topics if norm_topic(a)]
            return True, f"{by} works in the topics: " + (", ".join(w.topics) or "(its folder and name only)")
        return True, "registered"

    def _op_add(self, by, t, ev):
        num = len(self.tasks) + 1
        self.tasks[num] = Task(
            num, str(ev.get("title", "")).strip() or "(untitled)", desc=str(ev.get("desc", "")),
            topic=self._topic_from_path(str(ev.get("topic") or ev.get("area", ""))), files=str(ev.get("files", "")),
            prio=int(ev.get("prio", 2) or 2), created_by=by, created=t, updated=t,
            after=_nums(ev.get("after")), open_since=t, until=_until(ev.get("until")),
        )
        if ev.get("owner"):
            task = self.tasks[num]
            task.owner, task.status, task.checkin_at, task.claimed_at = str(ev["owner"]), "claimed", t, t
        if ev.get("for"):  # --owner of a busy agent: the item stays open (run_command, #1213)
            return True, (f"added #{num} {self.tasks[num].title} (open, not claimed for {ev['for']}: "
                          "it holds a claim; it claims this item when it starts)")
        return True, f"added #{num} {self.tasks[num].title}"

    def _op_claim(self, by, t, ev):
        task = self._task(ev)
        if task is None:
            return False, f"no work item #{ev.get('task')}"
        if task.status in ("done", "dropped"):
            return False, f"#{task.num} is {task.status}"
        if task.owner and task.owner != by and task.status == "claimed" and not task.lapsed(t):
            return False, (f"#{task.num} is held by {task.owner} (last check-in "
                           f"{fmt_time(task.checkin_at)}). Message them instead.")
        took = task.owner and task.owner != by
        if took:
            self.messages.append(Message(-len(self.messages) - 1, by, task.owner, task.num, t,
                                         f"I took over #{task.num} '{task.title}': your claim had lapsed."))
        if task.owner != by or task.status != "claimed":
            task.claimed_at = t
        task.owner, task.status, task.checkin_at, task.updated = by, "claimed", t, t
        task.last_owner = by
        task.progress = str(ev.get("text", "")).strip()
        task.via = int(ev.get("via") or 0)
        return True, f"claimed #{task.num} {task.title}"

    def _op_checkin(self, by, t, ev):
        task = self._task(ev)
        text = str(ev.get("text", "")).strip()
        if task is None:
            return False, f"no work item #{ev.get('task')}"
        if task.status != "claimed" or not (task.owner == by or (ev.get("family") and same_agent(task.owner, by))):
            return False, f"#{task.num} isn't claimed by {by}"
        if not text or words(text) > CHECKIN_WORDS:
            return False, f"a check-in needs 1-{CHECKIN_WORDS} words of progress"
        task.checkin_at, task.updated, task.progress = t, t, text
        task.via = int(ev.get("via") or task.via)
        task.notes.append((t, by, f"[check-in] {text}"))
        return True, f"#{task.num} check-in: {text}"

    def _op_note(self, by, t, ev):
        task = self._task(ev)
        if task is None:
            return False, f"no work item #{ev.get('task')}"
        task.notes.append((t, by, str(ev.get("text", ""))))
        task.updated = t
        return True, f"noted #{task.num}"

    def _status(self, by, t, ev, status, verb):
        task = self._task(ev)
        if task is None:
            return False, f"no work item #{ev.get('task')}"
        allowed = {task.owner, task.created_by, ""} | ({by} if ev.get("harness") else set())
        # An agent and its subagents (agent/sub-x) are one agent: a subagent closes its parent's claim, and
        # the parent closes its subagent's. Only events that carry "family" (new wl): the old events replay
        # with the old rule, so the history does not change.
        if ev.get("family") and task.owner and same_agent(task.owner, by):
            allowed.add(by)
        if task.owner and by not in allowed and not ev.get("force"):
            return False, f"#{task.num} is held by {task.owner}"
        text = str(ev.get("text", "")).strip()
        if status == "open" and task.status != "open":
            task.open_since = t
        task.status, task.updated = status, t
        task.owner = "" if status == "open" else (task.owner or by)
        if status == "blocked":
            task.blocked_at = t
        if text:
            task.notes.append((t, by, f"[{verb}] {text}"))
            if status in ("done", "blocked"):
                task.result, task.result_at = text, t
        if task.created_by and task.created_by != by and status in ("done", "blocked"):
            self.messages.append(Message(-len(self.messages) - 1, by, task.created_by, task.num, t,
                                         f"#{task.num} '{task.title}' {verb}: {text}"))
        return True, f"#{task.num} {verb}"

    def _op_done(self, by, t, ev):
        return self._status(by, t, ev, "done", "done")

    def _op_block(self, by, t, ev):
        return self._status(by, t, ev, "blocked", "blocked")

    def _op_release(self, by, t, ev):
        task = self._task(ev)
        if task is not None and task.status in ("done", "dropped") and t >= RELEASE_DONE_FROM:
            return False, f"#{task.num} is {task.status}: a release does not reopen it (wl reopen does)"
        if task is not None and "expect" in ev and (task.status != ev.get("expect")
                                                    or task.owner != str(ev.get("owner", ""))):
            return False, (f"#{task.num} stale release: it is {task.status}"
                           + (f" by {task.owner}" if task.owner else "")
                           + f", not {ev.get('expect')} by {ev.get('owner') or '-'}")
        return self._status(by, t, ev, "open", "released")

    def _op_drop(self, by, t, ev):
        return self._status(by, t, ev, "dropped", "dropped")

    def _op_reopen(self, by, t, ev):
        task = self._task(ev)
        if task is None:
            return False, f"no work item #{ev.get('task')}"
        if task.status != "open":
            task.open_since = t
        task.status, task.owner, task.updated = "open", "", t
        task.passes.clear()  # a reopened item is new work again: earlier passes do not hold it back
        return True, f"#{task.num} reopened"

    def _op_lease(self, by, t, ev):
        res = str(ev.get("res", "")).strip()
        if not res:
            return False, "lease needs a resource name"
        prio = lease_prio(ev.get("prio"))
        if prio is None:
            return False, f"unknown lease priority {ev.get('prio')!r} (one of: {', '.join(LEASE_PRIOS)})"
        why = str(ev.get("why", ""))
        held = self.live_lease(res, t)
        wait = self.lease_wait(res, t)
        if held and held.owner == by and not ev.get("prio"):
            prio = held.prio  # a renewal with no --prio keeps the lease's priority (and its research limit)
        ttl = max(60, int(ev.get("ttl", 3600) or 3600))
        capped = prio == LEASE_PRIOS["research"] and ttl > LEASE_RESEARCH_MAX
        if capped:
            ttl = LEASE_RESEARCH_MAX
        if held and held.owner != by:
            if prio <= held.prio:
                return False, (f"{res} is leased by {held.owner} until {fmt_time(held.expires)} ({held.why})"
                               + (f"; --preempt needs a priority above the holder's ({prio_name(held.prio)})"
                                  if ev.get("preempt") else ""))
            if wait and wait.by != by and wait.prio >= prio:
                return False, (f"{res} is leased by {held.owner}; {wait.by} asked it to yield first "
                               f"({prio_name(wait.prio)}) and has it until {fmt_time(wait.until)}")
            return False, self._yield_request(res, held, wait, by, prio, why, t)
        if held and wait and wait.by != by and wait.prio > held.prio:
            return False, (f"{wait.by} waits for {res} ({prio_name(wait.prio)}: {wait.why}): no renewal. Stop at "
                           f"a safe point, restore the app network (Wi-Fi), then `wl unlease {res}`. Your lease ends "
                           f"at {fmt_time(held.expires)} in any case.")
        if not held and wait and wait.by != by and prio <= wait.prio:
            return False, (f"{res} is kept for {wait.by} ({prio_name(wait.prio)}, a yield request) "
                           f"until {fmt_time(wait.until)}")
        if wait and (wait.by == by or prio > wait.prio):
            self.lease_waits.pop(res, None)
        self.leases[res] = Lease(res, by, why, t, t + ttl, prio)
        return True, (f"leased {res} until {fmt_time(t + ttl)}"
                      + (f" (prio {prio_name(prio)})" if prio != LEASE_PRIOS["normal"] else "")
                      + (f" (a research lease is at most {LEASE_RESEARCH_MAX // 60} min; renew it with "
                         f"`wl lease {res} --prio research` while nobody waits)" if capped else ""))

    def _yield_request(self, res: str, held: Lease, wait: LeaseWait | None, by: str, prio: int, why: str,
                       t: float) -> str:
        """Ask the holder of `res` to yield it to `by`; returns the requester's answer."""
        again = wait is not None and wait.by == by
        deadline = wait.deadline if again else t + LEASE_YIELD_GRACE
        held.expires = min(held.expires, deadline)
        self.lease_waits[res] = LeaseWait(by, prio, why, wait.at if again else t, deadline,
                                          deadline + LEASE_RESERVE)
        if not again:
            self.messages.append(Message(
                -len(self.messages) - 1, by, held.owner, None, t,
                f"YIELD {res}: {by} needs it ({prio_name(prio)}: {why or 'no reason given'}). Stop at the next "
                f"safe point, restore the app network (Wi-Fi) first, then `wl unlease {res}`. Your lease ends at "
                f"{fmt_time(deadline)} in any case. `wl lease-check {res}` exits {LEASE_CHECK_YIELD} now."))
        return (f"{res} is leased by {held.owner} ({prio_name(held.prio)}: {held.why}). Yield requested: the lease "
                f"ends by {fmt_time(deadline)} at the latest. You get a message when it is released; then run "
                f"`wl lease {res} --prio {prio_name(prio)}` again. {res} is kept for you until "
                f"{fmt_time(deadline + LEASE_RESERVE)}.")

    def _op_unlease(self, by, t, ev):
        res = str(ev.get("res", "")).strip()
        held = self.leases.get(res)
        if held and held.owner != by and not ev.get("force"):
            return False, f"{res} is leased by {held.owner}"
        self.leases.pop(res, None)
        wait = self.lease_wait(res, t)
        if wait and wait.by != by:
            self.messages.append(Message(
                -len(self.messages) - 1, by, wait.by, None, t,
                f"{res} is free ({by} released it): run `wl lease {res} --prio {prio_name(wait.prio)}` now. "
                f"It is kept for you until {fmt_time(wait.until)}."))
        return True, f"released {res}"

    def _op_agents(self, by, t, ev):
        machine = machine_key(str(ev.get("machine", "")))
        if not machine or by != f"harness@{ev.get('machine')}":
            return False, "an agent view comes from the bot of its machine (harness@<machine>)"
        agents = [a for a in ev.get("agents", []) if isinstance(a, dict) and a.get("n")]
        jobs = {}
        for k, v in (ev.get("jobs") or {}).items():
            try:
                jobs[int(k)] = float(v)
            except (TypeError, ValueError):
                continue
        self.machine_views[machine] = {
            "at": t, "by": by, "agents": agents, "hold": bool(ev.get("hold")),
            "working": [n for n in ev.get("working", []) if type(n) is int], "jobs": jobs}
        return True, f"{machine}: agent view ({len(agents)} agents)"

    def coord_cover(self, now: float) -> dict[str, str]:
        """machine -> "act" | "shadow": the machines that the live coordinator lease covers (COORD_LEASE)."""
        held = self.live_lease(COORD_LEASE, now)
        if held is None:
            return {}
        out: dict[str, str] = {}
        for mode, names in COORD_COVER_RE.findall(held.why):
            for name in names.split(","):
                if machine_key(name):
                    out.setdefault(machine_key(name), mode)
        return out

    def coord_machine(self, now: float) -> str:
        """The machine of the live coordinator ("" when no coordinator lease is live)."""
        held = self.live_lease(COORD_LEASE, now)
        return machine_key(held.owner.split("@", 1)[1]) if held and "@" in held.owner else ""

    def machine_of(self, worker: str) -> str:
        """The machine of a worker: its agent's registered machine, else the part after "@" in its name."""
        agent = worker.split("/")[0]
        w = self.workers.get(agent)
        if w and w.machine:
            return machine_key(w.machine)
        return machine_key(agent.split("@", 1)[1]) if "@" in agent else ""

    def live_lease(self, res: str, now: float) -> Lease | None:
        held = self.leases.get(res)
        return held if held and held.expires > now else None

    def lease_wait(self, res: str, now: float) -> LeaseWait | None:
        """The live yield request for `res` (None when there is none or it ran out)."""
        wait = self.lease_waits.get(res)
        return wait if wait and wait.until > now else None

    def yield_requested(self, res: str, now: float) -> LeaseWait | None:
        """The yield request that the live holder of `res` must honour now, or None."""
        held, wait = self.live_lease(res, now), self.lease_wait(res, now)
        return wait if held and wait and wait.by != held.owner and wait.prio > held.prio else None

    def _op_depends(self, by, t, ev):
        task = self._task(ev)
        if task is None:
            return False, f"no work item #{ev.get('task')}"
        after = [n for n in _nums(ev.get("after")) if n != task.num]
        missing = [n for n in after if n not in self.tasks]
        if missing:
            return False, f"no work item #{missing[0]}"
        task.after, task.updated = after, t
        task.notes.append((t, by, "[depends] " + (", ".join(f"#{n}" for n in after) or "nothing")))
        return True, f"#{task.num} waits on " + (", ".join(f"#{n}" for n in after) or "nothing")

    def _op_pass(self, by, t, ev):
        task = self._task(ev)
        text = str(ev.get("text", "")).strip()
        if task is None:
            return False, f"no work item #{ev.get('task')}"
        if not text:
            return False, "say why you don't take it"
        task.passes[by] = text
        task.notes.append((t, by, f"[pass] {text}"))
        return True, f"passed on #{task.num}"

    def _op_defer(self, by, t, ev):
        task = self._task(ev)
        if task is None:
            return False, f"no work item #{ev.get('task')}"
        task.until, task.updated = _until(ev.get("until")), t
        if not task.until:
            task.notes.append((t, by, "[deferred] no longer"))
            return True, f"#{task.num} is no longer deferred"
        task.notes.append((t, by, f"[deferred] until {fmt_utc(task.until)}"))
        return True, f"#{task.num} deferred until {fmt_utc(task.until)}"

    def _op_link(self, by, t, ev):
        task = self._task(ev)
        if task is None:
            return False, f"no work item #{ev.get('task')}"
        kind, target = str(ev.get("kind", "")), str(ev.get("target", "")).strip()
        if ev.get("off"):
            keep = [x for x in task.links if target and not (x["target"] == target and kind in ("", x["kind"]))]
            gone = len(task.links) - len(keep)
            if not gone:
                return False, f"#{task.num} has no linked job {target}".rstrip()
            task.links, task.updated = keep, t
            task.notes.append((t, by, f"[unlinked] {f'{kind} {target}' if target else 'all linked jobs'}"))
            return True, f"#{task.num}: {gone} linked job(s) removed"
        if kind not in LINK_KINDS or not target:
            return False, "link needs --unit UNIT, --job ID or --watch FILE"
        links = [x for x in task.links if not (x["kind"] == kind and x["target"] == target)]
        if len(links) >= LINK_MAX:
            return False, f"#{task.num} has {LINK_MAX} linked jobs; remove one first (wl link {task.num} --off ...)"
        machine = str(ev.get("machine", ""))
        task.links = links + [{"kind": kind, "target": target, "machine": machine, "by": by, "at": t}]
        task.updated = t
        task.notes.append((t, by, f"[linked] {kind} {target}" + (f" on {machine}" if machine else "")))
        return True, f"#{task.num}: linked {kind} {target}"

    def waiting_on(self, task: Task) -> list[int]:
        """The tasks this one waits for that aren't done or dropped yet."""
        return [n for n in task.after if n in self.tasks and self.tasks[n].status not in ("done", "dropped")]

    def waits(self, task: Task, now: float) -> dict:
        """Why an open task is not ready work at `now` ({} when it is ready). The one readiness rule of the
        worklog: ready(), the coordinators (harness/coordinator.py, wlcoord) and the dashboard use it.
        Keys: "until" (a future `wl defer` time), "after" (the unfinished items of its `after:` list),
        "for" (a work item for a human owner: Task.for_person; the owner's name, else "a person")."""
        out: dict = {}
        if task.deferred(now):
            out["until"] = task.until
        after = self.waiting_on(task)
        if after:
            out["after"] = after
        if task.for_person():
            out["for"] = task.person() or "a person"
        return out

    def passed_by_all(self, task: Task, aliases: dict[str, str] | None = None) -> bool:
        """Every agent of the task's topic (top-level agents, no persons) passed on it (`wl pass`). The
        coordinator gives such an item to the agent that last worked on it, if one is alive (last_worker)."""
        if not task.passes:
            return False
        topical = [w for w in self.workers.values() if "/" not in w.name and not PERSON_RE.match(w.name)
                   and topic_matches(task.topic, topic_keys(w, aliases), self.topic_parents)]
        return bool(topical) and all(w.name in task.passes for w in topical)  # as coordinator.plan (base_passed)

    def ready(self, worker: str = "", now: float | None = None) -> list[Task]:
        """Open tasks nobody holds and nothing blocks or defers (at `now`), best first; without those `worker`
        passed on, and without work items for a human owner (Task.for_person). See waits()."""
        base = worker.split("/")[0]
        now = time.time() if now is None else now
        return sorted((t for t in self.tasks.values()
                       if t.status == "open" and not self.waits(t, now)
                       and not (worker and (worker in t.passes or base in t.passes))),
                      key=lambda t: (t.prio, t.num))

    def _op_send(self, by, t, ev):
        to = str(ev.get("to", "")).strip()
        text = str(ev.get("text", "")).strip()
        if not text:
            return False, "empty message"
        if to != "all" and to not in self.workers:
            return False, f"no agent {to} (see `wl status`)"
        task = ev.get("task")
        self.messages.append(Message(self._event_id, by, to, int(task) if task else None, t, text))
        focus = self.focus.get(to.split("/")[0])
        if focus and PERSON_RE.match(by) and focus["until"] > t:
            focus["until"] = max(focus["until"], t + focus["minutes"] * 60)  # the person still talks
        return True, f"sent to {to}"

    def _op_focus(self, by, t, ev):
        agent = str(ev.get("agent", "")).strip().split("/")[0]
        if agent not in self.workers or PERSON_RE.match(agent):
            return False, f"no agent {agent or '(none)'} (see `wl status`)"
        task = _int(ev.get("task"))
        if not task:
            if self.focus.pop(agent, None) is None:
                return True, f"{agent} has no focus"
            return True, f"{by} ended the focus of {agent}"
        if task not in self.tasks:
            return False, f"no work item #{task}"
        minutes = max(1, min(_int(ev.get("minutes")) or FOCUS_IDLE_MIN, 24 * 60))
        old = self.focus.get(agent)
        renew = bool(old and old["task"] == task and old["until"] > t)
        self.focus[agent] = {"task": task, "by": old["by"] if renew else by, "since": old["since"] if renew else t,
                             "until": t + minutes * 60, "minutes": minutes}
        return True, (f"{agent} {'still focuses' if renew else 'focuses'} on #{task} for "
                      f"{self.focus[agent]['by']} until {fmt_time(t + minutes * 60)}")

    def focus_of(self, agent: str, now: float) -> dict | None:
        """The focus of a top-level agent (or of the parent of a subagent) now, or None."""
        focus = self.focus.get(agent.split("/")[0])
        return focus if focus and focus["until"] > now else None

    def _op_part(self, by, t, ev):
        """One part of a long event's text; the "long" event that follows joins them."""
        group = str(ev.get("group", ""))
        try:
            k, n = int(ev.get("k")), int(ev.get("n"))
        except (TypeError, ValueError):
            return False, "a part needs a group, k and n"
        if not group or not 0 <= k < n:
            return False, f"bad part {k} of {n}"
        self._parts.setdefault((by, group), {})[k] = str(ev.get("text", ""))
        return True, f"part {k + 1}/{n} of a long message"

    def _op_long(self, by, t, ev):
        """A long event: its text is in the parts before it (same sender and group)."""
        of, group = ev.get("of"), str(ev.get("group", ""))
        name = LONG_FIELDS.get(of)
        if name is None:
            return False, f"no long form of {of!r}"
        try:
            n = int(ev.get("n"))
        except (TypeError, ValueError):
            n = 0
        parts = self._parts.pop((by, group), {})
        if n < 1 or sorted(parts) != list(range(n)):
            return False, f"long {of} is incomplete: {len(parts)} of {n} parts arrived"
        real = {key: value for key, value in ev.items() if key not in ("op", "of", "group", "n")}
        real["op"], real[name] = of, "".join(parts[k] for k in range(n))
        return getattr(self, f"_op_{of}")(by, t, real)

    def _join_inline(self, by: str, op: str, ev: dict) -> dict:
        """The event with its full field joined from its parts (old bots keep the preview).

        If a part is missing, the event keeps the preview and says so: refusing it
        would make this bot disagree with old bots about the state."""
        name = INLINE_FIELDS[op]
        parts = self._parts.pop((by, str(ev.get("group"))), {})
        n = _int(ev.get("n"))
        if n >= 1 and sorted(parts) == list(range(n)):
            return dict(ev, **{name: "".join(parts[k] for k in range(n))})
        return dict(ev, **{name: f"{ev.get(name, '')} [incomplete: {len(parts)} of {n} parts arrived]"})

    def _op_topic(self, by, t, ev):
        name = topic_leaf(ev.get("topic") or ev.get("area", ""))
        key = topic_key(name)
        if not key:
            return False, "a topic name is required"
        info = self.topics.setdefault(key, {"name": name, "links": {}, "notes": []})
        done = []
        link, label = str(ev.get("link", "")).strip(), str(ev.get("label", "")).strip() or "Dashboard"
        if link:
            if not link.startswith(("http://", "https://")) or len(link) > 500 or " " in link:
                return False, "a link must be an http(s) URL"
            info["links"][label[:60]] = link
            done.append(f"link {label[:60]}: {link}")
        unlink = str(ev.get("unlink", "")).strip()
        if unlink:
            if info["links"].pop(unlink, None) is None:
                return False, f"topic {key} has no link {unlink!r}"
            done.append(f"removed link {unlink}")
        note = str(ev.get("note", "")).strip()
        if note:
            info["notes"].append((t, by, note[:4000]))
            done.append("note added")
        if not done:
            return False, "nothing to change (give a link, unlink or note)"
        return True, f"topic {key}: " + "; ".join(done)

    _op_area = _op_topic  # the wire op keeps the old name

    def _op_topic_set(self, by, t, ev):
        """Change a work item's topic: its owner, its creator, their parent agent or subagents, or a person."""
        task = self._task(ev)
        if task is None:
            return False, f"no work item #{ev.get('task')}"
        new = str(ev.get("topic") or ev.get("area", "")).strip()
        if not new:
            return False, "a topic name is required"
        if len(new) > TOPIC_MAX:
            return False, f"a topic is at most {TOPIC_MAX} characters"
        owners = {x for x in (task.owner, task.created_by) if x}
        if not (PERSON_RE.match(by) or by in owners or by.split("/")[0] in owners
                or by in {x.split("/")[0] for x in owners}):
            return False, f"only the owner or creator can change the topic of #{task.num}"
        old = task.topic
        new = self._topic_from_path(new)
        if old == new:
            return True, f"#{task.num} is already in topic {self.topic_path(new)}"
        task.topic, task.updated = new, t
        task.notes.append((t, by, f"[topic] {old or '(none)'} -> {new}"))
        return True, f"#{task.num} topic: {old or '(none)'} -> {self.topic_path(new)}"

    _op_area_set = _op_topic_set  # the wire op keeps the old name

    # ------------------------------------------------------------ topics
    def topic_ancestors(self, topic: str) -> list[str]:
        """The parents of a topic, nearest first (norm_topic keys)."""
        out, key = [], norm_topic(topic)
        while key in self.topic_parents and len(out) < TOPIC_DEPTH:
            key = self.topic_parents[key]
            if key in out or key == norm_topic(topic):
                break  # never happens: _op_topic_parent refuses cycles
            out.append(key)
        return out

    def topic_path(self, topic: str) -> str:
        """A topic with its parents: "placeframe/app" (the topic itself as written)."""
        name = str(topic or "").strip()
        if not name:
            return ""
        return "/".join(list(reversed(self.topic_ancestors(name))) + [name])

    def subtopics(self, topic: str) -> list[str]:
        """All topics below a topic (norm_topic keys), at any depth."""
        key = norm_topic(topic)
        return sorted(k for k in self.topic_parents if key in self.topic_ancestors(k))

    def _set_parent(self, topic: str, parent: str) -> str | None:
        """Make `parent` the parent of `topic` (both norm_topic keys); the reason if refused."""
        if not topic or not parent:
            return "give a topic and a parent topic"
        if topic == parent:
            return f"topic {topic} can't be its own parent"
        if topic in self.topic_ancestors(parent):
            return f"topic {parent} is below {topic}: a parent there makes a loop"
        if len(self.topic_ancestors(parent)) + 1 >= TOPIC_DEPTH:
            return f"a topic has at most {TOPIC_DEPTH} levels of parents"
        self.topic_parents[topic] = parent
        return None

    def _topic_from_path(self, path: str) -> str:
        """The topic a work item stores for a topic written as a path ("placeframe/app"): the
        last part ("app"). Each part that has no parent yet gets the part before it as its parent;
        a part that has a parent keeps it."""
        parts = [p.strip() for p in str(path or "").split("/")]
        parts = [p for p in parts if p and norm_topic(p)]
        if len(parts) < 2:
            return parts[0] if parts else str(path or "").strip()
        for parent, child in zip(parts, parts[1:]):
            if norm_topic(child) not in self.topic_parents:
                self._set_parent(norm_topic(child), norm_topic(parent))
        return parts[-1]

    def _op_topic_parent(self, by, t, ev):
        """Set ({"topic": "app", "parent": "placeframe"}) or clear ("parent": "") a topic's parent."""
        topic = norm_topic(ev.get("topic", ""))
        parent = norm_topic(ev.get("parent", ""))
        if not topic:
            return False, "a topic name is required"
        if not parent:
            old = self.topic_parents.pop(topic, None)
            if old is None:
                return True, f"topic {topic} has no parent"
            return True, f"topic {topic} is a top topic now (was below {old})"
        if self.topic_parents.get(topic) == parent:
            return True, f"topic {topic} is already below {parent}"
        if why := self._set_parent(topic, parent):
            return False, why
        return True, f"topic {self.topic_path(topic)}"

    def _op_update(self, by, t, ev):
        self.updates[self._event_id] = {
            "by": by, "at": t, "force": bool(ev.get("force")),
            "machine": str(ev.get("machine", "")), "channel": int(ev.get("channel") or 0),
            "results": {},
        }
        return True, f"{by} asked every harness to update" + (" (force)" if ev.get("force") else "")

    def _op_updated(self, by, t, ev):
        try:
            req = int(ev.get("req"))
        except (TypeError, ValueError):
            return False, "no update request id"
        machine = str(ev.get("machine", "")).strip()
        if req not in self.updates or not machine:
            return False, f"no update request {req}"
        text = str(ev.get("text", "")).strip()
        self.updates[req]["results"][machine] = {
            "ok": bool(ev.get("ok")), "text": text, "old": str(ev.get("old", "")),
            "new": str(ev.get("new", "")), "at": t,
        }
        return True, f"{machine} update: {text}"

    # ------------------------------------------------------------------ reads
    def inbox(self, worker: str, read: set[int]) -> list[Message]:
        return [m for m in self.messages
                if (m.to == worker or (m.to == "all" and m.sender != worker)) and m.id not in read]

    def bot_machines(self, now: float) -> set[str]:
        """Machines with a harness bot seen recently: the ones an `/update all` should reach."""
        return {w.machine for w in self.workers.values()
                if w.bot and w.machine and now - w.seen < GONE_AFTER}

    def is_stale(self, worker: str, now: float) -> bool:
        """Not seen for CHECKIN_EVERY, or holding a claim it hasn't checked in on."""
        w = self.workers.get(worker)
        if w is None or now - w.seen >= STALE_AFTER:
            return True
        return any(t.lapsed(now) for t in self.owned_by(worker))

    def is_gone(self, worker: str, now: float, live: set[str] | None = None, machine: str = "") -> bool:
        """A worker that no longer exists, for the status list (never one that holds a claim).

        live (with machine): the harness agents that exist on `machine` now. A worker of that machine
        that isn't one of them is gone (a removed instance, or a sender that isn't an agent), and so
        are its subagents. Otherwise: unseen for GONE_AFTER (an agent a bot runs), GONE_AFTER_TERMINAL
        (no bot: a terminal session) or GONE_AFTER_SUB (a subagent).
        """
        w = self.workers.get(worker)
        if w is None or self.owned_by(worker):
            return False
        base = worker.split("/")[0]
        if live is not None and machine and base.endswith("@" + machine) and base not in live:
            return True
        if "/" in worker:
            return now - w.seen >= GONE_AFTER_SUB or (base in self.workers and self.is_gone(base, now, live, machine))
        parent = self.workers.get(base)
        return now - w.seen >= (GONE_AFTER if parent and parent.bot else GONE_AFTER_TERMINAL)

    def owned_by(self, worker: str) -> list[Task]:
        return [t for t in self.tasks.values() if t.owner == worker and t.status == "claimed"]


# ---------------------------------------------------------------- commands

class CommandError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # report instead of exiting the harness
        raise CommandError(f"{message}\n{self.format_usage()}")


def machine_key(name: str) -> str:
    """One spelling of a machine name: lower case, no domain (acerhelios300.local -> acerhelios300)."""
    return name.strip().split(".")[0].lower()


def topic_key(topic: str) -> str:
    """The key topic details are stored under: the topic, trimmed, in lower case."""
    return str(topic or "").strip().lower()


def topic_leaf(topic: str) -> str:
    """The topic itself, for a topic written as a path: "placeframe/app" -> "app"."""
    parts = [p.strip() for p in str(topic or "").split("/") if p.strip()]
    return parts[-1] if parts else ""


def norm_topic(topic: str) -> str:
    return "-".join("".join(c if c.isalnum() else " " for c in str(topic).lower()).split())


def topic_keys(worker: Worker, aliases: dict[str, str] | None = None) -> set[str]:
    """The topics a worker takes work in: its folder's name, its name, and `wl topics`
    (topic_matches adds their subtopics)."""
    keys = {norm_topic(worker.name.split("@")[0].split("/")[0])}
    if " in " in worker.desc:
        folder = worker.desc.split(" in ", 1)[1].strip().rstrip("/").rsplit("/", 1)[-1]
        keys.add(norm_topic(folder))
    keys |= set(worker.topics)
    alias = {norm_topic(k): norm_topic(v) for k, v in (aliases or {}).items()}
    keys |= {alias[k] for k in keys if k in alias}
    return {k for k in keys if k}


def topic_matches(topic: str, keys: set[str], parents: dict[str, str] | None = None) -> bool:
    """A work item's topic matches a key that equals it or extends it ("placeframe" ~
    "placeframe-nav"), and a key that is one of its parent topics (`parents`:
    Worklog.topic_parents), so "placeframe" takes "app" when app is below placeframe."""
    a = norm_topic(topic_leaf(topic) if "/" in str(topic) else topic)
    if not a:
        return False
    if any(a == k or k.startswith(a + "-") or a.startswith(k + "-") for k in keys):
        return True
    seen, key = {a}, a
    while parents and key in parents and len(seen) <= TOPIC_DEPTH:
        key = parents[key]
        if key in seen:
            break
        if key in keys:
            return True
        seen.add(key)
    return False


def _nums(value) -> list[int]:
    """Task numbers from a list or a text like "42, #43"."""
    if isinstance(value, (list, tuple)):
        items = value
    else:
        items = str(value or "").replace(",", " ").split()
    out = []
    for x in items:
        try:
            out.append(int(str(x).lstrip("#")))
        except ValueError:
            continue
    return out


def _until(value) -> float:
    """A "not before" time from an event field (Unix seconds); 0 for none or a bad value."""
    try:
        return max(0.0, float(value or 0))
    except (TypeError, ValueError):
        return 0.0


def parse_until(text: str) -> float:
    """`--until YYYY-MM-DD[THH:MM]` (UTC) as Unix seconds."""
    text = str(text or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2})?Z?", text):
        raise CommandError(f"--until takes YYYY-MM-DD or YYYY-MM-DDTHH:MM (UTC), not {text!r}")
    try:
        return datetime.fromisoformat(text.rstrip("Z")).replace(tzinfo=timezone.utc).timestamp()
    except ValueError as e:
        raise CommandError(f"--until: {e}") from None


def fmt_utc(t: float) -> str:
    """A "not before" time, short: "2026-12-10 UTC", or "2026-12-10 08:30 UTC" when not at midnight."""
    d = datetime.fromtimestamp(t, timezone.utc)
    return d.strftime("%Y-%m-%d UTC" if (d.hour, d.minute) == (0, 0) else "%Y-%m-%d %H:%M UTC")


def _parser() -> _Parser:
    p = _Parser(prog="wl", add_help=False)
    p.add_argument("--as", dest="as_")
    s = p.add_subparsers(dest="cmd", required=True, parser_class=_Parser)

    def sub(name, *args):
        sp = s.add_parser(name, add_help=False)
        for a in args:
            a(sp)
        return sp

    num = lambda sp: sp.add_argument("task", type=int)  # noqa: E731
    text = lambda sp: sp.add_argument("text", nargs="?", default="")  # noqa: E731
    force = lambda sp: sp.add_argument("--force", action="store_true")  # noqa: E731
    sub("register", lambda sp: sp.add_argument("--desc", default=""),
        lambda sp: sp.add_argument("--session", default=""))
    sub("add", lambda sp: sp.add_argument("title"), lambda sp: sp.add_argument("--desc", default=""),
        lambda sp: sp.add_argument("--topic", "--area", dest="topic", default=""),
        lambda sp: sp.add_argument("--files", default=""),
        lambda sp: sp.add_argument("--prio", type=int, default=2),
        lambda sp: sp.add_argument("--owner", default=""), lambda sp: sp.add_argument("--after", default=""),
        lambda sp: sp.add_argument("--until", default=""))
    sub("defer", num, lambda sp: sp.add_argument("--until", default=""),
        lambda sp: sp.add_argument("--clear", action="store_true"))
    sub("depends", num, lambda sp: sp.add_argument("--on", default=""))
    sub("pass", num, lambda sp: sp.add_argument("text"))
    sub("link", num, lambda sp: sp.add_argument("--unit", default=""), lambda sp: sp.add_argument("--job", default=""),
        lambda sp: sp.add_argument("--watch", default=""), lambda sp: sp.add_argument("--off", action="store_true"))
    sub("links", lambda sp: sp.add_argument("--kind", default="", choices=("",) + LINK_KINDS),
        lambda sp: sp.add_argument("--item", type=int, default=None), lambda sp: sp.add_argument("--target", default=""),
        lambda sp: sp.add_argument("--hours", type=float, default=24.0),
        lambda sp: sp.add_argument("--json", action="store_true"))
    sub("next")
    # The "area" names are the old names of the "topic" commands; they keep working.
    for name in ("topics", "areas"):
        sub(name, lambda sp: sp.add_argument("list", nargs="?"))
    for name in ("topic", "area"):
        sub(name, lambda sp: sp.add_argument("name"), lambda sp: sp.add_argument("--link", default=""),
            lambda sp: sp.add_argument("--label", default=""), lambda sp: sp.add_argument("--unlink", default=""),
            lambda sp: sp.add_argument("--note", default=""))
    for name in ("topic-set", "area-set"):
        sub(name, num, lambda sp: sp.add_argument("topic"))
    sub("topic-parent", lambda sp: sp.add_argument("topic"), lambda sp: sp.add_argument("parent"))
    sub("claim", num, text)
    for name in ("checkin", "ci"):
        sub(name, num, lambda sp: sp.add_argument("text"))
    sub("note", num, lambda sp: sp.add_argument("text"))
    for name in ("done", "block", "release", "drop"):
        sub(name, num, text, force)
    sub("reopen", num)
    sub("lease", lambda sp: sp.add_argument("res"), lambda sp: sp.add_argument("--ttl", type=int, default=3600),
        lambda sp: sp.add_argument("--why", default=""), lambda sp: sp.add_argument("--prio", default=""),
        lambda sp: sp.add_argument("--preempt", action="store_true"))
    sub("yield", lambda sp: sp.add_argument("res"), lambda sp: sp.add_argument("--why", default=""),
        lambda sp: sp.add_argument("--prio", default="user-test"), lambda sp: sp.add_argument("--ttl", type=int, default=3600))
    sub("lease-check", lambda sp: sp.add_argument("res"))
    sub("unlease", lambda sp: sp.add_argument("res"), force)
    sub("send", lambda sp: sp.add_argument("to"), lambda sp: sp.add_argument("text"),
        lambda sp: sp.add_argument("--task", type=int))
    sub("inbox", lambda sp: sp.add_argument("--peek", action="store_true"))
    sub("wait", lambda sp: sp.add_argument("--timeout", type=float, default=0),
        lambda sp: sp.add_argument("--poll", type=float, default=0))
    sub("list", lambda sp: sp.add_argument("--all", action="store_true"))
    sub("show", num)
    sub("status", lambda sp: sp.add_argument("--all", action="store_true"))
    sub("workers", lambda sp: sp.add_argument("--all", action="store_true"))
    sub("agents", lambda sp: sp.add_argument("-n", type=int, default=15))
    sub("log", lambda sp: sp.add_argument("-n", type=int, default=30))
    sub("update", force, lambda sp: sp.add_argument("--cancel", action="store_true"),
        lambda sp: sp.add_argument("--status", action="store_true"))
    sub("focus", lambda sp: sp.add_argument("agent", nargs="?"), lambda sp: sp.add_argument("item", nargs="?"),
        lambda sp: sp.add_argument("--minutes", type=int, default=0))
    sub("interrupt", lambda sp: sp.add_argument("agent"))
    sub("usage", lambda sp: sp.add_argument("--hours", type=float, default=24))
    sub("feed-key", lambda sp: sp.add_argument("action", choices=("add", "list", "revoke")),
        lambda sp: sp.add_argument("name", nargs="?", default=""),
        lambda sp: sp.add_argument("--topic", default=""))
    sub("help")
    return p


HELP = f"""wl — the shared worklog for every agent on this Discord server (all machines).
  wl status                         agents, open work items, leases, your unread messages
  wl list [--all] | show N | log [-n 30] | workers [--all] (the worklog names of agents and subagents)
  wl add "title" [--desc ..] [--topic ..] [--files a.py,b.py] [--prio 1-3] [--after 42,43]
                                    [--until YYYY-MM-DD[THH:MM]]  (not ready before that time, UTC)
                                    [--owner AGENT]  (claimed for AGENT only if it holds no claim; else open)
  wl defer N --until YYYY-MM-DD[THH:MM] | --clear   N is not ready before that time (UTC)
  wl next                           the best open work item in your topics
  wl topics [a,b,c]                 show or set the extra topics you take work in (with their subtopics)
  wl topic NAME [--link URL --label L] [--unlink L] [--note ".."]   a topic's web links and notes
  wl topic-set N TOPIC              change the topic of work item N (its owner or creator)
  wl topic-parent TOPIC PARENT|-    put TOPIC below PARENT ("-": make it a top topic)
                                    A topic path "placeframe/app" means topic app, below placeframe.
  wl pass N "why you don't take it"  |  wl depends N --on 42,43  (N waits until they are done)
  wl link N --unit U | --job ID | --watch /abs/file   link a long job to N: its progress (unit state and
                                    journal, map updater job stage and log, the file's last line) is progress
                                    on your claim; a stalled job is flagged. `wl link N` lists; --off [..] removes
  wl links [--kind unit|job|watch] [--item N] [--target T] [--hours H] [--json]
                                    the link history (#2328): each link with its start and end time (`--off`, or
                                    the item done or dropped), also of done items; live in the last H h (24)
  wl claim N ["what you're starting, ≤{CHECKIN_WORDS} words"]
  wl checkin N "progress, ≤{CHECKIN_WORDS} words"     at least every {CHECKIN_EVERY // 60} min while you hold N
  wl note N "longer progress, commits, findings"
  wl done N "result" | block N "what you need" | release N | drop N | reopen N
  wl lease NAME --ttl 3600 --why ".." [--prio research|normal|user-test] [--preempt]  |  wl unlease NAME
                                    A higher --prio than the holder's asks the holder to yield: its lease ends
                                    {LEASE_YIELD_GRACE // 60} min later at the latest; then NAME is kept for you
                                    {LEASE_RESERVE // 60} min. research: at most {LEASE_RESEARCH_MAX // 60} min, renewable while nobody waits
  wl yield NAME --why ".." [--prio user-test]   the same as `wl lease NAME --prio user-test --preempt`
  wl lease-check NAME               for a long job between steps: exit {LEASE_CHECK_YIELD} = a yield is requested (restore the
                                    app network, then `wl unlease NAME`); with --as, exit {LEASE_CHECK_LOST} = you do not hold it
  wl send AGENT|all "text" [--task N]  |  wl inbox [--peek]
  wl update [--force]               update the harness on every machine (as `/update all:True`)
  wl update --status | --cancel     the last update's results per machine | drop this machine's queued update
  wl focus [AGENT N|off] [--minutes M]   a person: AGENT answers you first about #N (ends M min after your last message)
  wl interrupt AGENT                stop AGENT's running turn on this machine (session kept)
  wl usage [--hours 24]             Claude tokens per agent session on this machine (calls, context)
  wl agents [-n 15]                 agents and subagents on this machine: working or idle, idle seconds, current
                                    work item; claims with no progress; open work items unclaimed longest
  wl feed-key add NAME --topic T | list | revoke NAME   read-only key for GET /api/feed (topic T only)
Terms: an agent is a harness session (e.g. placeframe@<machine>); a subagent is a background helper
that an agent started (--as <agent>/sub-x). Working or idle follows real activity (not heartbeats).
Add --as NAME to act as another agent (e.g. a subagent: --as <you>/sub-1)."""


def _task_line(t: Task, now: float, path=None) -> str:
    """One line for a work item; path: Worklog.topic_path, to show its topic as a path."""
    owner = t.owner or ""
    if t.status == "claimed":
        ago = int((now - t.checkin_at) / 60)
        owner += f" ({'LAPSED' if t.lapsed(now) else f'{ago}m ago'})"
    progress = f" — {t.progress}" if t.progress and t.status == "claimed" else ""
    if t.after and t.status == "open":
        progress += " (after " + ", ".join(f"#{n}" for n in t.after) + ")"
    if t.deferred(now) and t.status not in ("done", "dropped"):
        progress += f" (deferred until {fmt_utc(t.until)})"
    topic = f"[{path(t.topic) if path else t.topic}] " if t.topic else ""
    return f"#{t.num:<3} p{t.prio} {t.status:<8} {owner:<34} {topic}{t.title}{progress}"


def run_command(state: Worklog, argv: list[str] | str, worker: str, read: set[int],
                now: float | None = None, live: set[str] | None = None,
                machine: str = "", busy: dict[str, str] | None = None) -> tuple[str, dict | None, list[int]]:
    """Run a `wl` command for `worker`.

    Returns (text to print, event to post or None, message ids now read). For a
    command that changes state, the caller posts the event and reports the
    outcome Worklog.apply records for it.
    """
    now = time.time() if now is None else now
    argv = shlex.split(argv) if isinstance(argv, str) else list(argv)
    # --as is accepted anywhere on the line, not just before the command.
    as_ = None
    for i, arg in enumerate(argv):
        if arg == "--as" and i + 1 < len(argv):
            as_ = argv[i + 1]
            argv = argv[:i] + argv[i + 2:]
            break
        if arg.startswith("--as="):
            as_, argv = arg[5:], argv[:i] + argv[i + 1:]
            break
    if not argv or argv[0] in ("help", "-h", "--help"):
        return HELP, None, []
    a = _parser().parse_args(argv)
    who = as_ or a.as_ or worker
    if not who and a.cmd not in ("status", "list", "show", "log", "workers", "agents", "lease-check") \
            and not (a.cmd == "update" and a.status):
        raise CommandError("who are you? pass --as NAME (WORKLOG_WORKER isn't set)")
    cmd = {"ci": "checkin", "areas": "topics", "area": "topic", "area-set": "topic-set"}.get(a.cmd, a.cmd)

    if cmd in ("register",):
        return "", {"op": "register", "by": who, "desc": a.desc, "session": a.session}, []
    if cmd == "add":
        if len(a.desc) > TEXT_MAX:
            raise CommandError(f"the description is at most {TEXT_MAX} characters (this one has {len(a.desc)})")
        # The wire events keep the old field names ("area", "areas"), so older bots apply them too.
        ev = {"op": "add", "by": who, "title": a.title, "desc": a.desc, "area": a.topic,
              "files": a.files, "prio": a.prio, "owner": a.owner, "after": _nums(a.after)}
        owner = a.owner.strip()
        held = [t.num for t in state.owned_by(owner)] if owner and owner != who else []
        if held:
            # #1213: another agent's --owner made claims for a busy agent (7 issue reports for a worker that
            # worked on one other item); the claims got no progress until the idle monitor released them.
            # A claim for someone else is made only when that agent holds no claim; else the item stays
            # open for it (the desc says so) and it, or another agent of the topic, claims it at the start.
            nums = ", ".join(f"#{n}" for n in held)
            ev.update(owner="", **{"for": owner})
            ev["desc"] = (a.desc + "\n\n" if a.desc else "") + (
                f"For {owner}. Not claimed for it: it held {nums} when this item was added. "
                "Claim this item only when you start it.")
        if a.until:
            ev["until"] = parse_until(a.until)
        return "", ev, []
    if cmd == "defer":
        if a.clear == bool(a.until):
            raise CommandError("usage: wl defer N --until YYYY-MM-DD[THH:MM] (UTC) | wl defer N --clear")
        return "", {"op": "defer", "by": who, "task": a.task, "until": 0 if a.clear else parse_until(a.until)}, []
    if cmd == "depends":
        return "", {"op": "depends", "by": who, "task": a.task, "after": _nums(a.on)}, []
    if cmd == "pass":
        if PAUSED_RE.search(a.text):
            # #1479: simlauncher passed on its own #1175 twice when the user paused it. The item stayed open and
            # ready, every agent of its topic had passed, and the idle monitor filed a review item each time.
            raise CommandError(
                f"#{a.task}: a pass leaves the work item open, and the harness gives it out again. "
                "For a work item the user paused, do one of these: "
                f"`wl block {a.task} \"Paused by user: <why>. Needs user OK to resume.\"` "
                f"(only the user says when to go on), `wl depends {a.task} --on <ids>` (it waits for other work), "
                f"or `wl defer {a.task} --until YYYY-MM-DD[THH:MM]` (it waits for a time). "
                "If the user did not pause it, say why you do not take it in other words.")
        return "", {"op": "pass", "by": who, "task": a.task, "text": a.text}, []
    if cmd == "links":
        spans = state.links_since(now - max(0.0, a.hours) * 3600, a.kind, a.item, a.target.strip())
        if a.json:
            return json.dumps([x.to_dict() for x in spans]), None, []
        return ("\n".join(f"#{x.task} {x.kind} {x.target}" + (f" on {x.machine}" if x.machine else "")
                           + f" {fmt_time(x.start)} - " + (fmt_time(x.end) if x.end is not None else "now")
                           for x in spans) or f"no linked jobs in the last {a.hours:g} h"), None, []
    if cmd == "link":
        given = [(k, v) for k, v in (("unit", a.unit), ("job", a.job), ("watch", a.watch)) if v.strip()]
        if not given and not a.off:
            t = state.tasks.get(a.task)
            if t is None:
                raise CommandError(f"no work item #{a.task}")
            return ("\n".join(f"#{t.num} {x['kind']} {x['target']}" + (f" on {x['machine']}" if x.get("machine") else "")
                              + f" (by {x['by']} {fmt_time(x['at'])})" for x in t.links)
                    or f"#{t.num} has no linked jobs"), None, []
        if len(given) > 1:
            raise CommandError("usage: wl link N --unit UNIT | --job ID | --watch /abs/file  [--off]")
        kind, target = given[0] if given else ("", "")
        target = target.strip()
        if kind == "watch":
            target = os.path.expanduser(target)
            if not target.startswith("/"):
                raise CommandError("--watch needs an absolute file path (the harness reads it, not your shell)")
        elif kind == "unit" and not re.fullmatch(r"[\w@.:\\-]+", target):
            raise CommandError(f"not a systemd unit name: {target!r}")
        elif kind == "job" and not (target.startswith("/") or re.fullmatch(r"[\w.-]+", target)):
            raise CommandError(f"--job needs a job id or the absolute path of a job folder (got {target!r})")
        ev = {"op": "link", "by": who, "task": a.task, "kind": kind, "target": target, "machine": machine}
        if a.off:
            ev["off"] = True
        return "", ev, []
    if cmd == "topics":
        if a.list is None:
            w = state.workers.get(who)
            from . import config
            keys = sorted(topic_keys(w, config.WORKLOG_TOPIC_ALIASES)) if w else []
            subs = sorted({state.topic_path(s) for k in keys for s in state.subtopics(k)} - set(keys))
            return (f"{who} takes work items in the topics: "
                    + (", ".join(state.topic_path(k) for k in keys) or "(none)")
                    + (" and their subtopics: " + ", ".join(subs) if subs else "")), None, []
        return "", {"op": "register", "by": who,
                    "areas": [topic_leaf(x) for x in a.list.replace(",", " ").split() if topic_leaf(x)]}, []
    if cmd == "topic":
        if not (a.link or a.unlink or a.note):
            info = state.topics.get(topic_key(topic_leaf(a.name)))
            name = state.topic_path(topic_leaf(a.name) or a.name)
            below = [state.topic_path(k) for k in state.subtopics(topic_leaf(a.name))]
            sub_line = ["  subtopics: " + ", ".join(below)] if below else []
            if not info:
                return "\n".join([f"topic {name}: no links or notes"] + sub_line), None, []
            lines = [f"topic {name}:"] + sub_line + [f"  {label}: {url}" for label, url in info["links"].items()]
            lines += [f"  [{fmt_time(at)}] {by}: {text}" for at, by, text in info["notes"][-10:]]
            return "\n".join(lines), None, []
        return "", {"op": "area", "by": who, "area": a.name, "link": a.link, "label": a.label,
                    "unlink": a.unlink, "note": a.note}, []
    if cmd == "topic-set":
        return "", {"op": "area_set", "by": who, "task": a.task, "area": a.topic}, []
    if cmd == "topic-parent":
        parent = "" if a.parent.strip() in ("-", "") else a.parent
        return "", {"op": "topic_parent", "by": who, "topic": a.topic, "parent": parent}, []
    if cmd == "next":
        w = state.workers.get(who.split("/")[0]) or state.workers.get(who)
        from . import config  # lazy: this module is otherwise free of harness settings
        keys = topic_keys(w, config.WORKLOG_TOPIC_ALIASES) if w else set()
        ready = [t for t in state.ready(who, now) if topic_matches(t.topic, keys, state.topic_parents)]
        if not ready:
            return "(no open work item you can take now)", None, []
        t = ready[0]
        return (_task_line(t, now, state.topic_path) + (f"\n  {t.desc}" if t.desc else "")
                + f"\nClaim it: wl claim {t.num} \"<what you start>\"   Or say why not: "
                  f"wl pass {t.num} \"<why>\"", None, [])
    if cmd == "claim":
        if a.text and words(a.text) > CHECKIN_WORDS:
            raise CommandError(f"keep the claim's status to {CHECKIN_WORDS} words")
        return "", {"op": "claim", "by": who, "task": a.task, "text": a.text}, []
    if cmd == "checkin":
        if not a.text.strip() or words(a.text) > CHECKIN_WORDS:
            raise CommandError(f"a check-in is 1-{CHECKIN_WORDS} words of progress "
                               f"(got {words(a.text)}); use `wl note` for detail")
        return "", {"op": "checkin", "by": who, "task": a.task, "text": a.text, "family": True}, []
    long_text = getattr(a, "text", None)
    if isinstance(long_text, str) and len(long_text) > TEXT_MAX:
        raise CommandError(f"the text of `{cmd}` is at most {TEXT_MAX} characters (this one has {len(long_text)})")
    if cmd == "note":
        return "", {"op": "note", "by": who, "task": a.task, "text": a.text}, []
    if cmd in ("done", "block", "release", "drop"):
        return "", {"op": cmd, "by": who, "task": a.task, "text": a.text, "force": a.force, "family": True}, []
    if cmd == "reopen":
        return "", {"op": "reopen", "by": who, "task": a.task}, []
    if cmd in ("lease", "yield"):
        prio = a.prio.strip()
        if lease_prio(prio) is None:
            raise CommandError(f"unknown lease priority {prio!r} (one of: {', '.join(LEASE_PRIOS)})")
        ev = {"op": "lease", "by": who, "res": a.res, "ttl": a.ttl, "why": a.why}
        if prio:  # no "prio" field: an old-style event, prio normal
            ev["prio"] = prio_name(lease_prio(prio))
        if cmd == "yield" or a.preempt:
            ev["preempt"] = True
        return "", ev, []
    if cmd == "unlease":
        return "", {"op": "unlease", "by": who, "res": a.res, "force": a.force}, []
    if cmd == "send":
        return "", {"op": "send", "by": who, "to": a.to, "text": a.text, "task": a.task}, []
    if cmd == "focus":
        if not a.agent:
            lines = [f"{agent}: #{f['task']} for {f['by']} until {fmt_time(f['until'])}"
                     for agent, f in sorted(state.focus.items()) if f["until"] > now]
            return "\n".join(lines) or "(no agent in focus)", None, []
        item = str(a.item or "").strip().lstrip("#").lower()
        if item in ("off", "end", "stop", "0"):
            return "", {"op": "focus", "by": who, "agent": a.agent, "task": 0}, []
        if not item.isdigit():
            raise CommandError("usage: wl focus AGENT N [--minutes M] | wl focus AGENT off")
        return "", {"op": "focus", "by": who, "agent": a.agent, "task": int(item), "minutes": a.minutes}, []
    if cmd == "interrupt":  # this machine only: the service runs it here and posts no event
        return "", {"op": "interrupt", "by": who, "agent": a.agent}, []
    if cmd == "agents":  # this machine only: the service shows the idle monitor's data (harness/idlemon.py)
        return "", {"op": "agents", "by": who, "n": max(1, min(a.n, 200))}, []
    if cmd == "usage":  # this machine only: the service reads its transcripts and posts no event
        return "", {"op": "usage", "by": who, "hours": max(0.1, min(a.hours, 24 * 14))}, []
    if cmd == "feed-key":  # this machine only: the service keeps the key hashes here, no event
        if a.action in ("add", "revoke") and not a.name:
            raise CommandError(f"usage: wl feed-key {a.action} NAME" + (" --topic TOPIC" if a.action == "add" else ""))
        if a.action == "add" and not a.topic.strip():
            raise CommandError("usage: wl feed-key add NAME --topic TOPIC")
        return "", {"op": "feed_key", "by": who, "action": a.action, "name": a.name, "topic": a.topic}, []
    if cmd == "update":
        if a.status:
            return update_status(state, now), None, []
        if a.cancel:  # this machine only: the service runs it here and posts no event
            return "", {"op": "update_cancel", "by": who}, []
        if a.force and not may_force_update(state, who):
            raise CommandError("`wl update --force` stops running agent turns: only a person or an agent "
                               "of the harness topic may use it. Use `wl update` (it waits for the agents).")
        return "", {"op": "update", "by": who, "force": a.force, "machine": machine}, []

    # read-only commands
    if cmd == "lease-check":
        code, text = lease_check(state, a.res, as_ or a.as_ or "", now)
        return CodedText(text, code), None, []
    if cmd in ("inbox", "wait"):
        msgs = state.inbox(who, read)
        lines = [f"[{fmt_time(m.at)}] {m.sender}{f' re #{m.task}' if m.task else ''}: {m.text}"
                 for m in msgs]
        note = ("" if cmd == "inbox" else
                "\n(no need to wait: the harness delivers worklog messages to you as they arrive)")
        mark = [] if cmd == "inbox" and a.peek else [m.id for m in msgs]
        return ("\n".join(lines) or "(no unread messages)") + note, None, mark
    if cmd == "list":
        shown = [t for t in sorted(state.tasks.values(), key=lambda t: (t.status == "done", t.prio, t.num))
                 if a.all or t.status not in ("done", "dropped")]
        return "\n".join(_task_line(t, now, state.topic_path) for t in shown) or "(no work items)", None, []
    if cmd == "show":
        t = state.tasks.get(a.task)
        if t is None:
            raise CommandError(f"no work item #{a.task}")
        rows = [("title", t.title), ("status", t.status), ("owner", t.owner),
                ("progress", t.progress if t.status == "claimed" else ""), ("prio", t.prio),
                ("topic", state.topic_path(t.topic)), ("files", t.files), ("created_by", t.created_by),
                ("desc", t.desc), ("result", t.result),
                ("after", ", ".join(f"#{n}" for n in t.after)),
                ("waiting on", ", ".join(f"#{n}" for n in state.waiting_on(t))),
                ("deferred", f"until {fmt_utc(t.until)}" if t.deferred(now) else ""),
                ("linked", "; ".join(f"{x['kind']} {x['target']}" + (f" on {x['machine']}" if x.get("machine") else "")
                                     for x in t.links))]
        out = [f"{k:>10}: {v}" for k, v in rows if v not in ("", None)]
        out.append(f"{'created':>10}: {fmt_time(t.created)}   updated: {fmt_time(t.updated)}"
                   + (f"   last check-in: {fmt_time(t.checkin_at)}" if t.status == "claimed" else ""))
        out += [f"  [{fmt_time(at)}] {who_}: {text}" for at, who_, text in t.notes]
        return "\n".join(out), None, []
    if cmd in ("status", "workers"):
        out = ["Agents and subagents (`wl agents`: working or idle on this machine):"]
        shown = [w for w in state.workers.values() if a.all or not state.is_gone(w.name, now, live, machine)]
        hidden = len(state.workers) - len(shown)
        for w in sorted(shown, key=lambda w: -w.seen):
            st = "stale" if state.is_stale(w.name, now) else "active"
            where = f" on {w.machine}" if w.machine else ""
            activity = f"  ({busy[w.name]})" if busy and w.name in busy else ""
            out.append(f"  {w.name:<34} {st:<6} seen {fmt_time(w.seen)}{where}  {w.desc}{activity}")
        if hidden:
            out.append(f"  ({hidden} gone: no harness instance on {machine or 'this machine'}, or unseen "
                       f"{GONE_AFTER // 86400} days (terminal sessions {GONE_AFTER_TERMINAL // 3600} h, subagents "
                       f"{GONE_AFTER_SUB // 3600} h); none hold claims; --all shows them)")
        if cmd == "workers":
            return "\n".join(out), None, []
        out.append("Leases:")
        live = [l for l in state.leases.values() if l.expires > now]
        out += [f"  {l.resource:<14} {l.owner} until {fmt_time(l.expires)}"
                + (f" [{prio_name(l.prio)}]" if l.prio != LEASE_PRIOS["normal"] else "") + f"  {l.why}"
                + (f"  YIELD requested by {y.by} ({prio_name(y.prio)})" if (y := state.yield_requested(l.resource, now))
                   else "") for l in live] or ["  (none)"]
        out += [f"  {res:<14} kept for {w.by} until {fmt_time(w.until)} (yield request, {prio_name(w.prio)})"
                for res, w in sorted(state.lease_waits.items()) if w.until > now and not state.live_lease(res, now)]
        out.append("Open work items:")
        open_ = [t for t in sorted(state.tasks.values(), key=lambda t: (t.prio, t.num))
                 if t.status not in ("done", "dropped")]
        out += [_task_line(t, now, state.topic_path) for t in open_] or ["  (none)"]
        # Ready work that waits only because its agent is in a long turn (from the Acer patch, #189).
        held = []
        if busy:
            from . import config
            for name, activity in sorted(busy.items()):
                w = state.workers.get(name)
                if w is None:
                    continue
                keys = topic_keys(w, config.WORKLOG_TOPIC_ALIASES)
                tasks = [t for t in state.ready(name, now) if topic_matches(t.topic, keys, state.topic_parents)]
                if tasks:
                    held.append(f"  {name}: {activity}; ready: " + ", ".join(f"#{t.num}" for t in tasks))
        focus = [f"  {agent}: #{f['task']} for {f['by']} until {fmt_time(f['until'])}"
                 for agent, f in sorted(state.focus.items()) if f["until"] > now]
        if focus:
            out.append("Focus (the agent answers this person first):")
            out += focus
        if held:
            out.append("Ready work items waiting on active turns:")
            out += held
        if who:
            out.append(f"Unread for {who}: {len(state.inbox(who, read))}")
        return "\n".join(out), None, []
    if cmd == "log":
        return "\n".join(f"[{fmt_time(at)}] {who_}: {what}" for at, who_, what in state.history[-a.n:]) \
            or "(empty)", None, []
    return HELP, None, []


def lease_check(state: Worklog, res: str, who: str, now: float) -> tuple[int, str]:
    """(exit code, text) of `wl lease-check RES`: LEASE_CHECK_YIELD when a yield is requested from the holder,
    LEASE_CHECK_LOST when `who` is given and does not hold the lease, else 0."""
    held, wait = state.live_lease(res, now), state.yield_requested(res, now)
    if wait and held:
        return LEASE_CHECK_YIELD, (
            f"YIELD {res}: {wait.by} needs it ({prio_name(wait.prio)}: {wait.why}). Stop at this safe point, "
            f"restore the app network (Wi-Fi), then `wl unlease {res}`. The lease of {held.owner} ends at "
            f"{fmt_time(held.expires)} in any case.")
    if who and (held is None or held.owner != who):
        return LEASE_CHECK_LOST, (f"{who} does not hold {res}" + (f": {held.owner} does" if held else
                                                                    " (it ended or was never taken)"))
    if held is None:
        return 0, f"{res} is free"
    return 0, f"{res}: {held.owner} until {fmt_time(held.expires)} [{prio_name(held.prio)}], no yield request"


def may_force_update(state: Worklog, who: str) -> bool:
    """`wl update --force` restarts busy machines at once (it stops their turns): a person may
    (as `/update force:True`, which is for server admins), and an agent of the harness topic."""
    if PERSON_RE.match(who):
        return True
    base = who.split("/")[0]
    w = state.workers.get(base) or Worker(base)
    from . import config
    return topic_matches("harness", topic_keys(w, config.WORKLOG_TOPIC_ALIASES), state.topic_parents)


def update_status(state: Worklog, now: float) -> str:
    """`wl update --status`: the last `/update all` request and each machine's result."""
    if not state.updates:
        return "(no update request yet)"
    req = max(state.updates)
    u = state.updates[req]
    lines = [f"update request {req}: {u['by']} at {fmt_time(u['at'])}" + (" (force)" if u["force"] else "")]
    for machine, r in sorted(u["results"].items()):
        move = f" {r['old']} -> {r['new']}" if r["old"] and r["new"] and r["old"] != r["new"] else ""
        lines.append(f"  {'ok  ' if r['ok'] else 'FAIL'} {machine}{move}: {r['text']} ({fmt_time(r['at'])})")
    missing = sorted(state.bot_machines(now) - set(u["results"]))
    if missing:
        lines.append("  no answer yet: " + ", ".join(missing))
    return "\n".join(lines)


# --------------------------------------------------------- event encoding
# Each event is one Discord message: a readable line, then the event as JSON
# on a small "-#" line. Backticks are escaped so the JSON can sit in `code`.
MARKER = "-# wl `"
PAYLOAD_MAX = 1700  # characters of event JSON in one message (Discord allows 2000 in all)


def _payload(ev: dict) -> str:
    return json.dumps(ev, separators=(",", ":"), ensure_ascii=False).replace("`", "\\u0060")


def wire_len(text: str) -> int:
    """Length as Discord counts it (UTF-16 code units: a character above U+FFFF is 2)."""
    return len(text) + sum(ord(c) > 0xFFFF for c in text)


DISCORD_MAX = 2000


def encode(ev: dict, summary: str) -> str:
    payload = _payload(ev)
    summary = summary.replace("\n", " ")[: 1900 - min(len(payload), PAYLOAD_MAX)]
    # Characters above U+FFFF count 2 in Discord: cut more if they make it too long.
    room = DISCORD_MAX - 10 - wire_len(payload) - len(MARKER) - 2
    while summary and wire_len(summary) > room:
        summary = summary[: max(0, len(summary) - max(1, wire_len(summary) - room))]
    return f"{summary}\n{MARKER}{payload}`"


def _chunks(text: str, room: int) -> list[str]:
    """text cut into pieces of at most `room` wire characters each, as JSON in an event."""
    chunks, chunk, size = [], [], 0
    for c in text:
        cost = wire_len(_payload(c)) - 2  # without the quotes
        if chunk and size + cost > room:
            chunks.append("".join(chunk))
            chunk, size = [], 0
        chunk.append(c)
        size += cost
    chunks.append("".join(chunk))
    return chunks


def split_event(ev: dict, max_payload: int = PAYLOAD_MAX) -> list[tuple[dict, str]]:
    """The #worklog messages for one event, as (event, readable line) pairs.

    An event that fits in one message is posted as it is. A longer one is posted
    as "part" events that hold the long field in order, then the event itself:
        {"op":"part","by":B,"group":G,"k":0,"n":N,"text":"<chunk 0>"} ... k=N-1
    - a send, note or topic note becomes a "long" event without the field:
        {"op":"long","of":"send","by":B,"group":G,"n":N,"to":..,"task":..}
      A bot with older code refuses "part" and "long" (unknown event), so it does
      not show or deliver a part of the message.
    - an add, done, block, release, drop or pass keeps its op and the start of
      the field, plus "group" and "n". A bot with older code applies it with the
      start only; a new bot joins the parts.
    """
    line = summary(ev)
    op = ev.get("op")
    name = LONG_FIELDS.get(op) or INLINE_FIELDS.get(op)
    if name is None or wire_len(_payload(ev)) <= max_payload:
        return [(ev, line)]
    by, group = ev.get("by"), secrets.token_hex(4)
    room = max_payload - wire_len(_payload({"op": "part", "by": by, "group": group,
                                            "k": 9999, "n": 9999, "text": ""}))
    chunks = _chunks(str(ev.get(name, "")), room)
    n = len(chunks)
    out = [({"op": "part", "by": by, "group": group, "k": k, "n": n, "text": c},
            f"🧩 {by}: part {k + 1}/{n} of a long message") for k, c in enumerate(chunks)]
    if op in LONG_FIELDS:
        rest = {key: value for key, value in ev.items() if key not in ("op", "by", name)}
        out.append(({"op": "long", "of": op, "by": by, "group": group, "n": n, **rest},
                    f"{line} [{n} parts]"))
    else:
        preview = _chunks(str(ev[name]), PREVIEW)[0] + "…"
        out.append((dict(ev, **{name: preview, "group": group, "n": n}), f"{line} [{n} parts]"))
    return out


def decode(content: str) -> dict | None:
    for line in reversed(content.splitlines()):
        if line.startswith(MARKER) and line.endswith("`"):
            try:
                ev = json.loads(line[len(MARKER):-1])
            except ValueError:
                return None
            return ev if isinstance(ev, dict) else None
    return None


def summary(ev: dict) -> str:
    """The readable line shown in #worklog for an event."""
    op, by, num = ev.get("op"), ev.get("by"), ev.get("task")
    op = {"topic": "area", "topic_set": "area_set"}.get(op, op)  # both op names are taken (old: area*)
    topic = str(ev.get("topic") or ev.get("area", ""))
    text = str(ev.get("text", "")).strip()
    return {
        "register": f"👋 {by} registered" + (f" on {ev.get('machine')}" if ev.get("machine") else ""),
        "add": f"➕ {by} added: {ev.get('title', '')}",
        "claim": f"🔒 {by} claims #{num}" + (f": {text}" if text else ""),
        "checkin": f"📋 #{num} · {by}: {text}",
        "note": f"📝 {by} on #{num}: {text[:300]}",
        "done": f"✅ {by} finished #{num}" + (f": {text[:300]}" if text else ""),
        "block": f"⛔ {by} blocked #{num}" + (f": {text[:300]}" if text else ""),
        "release": f"🔓 {by} released #{num}" + (f": {text[:300]}" if text else ""),
        "drop": f"🗑️ {by} dropped #{num}",
        "reopen": f"♻️ {by} reopened #{num}",
        "depends": f"🔗 #{num} waits on " + (", ".join(f"#{n}" for n in _nums(ev.get("after"))) or "nothing"),
        "pass": f"↪️ {by} passes on #{num}: {text[:300]}",
        "link": (f"🔗 {by} unlinks " + (f"{ev.get('kind') or 'job'} {ev.get('target')}" if ev.get("target") else "all jobs")
                 + f" from #{num}" if ev.get("off") else f"🔗 {by} links {ev.get('kind')} {ev.get('target')} to #{num}"),
        "lease": f"🔑 {by} " + ("asks to preempt " if ev.get("preempt") else "leases ") + f"{ev.get('res')} ({ev.get('ttl')}s"
                 + (f", {ev['prio']}" if ev.get("prio") else "") + f"): {ev.get('why', '')}",
        "unlease": f"🔓 {by} released lease {ev.get('res')}",
        "agents": f"🛰️ {ev.get('machine')}: " + ", ".join(
            f"{str(a.get('n', '')).split('@')[0]} {a.get('s', '')}" + (f" {len(a['b'])} busy" if a.get("b") else "")
            for a in ev.get("agents", []) if isinstance(a, dict)),
        "area": f"🗂️ {by} on topic {topic}: " + "; ".join(x for x in (
            f"{ev.get('label') or 'Dashboard'} {ev['link']}" if ev.get("link") else "",
            f"removed {ev['unlink']}" if ev.get("unlink") else "",
            str(ev.get("note", ""))[:300]) if x),
        "area_set": f"🗂️ {by} moved #{num} to topic {topic[:TOPIC_MAX]}",
        "topic_parent": f"🗂️ {by}: topic {ev.get('topic')} " + (
            f"is below {ev['parent']}" if ev.get("parent") else "is a top topic"),
        "update": f"⬇️ {by} asks every harness to update" + (" (force)" if ev.get("force") else ""),
        "updated": ("✅" if ev.get("ok") else "❌") + f" {ev.get('machine')} update: {text[:300]}",
        "send": f"✉️ {by} → {ev.get('to')}" + (f" re #{ev['task']}" if ev.get("task") else "")
                + f": {text[:300]}",
        "focus": (f"🎯 {ev.get('agent')} focuses on #{ev.get('task')} for {by}"
                  if _int(ev.get("task")) else f"🎯 {by} ends the focus of {ev.get('agent')}"),
        "part": f"🧩 {by}: part {_int(ev.get('k')) + 1}/{ev.get('n')} of a long message",
        "long": f"📨 {by}: long {ev.get('of')}" + (f" on #{num}" if num else "")
                + (f" to {ev.get('to')}" if ev.get("to") else "") + f" [{ev.get('n')} parts]",
    }.get(op, f"{op} by {by}")


def _int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0
