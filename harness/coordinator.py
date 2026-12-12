"""Coordination rules: one place that decides agent state, model fallback and stalls.

`bot.py` runs turns (locks, the global slot, provider streams, Discord output) and
`worklog_service.py` carries the worklog (events, local API, dashboard). Both ask
this module for the rules, so each rule exists once:

- Agent state: stopped, dormant, limit, login, busy, background or idle (agent_state).
- Model fallback: does the next provider turn run on the secondary (use_secondary)?
  The primary's limit is Claude's (account gate, model chain) or kimi's (limits.hit_provider).
  `_run_turn_recovering` asks before each provider turn, so every turn path
  (messages, worklog deliveries, resume after restart, the limit resumer, health
  orders, triggers, stall continuations, crash retries) returns to Claude after a reset.
- Provider capability: can the CLI that runs the next turn run background subagents?

See docs/coordination-review.md for the design.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from . import config, limits

# The agent states, in the order the idle checker lists them.
STATES = ("stopped", "dormant", "limit", "login", "busy", "background", "idle")


@dataclass
class AgentStatus:
    """One agent of this bot, as the coordinator sees it now."""
    worker: str
    state: str  # one of STATES
    idle: float | None = None  # seconds idle (state idle or background), else None
    provider: str = ""  # the provider the next turn uses (the secondary while the limit holds)
    background_ok: bool = True  # that provider can run background subagents


# ------------------------------------------------------------------ fallback

def secondary_settings(inst) -> tuple[str, str | None] | None:
    """(provider, model) of the instance's secondary, or None when it has none."""
    if not config.AUTO_FALLBACK:
        return None
    configured = inst.secondary_provider is None
    provider = config.SECONDARY_PROVIDER if configured else inst.secondary_provider
    if not provider or provider == inst.provider:
        return None
    model = config.SECONDARY_MODEL if configured else inst.secondary_model
    return provider, model


def fallback_settings(inst, now: float | None = None) -> tuple[str, str | None] | None:
    """The secondary a limited primary can switch to now: None without one, or while the
    secondary's own provider is at its usage limit."""
    settings = secondary_settings(inst)
    if settings is None or limits.provider_resume_at(settings[0], now) is not None:
        return None
    return settings


def primary_resume_at(inst, now: float | None = None) -> float | None:
    """When the instance's primary provider may run again, if its usage limit holds now
    (Claude: the account gate; kimi: the kimi limit)."""
    return limits.provider_resume_at(inst.provider, now)


def resolve_claude(model: str | None) -> str | None:
    """A Claude model alias ("fable", None = the default) as its model ID."""
    from .providers.base import get_provider

    return get_provider("claude").resolve_model(model)


def claude_chain(inst) -> list[str]:
    """The Claude models this instance may use, best first: its own model (resolved from an
    alias such as "fable"), then the models below it in CLAUDE_MODEL_CHAIN."""
    own = resolve_claude(inst.model)
    if not own:
        return []
    chain = config.CLAUDE_MODEL_CHAIN
    return [own] + (chain[chain.index(own) + 1:] if own in chain else [])


def claude_model(inst, now: float | None = None) -> str | None:
    """The best Claude model of the instance's chain that is not at its usage limit now
    (None: all are). At each turn start this returns the agent's own model again once its
    limit has reset."""
    return next((m for m in claude_chain(inst) if limits.model_resume_at(m, now) is None), None)


def model_label(model: str | None) -> str:
    """ "claude-opus-5-5" -> "Opus 5.5"."""
    parts = (model or "").split("-")
    if len(parts) >= 3 and parts[0] == "claude":
        return f"{parts[1].title()} {'.'.join(parts[2:])}"
    return model or "CLI default"


def limited(inst, now: float | None = None) -> bool:
    """The usage limit holds for this instance's primary. Claude: the account gate, or every
    model of its chain is at its limit. Other providers (kimi): that provider's limit."""
    if inst.provider != "claude":
        return primary_resume_at(inst, now) is not None
    if limits.resume_at(now) is not None:
        return True
    return bool(claude_chain(inst)) and claude_model(inst, now) is None


