"""The coordinator's limits: one place (central config). Each value can be set in the environment."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _f(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def _prio(name: str, p1: float, p2: float, p3: float) -> dict[int, float]:
    """Minutes per priority: NAME_P1, NAME_P2, NAME_P3."""
    return {1: _f(f"{name}_P1", p1), 2: _f(f"{name}_P2", p2), 3: _f(f"{name}_P3", p3)}


def _machines(text: str) -> dict[str, str]:
    """COORD_MACHINES "a=act,b=shadow,c" -> {"a": "act", "b": "shadow", "c": "shadow"} (names as worklog.machine_key)."""
    out: dict[str, str] = {}
    for part in text.split(","):
        name, _, mode = part.partition("=")
        name = name.strip().split(".")[0].lower()
        if name:
            out[name] = "act" if mode.strip().lower() == "act" else "shadow"
    return out


@dataclass
class Settings:
    # Assignment: a dispatch must be acknowledged (real activity on the item by the agent or its subagent)
    # within ACK minutes, else it is sent again; after RESENDS it goes to another agent; then it escalates.
    ack_min: dict[int, float] = field(default_factory=lambda: _prio("COORD_ACK", 10, 20, 30))
    resends: int = int(_f("COORD_RESENDS", 1))
    # Progress: a claim with no progress for NUDGE minutes gets one prompt; at RELEASE minutes it is released
    # and dispatched again. Heartbeats and "waits" check-ins are never progress.
    nudge_min: dict[int, float] = field(default_factory=lambda: _prio("COORD_NUDGE", 20, 45, 90))
    release_min: dict[int, float] = field(default_factory=lambda: _prio("COORD_RELEASE", 40, 90, 180))
    # Before a release for no progress, the claimant gets one warning (wl send) and has WARN minutes to show progress
    # (#2313: 12-27, #2302, #2304, #2272 were released while their subagents worked). 0: release at once.
    warn_min: float = _f("COORD_WARN_MIN", 15)
    # Local worktrees of an item (<root>/<repo>-wt-<N>, also -wt-<N>-suffix): their file changes (git status) are
    # progress on a claim of this machine (#2313). Their repositories' commits are read too.
    worktree_roots: tuple[str, ...] = tuple(
        r for r in os.environ.get("COORD_WORKTREE_ROOTS", "~/github").split(",") if r)
    # A claim whose check-ins only say that it waits, for PARK minutes: it must become `wl depends`,
    # `wl defer` or `wl link` (a parked claim hides the item from the pool).
    park_min: float = _f("COORD_PARK_MIN", 60)
    # A p1 item held by a top-level agent (not a subagent) with no subagent activity for ACK minutes was
    # not started (report items filed with --owner, #1098): it is dispatched like an unclaimed item.
    p1_agent_claim_is_unstarted: bool = os.environ.get("COORD_P1_AGENT_CLAIM", "1") != "0"
    # Releases of one item in 24 h before it escalates instead of another dispatch (a release loop).
    loop_releases: int = int(_f("COORD_LOOP_RELEASES", 2))
    # Capacity: busy subagents per machine (user 12-07: up to 20) and per agent.
    subagent_cap: int = int(_f("COORD_SUBAGENT_CAP", 20))
    agent_cap: int = int(_f("COORD_AGENT_CAP", 20))
    # A new item that an agent filed (no source key) waits this long before a dispatch, so that its author can start
    # it first (12-09 shadow: #1244 was sent to another agent 12 s before the author's subagent claimed it).
    new_grace_min: float = _f("COORD_NEW_GRACE_MIN", 3)
    # An item that an agent (or its subagent) worked on in the last AFFINITY_H hours goes back to that agent first
    # (12-09 shadow: #1053, #1115, #1005 went to another agent when their deferral ended).
    affinity_h: float = _f("COORD_AFFINITY_H", 72)
    # Items per dispatch message (one message can ask for several subagents).
    batch: int = int(_f("COORD_BATCH", 4))
    # A subagent counts as busy when it had real activity this recently (or the idle monitor says working).
    busy_s: float = _f("COORD_BUSY_S", 1800)
    # Dedupe: title word overlap (Jaccard) for "same item" among open items of one topic.
    dup_drop: float = _f("COORD_DUP_DROP", 0.8)
    dup_flag: float = _f("COORD_DUP_FLAG", 0.6)
    dup_window_h: float = _f("COORD_DUP_WINDOW_H", 48)
    # An item whose topic only an agent on another machine takes (seen in the last REMOTE_SEEN_H hours) is that
    # machine's: no dispatch here, no orphan escalation, not in ready_unassigned (12-10: #1175 simlauncher@arcade).
    remote_seen_h: float = _f("COORD_REMOTE_SEEN_H", 14 * 24)
    # Other machines (#1811, design 2.11 and step 6): "acerhelios300=act,gx10-645d=shadow" (a name with no mode is
    # shadow). The coordinator's lease (worklog.COORD_LEASE) names them; their bots then post their agent view
    # ("agents" events). shadow: the coordinator logs what it would do for that machine's agents; their bot still
    # dispatches and releases. act: the coordinator dispatches to them and owns their claims; their bot's old code
    # stands down. A machine not in the list keeps its own bot's logic (claims: 30 min with no check-in).
    machines: dict[str, str] = field(default_factory=lambda: _machines(os.environ.get("COORD_MACHINES", "")))
    # A covered machine's view older than this: the machine is offline (no dispatch to its agents).
    remote_fresh_min: float = _f("COORD_REMOTE_FRESH_MIN", 20)
    # A machine with no worklog event from any of its workers for this long is offline: the coordinator releases its
    # dead claims by the progress rule also when the machine is not covered (its bot runs no clock).
    offline_min: float = _f("COORD_OFFLINE_MIN", 120)
    # The coordinator lease: its time to live, and the time left at which the coordinator renews it. A stopped
    # coordinator's lease ends after lease_ttl_s; then the covered machines' old code runs again.
    lease_ttl_s: float = _f("COORD_LEASE_TTL_S", 1800)
    lease_renew_s: float = _f("COORD_LEASE_RENEW_S", 1200)
    # Escalations go to this agent (the main session), at most once per item and reason per REPEAT minutes.
    escalate_to: str = os.environ.get("COORD_ESCALATE_TO", "placeframe@28palomas-rtx3090")
    repeat_min: float = _f("COORD_REPEAT_MIN", 360)
    # An orphan item (no agent of its topic takes it) repeats its escalation and dashboard line at most this often.
    # The escalation goes only to an agent of the item's topic that did not pass on it (#2093).
    orphan_repeat_min: float = _f("COORD_ORPHAN_REPEAT_MIN", 1440)
    # Dormant agents (no user message for 2 days): all of them get work with COORD_WAKE_DORMANT=1; else only the agents
    # whose name starts with one of these prefixes (user 12-09, D6: every placeframe* agent).
    wake_dormant: bool = os.environ.get("COORD_WAKE_DORMANT", "0") == "1"
    wake_dormant_prefixes: tuple[str, ...] = tuple(
        p for p in os.environ.get("COORD_WAKE_DORMANT_PREFIXES", "placeframe").split(",") if p)
    # Project items only go to that project's agents: an item whose topic path starts with the key goes only to agents
    # whose name starts with it (user 12-09, D6: non-placeframe agents get no new Placeframe work).
    project_prefixes: tuple[str, ...] = tuple(
        p for p in os.environ.get("COORD_PROJECT_PREFIXES", "placeframe").split(",") if p)


SETTINGS = Settings()
