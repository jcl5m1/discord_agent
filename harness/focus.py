"""Focus: a person asks a top-level agent to answer them first about one work item (#571).

The focus itself is worklog state (the "focus" event, Worklog.focus_of), so every machine and
both dashboards see it. Start: `wl focus AGENT N [--minutes M]`, `/focus N [minutes]` in the
agent's channel, or the dashboard "Talk to <agent> now". Stop: `wl focus AGENT off`,
`/focus off`, the dashboard "End focus", or FOCUS_IDLE_MIN minutes (or M) after the person's
last message to the agent.

While an agent is in focus, this bot:
- marks each message of a person to that agent as a priority message (PRIORITY_TAG);
- holds the agent's worklog mail, offers, dispatches and check-in reminders here
  (data/focus_held.json, so a restart keeps them) and delivers them when the focus ends;
  the coordinator gives the agent no work (WorklogService.focus_of), and its claims get the
  automatic heartbeat instead of a reminder;
- gives the agent the focus prompt once, and posts one line in its channel.

A person's message never waits for the global turn slot in practice (the longest wait in
72 h of logs before #571 was 6 s, the SEND_DELAY), so focus does not bypass that slot.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from . import config
from .worklog import PERSON_RE

PATH: Path = config.DATA_DIR / "focus_held.json"
ACTIVITY_PATH: Path = config.DATA_DIR / "agent_activity.json"
FOCUS_TAG = "[Focus]"
TOOL_BUSY_S = 60  # the dashboard shows "busy in a tool call" after this long in one tool call


def priority_tag(task: int) -> str:
    return f"[The user asks you about #{task}: answer now; delegate or pause other work]"


def focus_prompt(task: int, title: str, by: str, until: float) -> str:
    return (f"{FOCUS_TAG} {by} asks you to focus on #{task} ({title}) until "
            f"{time.strftime('%H:%M', time.localtime(until))} (it is renewed while they talk to you). "
            f"Answer their messages about #{task} first and at once. Keep replies short. "
            "Move long work to subagents or background tasks. Do not start new work items. "
            "The harness holds your worklog mail until the focus ends. "
            "If you have nothing to answer now, reply with one line and end the turn.")


def holds(sender: str) -> bool:
    """A delivery from this sender waits while its agent is in focus: agent mail, offers,
    dispatches and the harness's reminders do; a person's message does not."""
    return not PERSON_RE.match(sender)


def _load() -> dict:
    try:
        data = json.loads(PATH.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(data: dict) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    if not data:
        PATH.unlink(missing_ok=True)
        return
    tmp = PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(PATH)


def hold(worker: str, sender: str, text: str) -> None:
    data = _load()
    items = data.setdefault(worker, [])
    if [sender, text] not in items:
        items.append([sender, text])
        _save(data)


def held_workers() -> list[str]:
    return sorted(_load())


def take_held(worker: str) -> list[tuple[str, str]]:
    data = _load()
    items = data.pop(worker, [])
    _save(data)
    return [(s, t) for s, t in items]


def write_activity(activity: dict[str, dict]) -> None:
    """The agents' turn activity for the dashboard (worker -> {"tool_since", "turn_since"})."""
    try:
        ACTIVITY_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = ACTIVITY_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(activity))
        tmp.replace(ACTIVITY_PATH)
    except OSError:
        pass


def read_activity(now: float | None = None) -> dict[str, dict]:
    """The activity the bot wrote; empty when it is older than 2 minutes (the bot is down)."""
    now = time.time() if now is None else now
    try:
        if now - ACTIVITY_PATH.stat().st_mtime > 120:
            return {}
        data = json.loads(ACTIVITY_PATH.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}