def use_secondary(inst, now: float | None = None) -> bool:
    """The next provider turn runs on the secondary: the limit holds and a secondary that is
    not limited itself exists."""
    return limited(inst, now) and fallback_settings(inst, now) is not None


def signed_out(inst, now: float | None = None) -> bool:
    """The provider of the instance's next turn failed its sign-in (limits.hit_auth): its turns fail
    until a person signs in again, so it gets no work (#1371)."""
    return limits.signed_out(next_provider(inst, now), now) is not None


def waits_for_limit(inst, now: float | None = None) -> bool:
    """The instance can run no turn until the limit resets (no usable secondary)."""
    return limited(inst, now) and fallback_settings(inst, now) is None


def next_provider(inst, now: float | None = None) -> str:
    """The provider the instance's next turn uses."""
    if use_secondary(inst, now):
        return secondary_settings(inst)[0]
    return inst.provider


def background_ok(provider: str) -> bool:
    """The provider's CLI can run subagents in the background (the turn stays free)."""
    from .providers.base import _REGISTRY

    cls = _REGISTRY.get(provider)
    return bool(cls and getattr(cls, "supports_background_tasks", False))


# ------------------------------------------------------------------ agent state

def agent_state(inst, turn: dict | None, channel_busy: bool, last_user: float | None,
                last_turn_end: float, boot: float, now: float | None = None) -> tuple[str, float | None]:
    """(state, idle seconds) of one instance.

    turn: its active turn (bot._active_turns) or None. channel_busy: its channel lock is
    held (a turn is queued or starting). last_user: when the user last wrote in its
    channel (its last processed message; None = none). last_turn_end: when its last turn
    ended (0 = none since boot)."""
    now = time.time() if now is None else now
    if inst.stopped:
        return "stopped", None
    if turn is not None:
        if turn.get("waiting_background"):
            # A turn that only waits for its background subagents counts as idle: work goes into it.
            return "background", now - turn.get("last_event_at", now)
        return "busy", None
    if channel_busy:
        return "busy", None
    if waits_for_limit(inst, now):
        return "limit", None
    if signed_out(inst, now):
        return "login", None
    # Dormant: no user message and no turn in the channel lately (nobody uses it: don't wake it).
    # A turn counts: an agent that only works on dispatched items, or whose user only writes into
    # running turns (steered messages don't move last_user), is in use (#1239).
    recent = max(last_user or 0, last_turn_end or 0)
    if not recent or now - recent > config.WORKLOG_OFFER_ACTIVE_DAYS * 86400:
        return "dormant", None
    return "idle", now - max(recent, boot)


# ------------------------------------------------------------------ assignment

# Why a ready work item is not assigned now. A finding is a violation of the rule
# "no unclaimed ready work while capable agents are idle" when an idle agent of its
# topic could take it and the reason is not a rule that protects the work.
REASONS = {
    "files": "its files overlap a claimed work item's files",
    "backoff": "a failed dispatch waits out its backoff",
    "retries": "its dispatch retries are used up (WORKLOG_DISPATCH_RETRIES)",
    "offered": "it was offered to another agent (OFFER_WAIT)",
    "machine-limit": "this machine's dispatches in flight reached WORKLOG_DISPATCH_MAX",
    "agent-limit": "its idle agents have WORKLOG_DISPATCH_MAX_PER_AGENT dispatches in flight",
    "wake-limit": "its agent had WAKE_LIMIT deliveries this hour",
    "passed": "every agent of its topic passed on it",
    "busy": "the agents of its topic are busy",
    "settling": "its idle agents ended a turn less than WORKLOG_DISPATCH_AFTER ago or talk with the user (focus)",
    "dormant": "the agents of its topic on this machine are dormant, stopped or limited",
    "login": "the agents of its topic on this machine are signed out of their provider: a person must sign in "
             "again (/login in Discord, or `claude auth login` on the machine)",
}
PROTECTING = {"files", "backoff", "offered", "busy", "settling", "dormant", "agent-limit", "wake-limit"}
REPORT_REPEAT = 6 * 3600  # the same finding goes to the health agent at most this often


