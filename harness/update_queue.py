"""A queued harness update: drain the agents, then update when it is safe (#524).

`/update` or an `/update all` request on a machine with agent turns running does not
skip and does not kill the turns. It queues the update here (data/update_queue.json,
so it survives a crash). While the update is pending:

- the coordinator assigns no work items and sends no offers (WorklogService.hold_work);
- each agent with a running or background turn gets DRAIN_PROMPT into its turn, once;
- worklog mail, offers and dispatches for this machine's agents are held here and
  delivered after the update (or at once on cancel). Human messages and check-in
  reminders still run.

When no turn runs and no background turn waits (bot._drain_loop checks every
DRAIN_CHECK_S), the harness pulls, restarts, and the new process delivers the held
messages. The record phase is "restarting" from just before the restart; the new
process clears it at start-up, so it never queues the same update again.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from . import config
from .worklog import PERSON_RE

PATH: Path = config.DATA_DIR / "update_queue.json"
DRAIN_CHECK_S = 15
DRAIN_TAG = "[Harness update pending]"
DRAIN_PROMPT = (
    f"{DRAIN_TAG} A harness update is pending. Reach a safe point: commit or save your work, "
    "write a progress note on your work item, do not start new subagents, background jobs or "
    "work items, and end your turn. Long jobs that must keep running: run them outside the "
    "harness (systemd-run --user / heavy); they survive the restart. Your session resumes "
    "after the update."
)


def load() -> dict | None:
    try:
        rec = json.loads(PATH.read_text())
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) else None


def save(rec: dict) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, indent=1))
    tmp.replace(PATH)


def clear() -> None:
    PATH.unlink(missing_ok=True)


def active() -> dict | None:
    """The pending update (draining or restarting), or None."""
    return load()


def draining() -> dict | None:
    """The pending update while it still waits for the agents."""
    rec = load()
    return rec if rec and rec.get("phase") == "drain" else None


def queue(by: str, channel_id: int | None = None, req: int | None = None, asker: bool = False,
          now: float | None = None) -> tuple[dict, bool]:
    """Queue an update (or add a request to the one already pending). Returns (record, new)."""
    rec = load()
    new = rec is None
    if new:
        rec = {"phase": "drain", "since": time.time() if now is None else now, "by": by,
               "channel_id": channel_id, "reqs": {}, "notified": [], "waiting": [],
               "held": [], "overdue_noticed": False}
    elif channel_id and not rec.get("channel_id"):
        rec["channel_id"] = channel_id
    if req is not None:
        rec["reqs"][str(req)] = {"asker": asker, "channel": channel_id}
    save(rec)
    return rec, new


def holds(sender: str) -> bool:
    """A worklog delivery from this sender waits for the pending update: agent mail, offers and
    dispatches do; a person's message and the harness's own reminders do not."""
    return active() is not None and sender != "harness" and not PERSON_RE.match(sender)


def hold(worker: str, sender: str, text: str) -> None:
    rec = load()
    if rec is None:
        return
    item = [worker, sender, text]
    if item not in rec["held"]:
        rec["held"].append(item)
        save(rec)


def mark_restarting() -> None:
    """Just before the restart: the new process delivers the held messages and clears the record."""
    rec = load()
    if rec is not None:
        rec["phase"] = "restarting"
        save(rec)


def take_held() -> list[tuple[str, str, str]]:
    """Drop the pending update; return the deliveries it held (to deliver now)."""
    rec = load()
    clear()
    return [tuple(h) for h in (rec or {}).get("held", [])]


def overdue(rec: dict, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    return now - rec.get("since", now) >= config.UPDATE_DRAIN_MAX_MIN * 60


def status_line(rec: dict | None) -> str:
    """'update pending since HH:MM, waiting for: a, b' (empty when none is pending)."""
    if not rec:
        return ""
    since = time.strftime("%H:%M", time.localtime(rec.get("since") or 0))
    if rec.get("phase") == "restarting":
        return f"update pending since {since}: restarting"
    waiting = rec.get("waiting") or []
    return f"update pending since {since}, waiting for: {', '.join(waiting) if waiting else 'nothing'}"
