"""Coordination rules: one place that decides agent state, model fallback and stalls.

`bot.py` runs turns (locks, the global slot, provider streams, Discord output) and
`worklog_service.py` carries the worklog (events, local API, dashboard). Both ask
this module for the rules, so each rule exists once:

- Agent state: stopped, dormant, limit, busy, background or idle (agent_state).
- Model fallback: does the next provider turn run on the secondary (use_secondary)?
  `_run_turn_recovering` asks before each provider turn, so every turn path
  (messages, worklog deliveries, resume after restart, the limit resumer, health
  orders, triggers, stall continuations, crash retries) returns to Claude after a reset.
- Provider capability: can the CLI that runs the next turn run background subagents?

See docs/coordination-review.md for the design.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from . import config, limits

# The agent states, in the order the idle checker lists them.
STATES = ("stopped", "dormant", "limit", "busy", "background", "idle")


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
    if not config.AUTO_FALLBACK or inst.provider != "claude":
        return None
    configured = inst.secondary_provider is None
    provider = config.SECONDARY_PROVIDER if configured else inst.secondary_provider
    if not provider or provider == inst.provider:
        return None
    model = config.SECONDARY_MODEL if configured else inst.secondary_model
    return provider, model


def limited(inst, now: float | None = None) -> bool:
    """The Claude usage limit holds for this instance's primary."""
    return inst.provider == "claude" and limits.resume_at(now) is not None


def use_secondary(inst, now: float | None = None) -> bool:
    """The next provider turn runs on the secondary: the limit holds and a secondary exists."""
    return limited(inst, now) and secondary_settings(inst) is not None


def waits_for_limit(inst, now: float | None = None) -> bool:
    """The instance can run no turn until the limit resets (no secondary)."""
    return limited(inst, now) and secondary_settings(inst) is None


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
    channel. last_turn_end: when its last turn ended (0 = none since boot)."""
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
    if last_user is None or now - last_user > config.WORKLOG_OFFER_ACTIVE_DAYS * 86400:
        return "dormant", None  # nobody has used this channel lately: don't wake it
    return "idle", now - max(last_user, last_turn_end, boot)