@dataclass
class Finding:
    task: int
    reason: str  # a key of REASONS
    workers: list[str]  # the idle agents of its topic (empty: none)

    @property
    def violation(self) -> bool:
        # A work item every agent of its topic passed on has no agent at all, and a signed-out agent
        # needs a person: always reported.
        return self.reason in ("passed", "login") or (bool(self.workers) and self.reason not in PROTECTING)

    def text(self) -> str:
        who = f" Idle agents of its topic: {', '.join(self.workers)}." if self.workers else ""
        return f"#{self.task} is ready and unclaimed: {REASONS.get(self.reason, self.reason)}.{who}"


@dataclass
class Plan:
    assign: list[tuple[AgentStatus, object]]  # (agent, task)
    findings: list[Finding]
    blocks: dict[str, str]  # worker -> why it got nothing (for the idle checker)
    fallback: dict[int, str] = field(default_factory=dict)  # task -> the agent that last worked it (#1263)


# An agent that is not stopped or dormant can get its own work back (last_worker).
ALIVE = ("limit", "busy", "background", "idle")


def last_worker(task, agents: dict[str, AgentStatus]) -> str | None:
    """The live agent of this bot that last worked on the item: its last claimant, else the latest
    author of a note or check-in, else its creator. A subagent ("x@host/sub-N") counts as its parent
    agent. An agent that passed on the item is skipped. When every agent of the item's topic passed,
    this agent gets the item (#1263: placeframe's subagents did the harness-topic #1115; only
    harness-2 has that topic, it passed, and the item had no agent)."""
    names = [task.last_owner] + [by for _, by, _ in reversed(task.notes)] + [task.created_by]
    for by in names:
        base = (by or "").split("/")[0]
        if not base or base in task.passes or by in task.passes:
            continue
        a = agents.get(base)
        if a is not None:
            return base if a.state in ALIVE else None
    return None


def candidate(agent: AgentStatus, after: float) -> bool:
    """An agent that can get a dispatch now: idle for `after`, or only waiting for its
    background subagents when its provider runs them (the dispatch goes into that turn)."""
    if agent.idle is None or agent.idle < after:
        return False
    return agent.state == "idle" or (agent.state == "background" and agent.background_ok)


