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
messages.

The drain has a time limit (UPDATE_DRAIN_MAX_MIN). A coordinator agent that always has
background subagents never reaches "no turn runs", and a drain without a limit held all
work and mail on the machine for 5.4 h (agent-stall fix, 12-07). After the limit the
harness drops the update by itself (bot._drain_give_up) and tells the asker and the
health agent. After the update or its cancel, each agent that got DRAIN_PROMPT gets
WAKE_DONE or WAKE_DROPPED, so no agent waits for an update that does not come. The record phase is "restarting" from just before the restart; the new
process clears it at start-up, so it never queues the same update again.
"""

from __future__ import annotations

import json
import re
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
    "after the update. You get a message when the update is done or dropped; if none comes "
    f"within {int(config.UPDATE_DRAIN_MAX_MIN)} min, do not wait for it: continue your work."
)
WAKE_DONE = ("[Harness update done] The harness update is done. Continue your work items now "
             "(start the subagents and jobs you held back).")
WAKE_DROPPED = ("[Harness update dropped] The pending harness update is dropped ({why}). Ignore the "
                "earlier [Harness update pending] prompt if you read it after this. It does not "
                "come now: do not wait for it. Continue your work items now (start the subagents and "
                "jobs you held back). Do not keep a claim only to wait for an update: release it with what it "
                "waits for (wl release N \"waits for the harness update\"); the idle monitor leaves it alone "
                "for a while.")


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
    if not any(h[:3] == [worker, sender, text] for h in rec["held"]):
        rec["held"].append([worker, sender, text, time.time()])  # the time: see prepare_held
        save(rec)


def mark_restarting() -> None:
    """Just before the restart: the new process delivers the held messages and clears the record."""
    rec = load()
    if rec is not None:
        rec["phase"] = "restarting"
        save(rec)


def take_held() -> list[tuple]:
    """Drop the pending update; return the deliveries it held (worker, sender, text[, held at]);
    prepare_held() makes them ready to deliver."""
    rec = load()
    clear()
    return [tuple(h) for h in (rec or {}).get("held", [])]


HELD_LABEL_AFTER = 600  # seconds: a message held longer than this is delivered with its original time
_TASK_RE = re.compile(r"^\(re #(\d+)\)|#(\d+)")
_ASSIGN_RE = re.compile(r"\bis yours\b|\bwas dispatched\b|\bplease take #\d+", re.I)


def prepare_held(held: list, task_state=None, now: float | None = None) -> list[tuple[str, str, str]]:
    """The held messages to deliver after an update or its cancel (agent-stall fix, 12-07):

    - a drain prompt is dropped (the update is over);
    - an assignment ("Work item #N is yours", a dispatch or offer) is dropped when its work item is
      now done or dropped, or another agent holds it (task_state(N) -> (status, owner) or None);
    - each message held longer than HELD_LABEL_AFTER gets its original time and how long it was held,
      so the agent checks the current state before it acts on an old alert or request."""
    from .worklog import same_agent

    now = time.time() if now is None else now
    out = []
    for h in held:
        worker, sender, text = h[0], h[1], h[2]
        at = h[3] if len(h) > 3 else None
        if str(text).startswith(DRAIN_TAG):
            continue
        m = _TASK_RE.search(str(text))
        num = int(m.group(1) or m.group(2)) if m else None
        st = task_state(num) if (num is not None and task_state is not None) else None
        if st and (str(sender).startswith(("harness:dispatch", "harness:offer")) or _ASSIGN_RE.search(str(text))):
            status, owner = st
            if status in ("done", "dropped") or (owner and not same_agent(owner, worker)):
                continue
        if at is not None and now - at >= HELD_LABEL_AFTER:
            when = time.strftime("%H:%M UTC", time.gmtime(at))
            age = now - at
            took = f"{age / 3600:.1f} h" if age >= 3600 else f"{age / 60:.0f} min"
            text = (f"[Held by a harness update: sent {when}, delivered {took} later. It can be out of date: "
                    f"check the current state before you act" + (f" (wl show {num})" if num else "") + f".]\n{text}")
        out.append((worker, sender, text))
    return out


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
