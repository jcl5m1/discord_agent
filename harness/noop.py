"""No-op replies: turn text that the harness does not post to Discord (#2429, #3032).

The user (12-28) found too many messages that only say "No action needed", and (01-02) never
wants to see SENTINEL. Two rules:

1. SENTINEL never posts, in any segment, also in one that a person started (#3032). A reply that
   is only the sentinel does not post. A line that is only the sentinel is removed from a reply
   with real text. A reply that starts with the sentinel and then has real text does not post in
   a segment that no person started; in a person's segment the rest posts, so that no answer is
   lost. A mention of the sentinel in a sentence or in code stays.
2. In a segment that no person started (a worklog message, a reminder, a dispatch, the
   coordinator, the system health monitor), a final reply also does not post when it is empty,
   or one short line that is only one of NOOP_PHRASES (case, Markdown emphasis and end
   punctuation do not matter). In a person's segment such a reply posts.

Rule 2 is strict on purpose: a phrase with more text after it ("No action needed. The build
failed.") still posts, because the extra text can be news.

harness/bot.py uses visible() for each text it shows, also for the live edits of a running turn,
and why_hidden() for the decision at the end of a segment.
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
    """Why the reply of an automated segment is a no-op ("empty", "sentinel", "phrase"); None if it must post."""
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


# The sentinel at the start of a reply, with the punctuation after it. "[noop](url)" is a link.
_LEADING = re.compile(r"(?:\s*\[noop\](?!\()(?:[ \t]*[.:;,!]+|[ \t]+[-\u2013\u2014]+(?=[ \t]))?)+", re.IGNORECASE)
# A line that is only the sentinel. Four spaces before it make it code.
_SENTINEL_LINE = re.compile(r" {0,3}\[noop\][ \t]*", re.IGNORECASE)
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")


def _without_sentinel(text: str) -> str:
    """text without a sentinel at its start and without lines that are only the sentinel."""
    if "\n" not in text.strip() and _normalize(text) == SENTINEL:  # also `[noop]` or **[noop]** as the whole reply
        return ""
    if leading := _LEADING.match(text):
        text = text[leading.end():]
    lines, fence = [], ""
    for line in text.split("\n"):
        if mark := _FENCE.match(line):
            if not fence:
                fence = mark[1]
            elif mark[1].startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
        elif not fence and _SENTINEL_LINE.fullmatch(line.rstrip("\r")):
            if lines and not lines[-1].strip():
                lines.pop()  # keep one blank line, not two
            continue
        lines.append(line)
    return "\n".join(lines).strip()


def visible(text: str | None, person: bool, partial: bool = False) -> str:
    """The part of a segment's text that the user may see; "" when there is none.

    person: a person started the segment. partial: the text still grows (a live edit), so a last
    line that can become the sentinel ("[no") is left out too."""
    text = (text or "").strip()
    if not person and text.lower().startswith(SENTINEL):
        return ""
    text = _without_sentinel(text)
    if partial and text:
        head, _, last = text.rpartition("\n")
        if SENTINEL.startswith(_EMPHASIS.sub("", last).strip().lower()):
            return head.strip()
    return text


def why_hidden(text: str | None, person: bool) -> str | None:
    """Why the final text of a segment does not post ("empty", "sentinel", "phrase"); None if it posts.

    An empty reply in a person's segment gives None: the harness then says that there is no reply."""
    shown = visible(text, person)
    if not shown and (text or "").strip():
        return "sentinel"
    return None if person else why_noop(shown)