def plan(service, agents: list[AgentStatus], now: float) -> Plan:
    """The dispatches to make now, and why each other ready work item waits.

    Each ready work item (best first) in a topic of this bot's agents goes to one idle
    candidate agent of its topic. Agents whose provider runs background subagents come
    first, then the longest idle. An agent's own claims do not hold it back; only its
    dispatches in flight count (WORKLOG_DISPATCH_MAX_PER_AGENT). The rules that protect
    the work stay: file overlap with claimed work, OFFER_NEW_AFTER, OFFER_WAIT, and the
    dispatch backoff. When every agent of its topic passed on an item, the live agent that
    last worked on it gets it (last_worker; Plan.fallback), else it is a "passed" finding."""
    from .worklog import topic_keys, topic_matches
    from .worklog_service import OFFER_NEW_AFTER, OFFER_WAIT

    state = service.state
    after = config.WORKLOG_DISPATCH_AFTER
    mine = {a.worker: a for a in agents if a.worker in state.workers}
    keys = {w: topic_keys(state.workers[w], config.WORKLOG_TOPIC_ALIASES) for w in mine}
    in_flight = {w: len(service._dispatched_in_flight(w)) for w in mine}
    machine_flight = sum(in_flight.values())
    cap = config.WORKLOG_DISPATCH_MAX
    per_agent = config.WORKLOG_DISPATCH_MAX_PER_AGENT
    busy_files: set[str] = set()
    for t in state.tasks.values():
        if t.status == "claimed":
            busy_files |= service._file_set(t.files)
    # An agent in focus (harness/focus.py) talks with the user: it gets no new work.
    focus_of = getattr(service, "focus_of", None)
    order = sorted((a for a in mine.values()
                    if candidate(a, after) and not (focus_of and focus_of(a.worker, now))),
                   key=lambda a: (not a.background_ok, -(a.idle or 0), a.worker))
    used: set[str] = set()
    assign: list[tuple[AgentStatus, object]] = []
    findings: list[Finding] = []
    blocks: dict[str, str] = {}
    fallback: dict[int, str] = {}
    for t in state.ready(now=now):  # a deferred work item (`wl defer`) is not ready
        if now - t.created < OFFER_NEW_AFTER:
            continue
        topical = [w for w in mine if topic_matches(t.topic, keys[w], state.topic_parents)]
        if not topical:
            continue  # not a topic of this bot's agents
        base_passed = {w for w in topical if w in t.passes or w.split("/")[0] in t.passes}
        open_to = [w for w in topical if w not in base_passed]
        idle = [a.worker for a in order if a.worker in open_to]
        if not open_to:
            prev = last_worker(t, mine)
            if prev is None:
                findings.append(Finding(t.num, "passed", [a.worker for a in order if a.worker in topical]))
                continue
            # Every agent of its topic passed: the agent that last worked on it gets it, also outside its topics.
            fallback[t.num] = prev
            open_to = [prev]
            idle = [a.worker for a in order if a.worker == prev]
        files = service._file_set(t.files)
        reason = None
        if files & busy_files:
            reason = "files"
        elif t.num in service._offers and service._offers[t.num][0] not in open_to \
                and now - service._offers[t.num][1] < OFFER_WAIT:
            reason = "offered"
        elif not service._dispatch_due(t.num, now):
            at, attempts = service._dispatch_attempts(t.num)
            reason = "retries" if attempts >= config.WORKLOG_DISPATCH_RETRIES else "backoff"
            if not idle and any(mine[w].state == "login" for w in open_to):
                # Its agents are signed out: that is why the dispatches failed, and only a person's sign-in
                # fixes it. Say so, not "retries are used up" (#1463).
                reason = "login"
        elif cap and machine_flight + len(assign) >= cap:
            reason = "machine-limit"
        if reason is None:
            free = [mine[w] for w in idle if w not in used and in_flight[w] < per_agent]
            if free:
                agent = free[0]
                used.add(agent.worker)
                assign.append((agent, t))
                busy_files |= files
                continue
            if idle:
                reason = "agent-limit"
            elif any(mine[w].state in ("busy", "background") for w in open_to):
                reason = "busy"
            elif any(mine[w].state == "idle" for w in open_to):
                # Idle, but not a candidate yet: its turn ended less than WORKLOG_DISPATCH_AFTER ago, or it
                # is in focus. It gets the work in a later loop: it is not dormant (idlemon #806).
                reason = "settling"
            elif any(mine[w].state == "login" for w in open_to):
                # Not dormant: its agent is in use, but each turn fails until a person signs in (#1371).
                reason = "login"
            else:
                reason = "dormant"
        findings.append(Finding(t.num, reason, [w for w in idle if w not in used]))
        for w in idle:
            blocks.setdefault(w, reason)
    return Plan(assign, findings, blocks, fallback)


