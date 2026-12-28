"""No-op replies: final turn text that the harness does not post to Discord (#2429).

The user (12-28) found too many messages that only say "No action needed". A turn that an
automated input started (a worklog message, a reminder, a dispatch, the coordinator, the system
health monitor) does not post a final reply that is:

- empty or whitespace only,
- the sentinel SENTINEL alone, or text that starts with it,
- one short line that is only one of NOOP_PHRASES (case, Markdown emphasis and end punctuation
  do not matter).

The rule is strict on purpose: a phrase with more text after it ("No action needed. The build
failed.") still posts, because the extra text can be news. The agent marks such a reply with
SENTINEL when it is a no-op too.

A turn that a person started (a Discord message, a person's worklog message) always posts its
reply: harness/bot.py applies this rule only to segments that no person started.
"""

from __future__ import annotations

import re

SENTINEL = "[noop]"

# One short line that is only one of these is a no-op reply. Lower case, no end punctuation.
NOOP_PHRASES = frozenset({
    "no action needed",
    "no action required",
    "no action needed from you",
    "nothing to report",
    "nothing to do",
    "nothing new",
    "no change",
    "no changes",
    "no update",
    "no updates",
})

# A longer line is never a phrase-only no-op.
MAX_PHRASE_LEN = 60

_EMPHASIS = re.compile(r"[*_`~]")
_END_PUNCT = re.compile(r"[\s.!:;,]+$")


def _normalize(line: str) -> str:
    text = _EMPHASIS.sub("", line).strip().lower()
    text = _END_PUNCT.sub("", text)
    return " ".join(text.split())


def why_noop(text: str | None) -> str | None:
    """Why a final reply is a no-op ("empty", "sentinel", "phrase"); None if it must post."""
    stripped = (text or "").strip()
    if not stripped:
        return "empty"
    if stripped.lower().startswith(SENTINEL):
        return "sentinel"
    if "\n" in stripped or len(stripped) > MAX_PHRASE_LEN:
        return None
    if _normalize(stripped) in NOOP_PHRASES:
        return "phrase"
    return None


def is_noop(text: str | None) -> bool:
    return why_noop(text) is not None
