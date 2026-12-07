"""Worklog mail that needs no answer waits for the agent's next turn (#576).

Each turn of a top-level agent reads its whole session context again (often 200k-500k tokens).
A turn only to read "OK, understood" or an automatic "#N done" notice wastes that. This bot
keeps such mail here (data/mail_held.json, so a restart keeps it) and gives it to the agent at
the start of its next real turn. If no turn comes, a digest turn delivers it when the oldest
message waited config.DIGEST_MIN minutes.

Only mail from agents can wait. A person's message, a dispatch, an offer, a reminder and any
message with a question always start a turn (or go into the running one) at once. When unsure,
a message is delivered.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from . import config
from .worklog import PERSON_RE

PATH: Path = config.DATA_DIR / "mail_held.json"
ACK_MAX = 160  # characters: a longer message is not a short acknowledgement
NO_REPLY_MAX = 1500  # characters: a longer "no reply needed" message is delivered at once
HEADER = "[Worklog mail that needs no answer, held for this turn]"

# "(re #12) " and "(to agent/sub-1) " prefixes that the worklog service adds.
_PREFIX = re.compile(r"^(\((re #\d+|to [^)]+)\)\s*)+")
_ACK = re.compile(
    r"^(ok(ay)?|thanks?( you)?|thx|understood|noted|got it|ack(nowledged)?|will do|agreed|"
    r"received|roger|sounds good|perfect|great|fine|👍|✅)\b[\s,.!:;-]*", re.IGNORECASE)
_NO_REPLY = re.compile(
    r"\b(no (reply|answer|response) (is )?(needed|required)|(don'?t|do not|no need to) "
    r"(reply|answer|respond)|fyi|for your information|nothing (for you )?to do)\b", re.IGNORECASE)
# The worklog's automatic notice to a work item's creator (worklog.Worklog._status).
_AUTO_NOTICE = re.compile(r"^#\d+ '.*' (done|blocked): ", re.DOTALL)
# Words that ask the reader to act, even without a question mark.
_ASK = re.compile(r"\b(please|urgent|asap|need you|can you|could you|must|stop|reboot|now:)\b",
                  re.IGNORECASE)


def low_value(sender: str, text: str) -> str | None:
    """Why this worklog message can wait for the next turn ("ack", "fyi", "done notice"),
    or None when it must be delivered at once."""
    if not sender or PERSON_RE.match(sender) or sender.startswith("harness"):
        return None  # a person, or the harness's own reminder, offer or dispatch
    body = _PREFIX.sub("", text.strip())
    if not body or "?" in body:
        return None
    if _AUTO_NOTICE.match(body):
        verb = _AUTO_NOTICE.match(body).group(1)
        return "done notice" if verb == "done" else None  # a blocked item may need its creator
    if _ASK.search(body):
        return None
    if len(body) <= ACK_MAX and _ACK.match(body):
        return "ack"
    if len(body) <= NO_REPLY_MAX and _NO_REPLY.search(body):
        return "fyi"
    return None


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


def hold(worker: str, sender: str, text: str, now: float | None = None) -> None:
    data = _load()
    items = data.setdefault(worker, [])
    if not any(i[0] == sender and i[1] == text for i in items):
        items.append([sender, text, time.time() if now is None else now])
        _save(data)


def take(worker: str) -> list[tuple[str, str, float]]:
    """The held mail of this worker (oldest first); it is removed."""
    data = _load()
    items = data.pop(worker, None)
    if items is None:
        return []
    _save(data)
    return [(s, t, at) for s, t, at in items]


def due(now: float | None = None) -> list[str]:
    """The workers whose oldest held message waited DIGEST_MIN minutes or more."""
    now = time.time() if now is None else now
    return sorted(w for w, items in _load().items()
                  if items and now - min(i[2] for i in items) >= config.DIGEST_MIN * 60)


def digest(items: list[tuple[str, str, float]]) -> str:
    """The held mail as one block of a prompt ("" if none)."""
    if not items:
        return ""
    lines = [f"- {time.strftime('%H:%M', time.localtime(at))} from {sender}: {text}"
             for sender, text, at in items]
    return HEADER + "\n" + "\n".join(lines) + "\n(Read it; answer only if something in it needs you.)"