def dispatch_text(task, worker: str, background: bool, topic_path: str = "") -> str:
    """The turn text for a dispatched work item. It never asks for subagents from a CLI that
    cannot run them in the background. It starts "Work item #N ... is claimed for you"
    (bot._DISPATCHED_ITEM finds the work item in a queued turn by this text)."""
    desc = f"\n{task.desc[:600]}" if task.desc else ""
    head = (f"Work item #{task.num} (p{task.prio}" + (f", {topic_path}" if topic_path else "")
            + f") is claimed for you: {task.title}{desc}\n")
    if background:
        how = ("Do it now: start a subagent on it (its `wl` commands use "
               f"`--as {worker}/sub-1`), tell it to read the work item first (`wl show {task.num}`) "
               "and to do the work. ")
    else:
        how = (f"Do it now, in this turn: read the work item first (`wl show {task.num}`), then do the "
               "work yourself. Your CLI cannot run background subagents, so do not try to start one. "
               "Keep each turn short: start long jobs (builds, training, long tests) as detached jobs "
               "(`heavy`, `systemd-run --user`), then end the turn and check them in a later turn. ")
    return (head + how + "Keep the claim alive while it runs: "
            f'`wl checkin {task.num} "<progress>"` at least every 30 min. When the result is '
            f'verified, close the item: `wl done {task.num} "<result>"`. If it isn\'t yours to do '
            f'(other project, needs the user, waits on other work), release it and say why: '
            f'`wl release {task.num}` plus `wl pass {task.num} "<why>"` or '
            f"`wl depends {task.num} --on <work items>`. Then stop; don't start other work.")


class Reporter:
    """Sends the violations of the assignment rule to the health agent, each at most once
    per REPORT_REPEAT, and logs every change."""

    def __init__(self):
        self.sent: dict[tuple[int, str], float] = {}
        self.last: set[tuple[int, str]] = set()

    def due(self, findings: list[Finding], now: float) -> list[Finding]:
        out = []
        current = {(f.task, f.reason) for f in findings if f.violation}
        for f in findings:
            key = (f.task, f.reason)
            if key in current and (key not in self.sent or now - self.sent[key] >= REPORT_REPEAT):
                self.sent[key] = now
                out.append(f)
        self.last = current
        return out


# ------------------------------------------------------------------ stall policy
# One policy for every provider (bot._run_turn applies it):
# - no provider event for AGENT_STALL_AFTER seconds: the turn is stalled;
# - a turn that ran AGENT_TURN_MAX seconds in the foreground is too long (a poll loop
#   in a turn holds the channel and a slot, and its own polls reset the stall deadline).
# Time spent only waiting for background subagents counts for neither
# (BACKGROUND_WAIT_MAX_HOURS limits that wait in the Claude provider).

def set_waiting_background(turn: dict, waiting: bool, now: float | None = None) -> None:
    """Record that the turn now only waits for background tasks (or works again)."""
    now = time.time() if now is None else now
    if waiting and not turn.get("waiting_background"):
        turn["fg_used"] = turn.get("fg_used", 0.0) + now - turn.get("fg_since", turn.get("started_at", now))
    elif not waiting and turn.get("waiting_background"):
        turn["fg_since"] = now
    turn["waiting_background"] = waiting


def foreground_seconds(turn: dict, now: float | None = None) -> float:
    """How long the turn has worked in the foreground (not only waiting for background tasks)."""
    now = time.time() if now is None else now
    used = turn.get("fg_used", 0.0)
    if not turn.get("waiting_background"):
        used += now - turn.get("fg_since", turn.get("started_at", now))
    return used


def stall_wait(turn: dict, now: float | None = None) -> float | None:
    """How long to wait for the next provider event before the stall policy acts (None: no limit)."""
    if turn.get("waiting_background"):
        return None
    waits = []
    if config.AGENT_STALL_AFTER > 0:
        waits.append(config.AGENT_STALL_AFTER)
    if config.AGENT_TURN_MAX > 0:
        waits.append(max(0.0, config.AGENT_TURN_MAX - foreground_seconds(turn, now)))
    return min(waits) if waits else None


def too_long(turn: dict, now: float | None = None) -> bool:
    """The turn has used up AGENT_TURN_MAX in the foreground."""
    return (config.AGENT_TURN_MAX > 0 and not turn.get("waiting_background")
            and foreground_seconds(turn, now) >= config.AGENT_TURN_MAX - 0.001)
