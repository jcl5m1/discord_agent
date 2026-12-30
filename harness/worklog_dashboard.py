"""Read-only worklog snapshots and a self-contained dashboard page."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from . import config, focus as focus_mod, update_queue
from .worklog import PERSON_RE, TEXT_MAX, Worklog, fmt_utc, norm_topic, same_agent, topic_keys, topic_leaf, topic_matches

HISTORY_LIMIT = 100
# The worklog coordinator's metrics, one line per tick (harness/wlcoord/run.py; docs/worklog_coordinator.md 2.9).
COORD_METRICS: Path = Path(os.environ.get("COORD_OUT", config.DATA_DIR / "wlcoord")) / "metrics.jsonl"
COORD_TAIL_BYTES = 6 << 20  # about 7 days of one-minute lines
COORD_STALE_S = 300  # no tick for this long: the card says the coordinator is not running
_coord_cache: dict = {}


def _entry(item: tuple[float, str, str]) -> dict:
    at, by, text = item
    return {"at": at, "by": by, "text": text}


# User to-do groups, in match order: a blocked task goes in the first group whose
# pattern matches its block reason. Each pattern is matched case-insensitively.
TODO_GROUPS: list[tuple[str, str, str]] = [
    ("approve", "Give a go-ahead", r"go-ahead|approv|\buser ok\b|needs user ok"),
    ("run", "Run a command", r"\bsudo\b|administrator|\badmin\b|powershell|\brun this\b|\brun(?: (?:on|in) [^.:;\n]{1,40})?:"
     r"|authorized_keys"),
    ("device", "Phone check needed", r"\bphone\b|pixel|\bapk\b|on-device|\bdevice\b|\badb\b"),
    ("hardware", "Turn on or connect hardware", r"\bps5\b|console|awake|powered|plug"),
    ("accounts", "Set up accounts or credentials", r"account|credential|\btoken\b|sign-in|api key|\.env\b"),
    ("decide", "Decide or review", r"decision|decide|review|\bpick\b|choose|approval"),
    ("later", "Parked: revisit later", r"revisit|waits for (a|real)|\bfuture\b|low priority"),
    ("other", "Check why it is blocked", r""),
]
# A block reason that clearly asks the user for something (#885): the idle monitor never touches such a
# block. ("Needs user", "Needs you", "ACTION for you", "Decision(s) for you", "Reply A", "reply 'ok'",
# "run: <command>", "Run on host: <command>", "user must", ...)
USER_ASK_RE = re.compile(
    r"\bneeds? (the )?user\b|\bneeds? you\b|\b(the )?user must\b|\byou must\b|\bfor you\b|\bfor the user\b"
    r"|\bwaits? for (the )?user\b(?!s)|\buser'?s? (ok|go-ahead|decision|answer|reply)\b|\bask(ing)? the user\b"
    r"|\breply\s+(['\"‘“]|[a-z]\d?\b|with\b|like\b|ok\b|yes\b|no\b)"
    r"|\brun\b[^.:;\n]{0,40}:\s*\S", re.I)
# The To-do groups that name an action of the user. A block reason in one of them that USER_ASK_RE does not
# match is unsure: the idle monitor leaves it blocked and asks its agent once. "later" and "other" do not
# name an action of the user: the idle monitor moves a stale one back to open.
USER_GROUPS = {"approve", "run", "device", "hardware", "accounts", "decide"}


def todo_group(reason: str) -> str:
    """The To-do group key of a block reason (the first group whose pattern matches)."""
    return next(key for key, _, rx in _TODO_RES if not rx.pattern or rx.search(reason))


def user_ask(reason: str) -> str:
    """Does a block reason ask the user for something? "ask" (clearly: USER_ASK_RE), "unsure" (its To-do
    group names an action of the user, USER_GROUPS) or "" (no: the To-do groups "later" and "other").
    The dashboard To-do and the idle monitor's stale-block check (#885) use this one rule."""
    reason = reason or ""
    if USER_ASK_RE.search(reason):
        return "ask"
    return "unsure" if todo_group(reason) in USER_GROUPS else ""


# Tasks the user has answered since they were blocked: shown last, without the one-tap buttons.
ANSWERED_GROUP = ("answered", "You answered: waiting for the agent")
_TODO_RES = [(key, title, re.compile(pattern, re.I)) for key, title, pattern in TODO_GROUPS]
SUMMARY_LIMIT = 140
# A block reason that asks only for the user's OK (the dashboard offers "OK")...
_CONFIRM_RE = re.compile(r"go-ahead|\bapprov|\bconfirm|\buser'?s? (explicit )?ok\b|\byour ok\b|\bneeds? ok\b|\bok to\b",
                         re.I)
# ... unless it asks the user to choose between options.
_CHOICE_RE = re.compile(r"\b(pick|choose|options?|which one|decisions)\b", re.I)


# The replies a block reason asks the user to send (#1665, #1772): the quoted texts in the clause after
# "reply" ("Reply 'done'", "Then reply 'installed'", "reply 'cloudflare done' or '1164 done'",
# "Reply 'testers' (...) or 'public'"). A quoted text with a placeholder ("fail: ...", "<what you saw>") is
# not a reply to send as it is. The dashboard offers one button for each reply that sends this exact text.
_REPLY_WORD_RE = re.compile(r"\breply\b", re.I)
_QUOTED_RE = re.compile(r"(?<![\w'\"\u2019])(['\"\u2018\u201c])([^'\"\u2018\u2019\u201c\u201d\n]{1,60})"
                        r"(['\"\u2019\u201d])(?![\w'])")
_QUOTE_PAIRS = {"'": "'", '"': '"', "\u2018": "\u2019", "\u201c": "\u201d"}
_CLAUSE_END_RE = re.compile(r"[.!?;](?=\s|$)|\n")
_EXAMPLE_RE = re.compile(r"(?:\bexample|\be\.g\.)\s*$", re.I)
_PLACEHOLDER_RE = re.compile(r"\.\.\.|\u2026|[<>]")
REPLY_WINDOW = 300  # characters after "reply" that can hold its options
REPLIES_MAX = 3


def expected_replies(reason: str) -> list[str]:
    """The exact replies that a block reason asks the user to send, in text order (at most REPLIES_MAX), or []."""
    reason = reason or ""
    found: list[str] = []
    for word in _REPLY_WORD_RE.finditer(reason):
        window = reason[word.end(): word.end() + REPLY_WINDOW]
        quotes = [m for m in _QUOTED_RE.finditer(window) if _QUOTE_PAIRS.get(m.group(1)) == m.group(3)]
        inside = lambda pos: any(q.start() <= pos < q.end() for q in quotes)
        end = next((m.start() for m in _CLAUSE_END_RE.finditer(window) if not inside(m.start())), len(window))
        for q in quotes:
            text = " ".join(q.group(2).split())
            if q.start() >= end:
                break
            if _EXAMPLE_RE.search(window[max(0, q.start() - 14):q.start()]):
                continue  # "(for example 'S15 done')": a form, not the reply
            if text and not _PLACEHOLDER_RE.search(text) and text not in found:
                found.append(text)
    return found[:REPLIES_MAX]


def _answer(key: str, reason: str) -> str:
    """The one-tap answer the dashboard offers: "ok" (confirm), "done" (ran the command) or ""."""
    if key == "run":
        return "done"
    if key == "approve" or (_CONFIRM_RE.search(reason) and not _CHOICE_RE.search(reason)):
        return "ok"
    return ""


_NEED_RE = re.compile(r"\b(needs?|wait(s|ing)?|requires?)\b", re.I)


def _summary(text: str) -> str:
    """The clause of a block reason that says what is needed, short enough for one line.

    It is the first clause with "need", "wait" or "require"; else the first clause.
    """
    clauses = [c.rstrip(".;") for c in re.split(r"(?<=[.;])\s", " ".join(text.split())) if c.strip(" .;")]
    if not clauses:
        return ""
    first = next((c for c in clauses if _NEED_RE.search(c)), clauses[0])
    first = first[:1].upper() + first[1:]
    if len(first) > SUMMARY_LIMIT:
        first = first[: SUMMARY_LIMIT - 1].rstrip() + "…"
    return first


def _blocked_at(task) -> float:
    """When the task was last blocked: its last [blocked] note, else its last change. A block that was handed
    over to another agent (#2709) keeps its first time."""
    if any(text.startswith(HANDED_OVER) for _, _, text in task.notes) and (start := block_start(task)):
        return start
    return next((at for at, _, text in reversed(task.notes) if text.startswith("[blocked]")), task.updated)


def is_person(sender: str) -> bool:
    """A person, not an agent (see worklog.PERSON_RE)."""
    return bool(PERSON_RE.match(sender or ""))


def _exchange(state: Worklog, task) -> tuple[dict | None, dict | None]:
    """The user's latest message on a task since it was blocked, and the owner's
    latest message after it (its acknowledgement), as {"at", "by", "text"}.
    Messages between agents do not count."""
    agents = {task.owner, task.owner.split("/")[0]} - {""}
    since = _blocked_at(task)
    answered = ack = None
    for m in state.messages:
        if m.task != task.num or m.at < since:
            continue
        if any(tag in m.text for tag in (PASSKEY_FAILED, TERMINAL_FAILED)):
            continue  # the failure of a command, sent in the user's name (tell_owner): not an answer (#2709)
        if is_person(m.sender):
            answered, ack = {"at": m.at, "by": m.sender, "text": m.text}, None
        elif answered and m.sender in agents:
            ack = {"at": m.at, "by": m.sender, "text": m.text}
    return answered, ack


def waits_for_user(state: Worklog) -> list:
    """The blocked tasks, less those that wait for unfinished tasks they depend on (the To-do rule)."""
    finished = {"done", "dropped"}
    return [task for task in state.tasks.values() if task.status == "blocked"
            and not [n for n in task.after if n in state.tasks and state.tasks[n].status not in finished]]


def block_reason(task) -> str:
    """The text of the latest block: the result of the `wl block` that blocked the task. A block without a text
    does not reuse the result of an earlier block or done (#2650): its commands (and "Approve with passkey")
    are old. Then the owner's latest check-in line (progress) is the reason."""
    result = task.result if getattr(task, "result_at", 0) >= getattr(task, "blocked_at", 0) else ""
    return (result or task.progress or "").strip()


def blocked_by(task) -> str:
    """Who blocked the task: the author of its last [blocked] note, else its owner."""
    return next((by for _, by, text in reversed(task.notes) if text.startswith("[blocked]")), task.owner) or ""


def command_backlog(state: Worklog, names, default: str) -> list[dict]:
    """The commands that blocked tasks ask the user to run (#1576), for the terminal: one entry per
    command of block_commands(), with "num", "title", "index", "command", "why" and "machine".

    The machine: one of `names` (or of the worklog's agents) named near the command; else the machine of the
    agent that blocked the task (worker name x@machine); else `default` (this machine)."""
    names = set(names) | {w.machine for w in state.workers.values()} | {default}
    entries = []
    for task in sorted(waits_for_user(state), key=lambda t: (t.prio, t.num)):
        agent = blocked_by(task).split("/")[0]
        own = agent.split("@", 1)[1] if "@" in agent else ""
        ran = passkey_ran(task)
        for index, item in enumerate(command_details(block_reason(task), task.title, names)):
            if passkey_form(item["command"]) in ran:
                continue  # it ran with passkey (#2696)
            entries.append({"num": task.num, "title": task.title, "index": index, **item,
                            "machine": item["machine"] or own or default, "owner": task.owner,
                            "replies": expected_replies(block_reason(task)),
                            "buttons": block_buttons(block_reason(task))})
    return entries


def todo(state: Worklog) -> list[dict]:
    """Blocked tasks that wait for the user, grouped by the kind of action.

    A task that waits only for unfinished tasks it depends on is left out:
    the agents, not the user, must finish those first.
    """
    items: dict[str, list[dict]] = {key: [] for key, _, _ in TODO_GROUPS}
    items[ANSWERED_GROUP[0]] = []
    for task in waits_for_user(state):
        reason = block_reason(task)
        key = todo_group(reason)
        spans = _command_spans(reason)
        commands = [span[3] for span in spans]
        if key == "run" and spans:
            action = _summary(reason[: spans[0][0]]) or "Run the command"
        else:
            action = _summary(reason) or "No block reason given"
        answered, ack = _exchange(state, task)
        ran = passkey_ran(task)
        failures = block_failures(state, task)
        items[ANSWERED_GROUP[0] if answered else key].append({
            "num": task.num,
            "title": task.title,
            "topic": task.topic,
            "topic_path": state.topic_path(task.topic),
            "owner": task.owner,
            "prio": task.prio,
            "action": action,
            "command": commands[0] if key == "run" and commands else "",
            "commands": commands,  # block_commands(): "Copy to terminal" names one by its index (#1576)
            "ran": [i for i, c in enumerate(commands) if passkey_form(c) in ran],  # ran OK with passkey (#2696)
            "ran_commands": sorted(ran),
            "sudo_more": sudo_mentions(reason),  # sudo commands in its sentences, not in "commands" (#2674)
            "failures": failures,  # the last failed run of a command: command -> block_failures() (#2709)
            "agent": hand_back_target(state, task.owner, None, task)[0],  # who gets an answer or an error now
            "reason": reason,
            "answer": _answer(key, reason),
            "replies": expected_replies(reason),  # the exact replies it asks for ("S10 done", "installed"), #1772
            "buttons": block_buttons(reason),  # the answer buttons of the terminal bar (#2701)
            "asks": user_ask(reason),  # "ask", "unsure" or "": the idle monitor's rule too (#885)
            "answered": answered,
            "ack": ack,
        })
    groups = []
    for key, title in [(key, title) for key, title, _ in TODO_GROUPS] + [ANSWERED_GROUP]:
        if items[key]:
            groups.append({
                "key": key,
                "title": title,
                "items": sorted(items[key], key=lambda item: (item["prio"], item["num"])),
            })
    return groups


# The command a block reason gives to run: the text after "run:", "run this one line:", "run on <host>:"
# or "command:". block_commands() (#1576) is the one parser: the To-do, the item view and the terminal's
# command backlog use it; "Copy to terminal" finds a command by its index in its list.
# "run once:", "run the root install again (why ...):" (#1772): up to 40 characters, then one "(...)".
# "approve with passkey: sudo ..." (#2714): these leads count only directly before a sudo command.
_COMMAND_RE = re.compile(r"\b(?:(?:(?<!-)run(?: [^.:;\n`()'\"]{1,40})?(?: \([^()\n]{1,200}\))?|command):[ \t]*"
                         r"|(?:passkey|root|terminal|execute|paste|type|enter|approve|for you|user):[ \t]*(?=`?sudo\s))", re.I)
# "run 'sudo x && y'" or "run once: 'x y'": a quoted command with a space in it, after the word "run" (#1772).
_QUOTED_COMMAND_RE = re.compile(r"\brun(?: once| this| again| (?:on|in) [\w.-]+)*:?[ \t]+'([^'\n]*\s[^'\n]*)'(?!\w)", re.I)
_FENCE_RE = re.compile(r"```[\w-]*\n?(.*?)```", re.S)
_DOLLAR_RE = re.compile(r"^[ \t]*\$ (\S.*)$", re.M)
_INLINE_RE = re.compile(r"`([^`\n]*\s[^`\n]*)`")  # inline code with a space in it: a command, not a file name
_RUN_WORD_RE = re.compile(r"\b(run|execute|paste)\b", re.I)
# Where the command after "run:" ends: two spaces, a dash, "; then", " and paste", or a sentence (or the next number
# of a list) that starts after it.
_COMMAND_END_RE = re.compile(r"\s{2,}|\s[—–]\s|\s-\s|\s*;\s*then\b|,\s*then\b|\.\s+(?=[A-Z(]|\d+[.)]\s)|\.$"
                             r"|,?\s(?:and|then|and then)\s+(?=(?:paste|reply|tell|send|post|wait|type|enter)\s)"
                             r"|\s\((?=[a-z]{3,} [a-z]{2,} [a-z]{2,}\b)")  # " (installs the timer ...)": text, not command
# "run" as a noun ("the practice run: A or B") does not give a command.
_NOUN_RUN_RE = re.compile(r"(?:^|\s)(?:a|an|the|this|that|each|every|one|first|last|next|practice|test|dry|trial|smoke|"
                          r"full|ci|e2e|benchmark|training|eval|nightly|daily|weekly|previous)\s+$", re.I)
# The explanation after a command (#2714): "sudo x -- installs the timer". " -- " is also an argument separator
# ("sudo x -- systemctl restart y"), so the text after it is an explanation only when it starts as a sentence does:
# with a word that starts no arguments, or with a verb that can also be a file name ("updates") plus an article or a
# preposition. page() gives the page the same pattern (__COMMENT_RE__), so it must be valid in JavaScript too.
_PROSE_START = (r"(?:(?:it|its|this|that|these|the|a|an|then|to|so|and|or|no|not|if|when|after|before|because|which|"
                r"you|your|i|we|please|reply|see|needs?|installs|sets|makes|enables|disables|adds|removes|deletes|"
                r"restarts|writes|turns|creates|gives|grants|shows|asks|probes|frees|reloads|applies|keeps|lets|puts|"
                r"trims|cleans|raises|lowers|allows)\s+\S"
                r"|(?:runs|starts|stops|updates|upgrades|fixes|prints|reads|checks|changes|copies|moves|limits)\s"
                r"(?:[^\n]*\s)?(?:the|a|an|and|your|to|of|for|it|on|in|with|from)\s)")
COMMENT_PATTERN = r"\s--\s+(?=" + _PROSE_START + ")"
_COMMENT_RE = re.compile(COMMENT_PATTERN, re.I)
_PROSE_START_RE = re.compile(_PROSE_START, re.I)
_QUOTES_RE = re.compile(r"""'[^'\n]*'|"(?:[^"\\\n]|\\.)*\"""")
_SUDO_RE = re.compile(r"\bsudo\s")
# Words that show that the text of a command goes on as a sentence. The second group is a plain argument at the end.
_PROSE_WORD_RE = re.compile(r"(?:^|\s)(?:(?:the|it|its|is|are|and|or|then|you|your|this|that|which|when|after|before|"
                            r"because|if|so|please|reply|once|again|first|now)(?=\s|$)"
                            r"|(?:a|an|on|in|at|for|with|from|as|by|to|of)(?=\s+\S))", re.I)
# Not exact in a root command: "(" after a space, a word that ends with "," or ":", "...", "<a placeholder>",
# "Settings > General > Sharing".
_INEXACT_RE = re.compile(r"(?:^|\s)\((?!\()|[,:](?=\s|$)|\.\.\.|…|<[A-Za-z][^<>]*>|\s>\s+\w+\s+>\s")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
COMMAND_MAX = 2000
WHY_WORDS = 25
WHY_MIN = 5  # a shorter rest of the sentence does not say why: the sentence before, else the title


def _sentence(text: str, start: int, end: int) -> tuple[int, int]:
    """The sentence (or line) around text[start:end]: its bounds. A dot in the command is not a bound."""
    bounds = [m.end() for m in re.finditer(r"[.!?](?=\s)|\n", text)]
    s = max((b for b in bounds if b <= start), default=0)
    e = min((b for b in bounds if b >= end), default=len(text))
    return s, e


def _mask(text: str) -> str:
    """text with each quoted part replaced by "x" (same length): a mark in quotes does not end a command."""
    return _QUOTES_RE.sub(lambda m: "x" * len(m.group(0)), text)


def strip_comment(command: str) -> str:
    """The command without the explanation after " -- " (_COMMENT_RE), if it has one."""
    m = _COMMENT_RE.search(_mask(command))
    return (command[:m.start()] if m else command).strip()


def _holds_prose(command: str) -> bool:
    """True when a command without marks around it seems to hold words of a sentence (its end is not clear)."""
    bare = _mask(command)
    after = re.search(r"\s--\s+([A-Za-z]+)(?=\s|$)", bare)  # "-- systemctl restart x": arguments or a sentence?
    return bool(after or _PROSE_WORD_RE.search(bare) or _INEXACT_RE.search(bare) or re.search("['\"]", bare))


def _open_command(line: str) -> tuple[str, bool]:
    """(command, clear) at the start of `line`, for a command without backticks or quotes around it. clear: its end
    is sure. A command with sudo runs as root, so the caller drops it when the end is not clear (#2714)."""
    line = strip_comment(line)
    bare = _mask(line)
    clear = True
    depth = 0
    for i, ch in enumerate(bare):  # "(or run: sudo x)": the command ends before the ")"
        depth += (ch == "(") - (ch == ")")
        if depth < 0:
            line, bare = line[:i], bare[:i]
            break
    cut = _COMMAND_END_RE.search(bare)
    if cut:
        mark, rest = cut.group(0), bare[cut.end():]
        if mark.startswith("."):
            clear = not bare[:cut.start()][-1:].isspace()  # "cp x ." or "x . It ...": the dot can be an argument
        elif not mark.strip(" \t-"):  # spaces, or " - " ("tar xf - -C /x")
            clear = not rest or rest[0] in "(—–" or bool(_PROSE_START_RE.match(rest)) or \
                (mark.strip() == "" and rest[0].isupper())
        line = line[: cut.start()]
    command = line.strip()
    return command, clear and not _holds_prose(command)


def _parse_commands(reason: str) -> tuple[list[tuple[int, int, int, str]], list[tuple[int, int, str]]]:
    """(spans, dropped). spans: (lead start, command start, command end, command) for each command, in text order.
    dropped: (start, end, text) of the sudo commands whose end is not clear: they get no button."""
    spans = []
    dropped = []
    fences = []
    for m in _FENCE_RE.finditer(reason):
        fences.append((m.start(), m.end()))
        spans.append((m.start(), m.start(1), m.end(1), strip_comment(m.group(1))))
    outside = lambda pos: not any(a <= pos < b for a, b in fences)
    for m in _COMMAND_RE.finditer(reason):
        if not outside(m.start()) or _NOUN_RUN_RE.search(reason[max(0, m.start() - 12):m.start()]):
            continue
        start = m.end()
        tick = re.match(r"`([^`\n]+)`", reason[start:])
        if tick:
            spans.append((m.start(), start + 1, start + 1 + len(tick.group(1)), strip_comment(tick.group(1))))
            continue
        if re.match(r"'[^'\n]*\s[^'\n]*'(?!\w)", reason[start:]):
            continue  # a quoted command: _QUOTED_COMMAND_RE takes it without its quotes
        line_end = reason.find("\n", start)
        line = reason[start:] if line_end < 0 else reason[start:line_end]
        command, clear = _open_command(line)
        if not clear and _SUDO_RE.search(command):
            dropped.append((start, start + len(command), command))
            continue
        spans.append((m.start(), start, start + len(command), command))
    for m in _QUOTED_COMMAND_RE.finditer(reason):
        if outside(m.start()) and not _NOUN_RUN_RE.search(reason[max(0, m.start() - 12):m.start()]):
            # the end after the quote: why text
            spans.append((m.start(), m.start(1), m.end(), strip_comment(m.group(1))))
    for m in _DOLLAR_RE.finditer(reason):
        if outside(m.start()):
            spans.append((m.start(), m.start(1), m.end(1), strip_comment(m.group(1))))
    for m in _INLINE_RE.finditer(reason):
        s, e = _sentence(reason, m.start(), m.end())
        if outside(m.start()) and _RUN_WORD_RE.search(reason[s:e]):
            spans.append((m.start(), m.start(1), m.end(1), strip_comment(m.group(1))))
    result, taken = [], []
    for span in sorted(spans, key=lambda x: x[1]):
        lead, start, end, command = span
        if any(a < end and start < b for a, b in taken):
            continue  # inside a command found before (e.g. `code` after "run:")
        taken.append((start, end))
        if command and len(command) <= COMMAND_MAX and not CONTROL_RE.search(command) \
                and command not in [r[3] for r in result]:
            result.append(span)
    return result, dropped


def _command_spans(reason: str) -> list[tuple[int, int, int, str]]:
    """(lead start, command start, command end, command) for each command, in text order."""
    return _parse_commands(reason)[0]


# A sudo command in a sentence without a lead (#2674): "(1) sudo ~/x/tune.sh swappiness 10 -- sets ...". It starts the
# text, or follows a mark or one of these words ("ssh host sudo x" and "cd x && sudo y" do not give "sudo ..").
_MENTION_RE = re.compile(r"(?:^|[.:,!?()]|\b(?:run|execute|type|paste|do|use|passkey|approve|then|and|or|please))"
                         r"[ \t]*(?=sudo[ \t]+\S)", re.I | re.M)


def sudo_mentions(reason: str) -> list[str]:
    """The sudo commands in the sentences of a block reason that block_commands() does not have: the To-do shows
    "Approve with passkey" for them, but the block does not wait for them. Same rule: no clear end, no command."""
    reason = reason or ""
    spans, dropped = _parse_commands(reason)
    skip = [(a, b) for _, a, b, _ in spans] + [(a, b) for a, b, _ in dropped]
    found = []
    for m in re.finditer(r"`([^`\n]+)`", reason):
        if re.match(r"sudo\s+\S", m.group(1)):
            found.append((m.start(1), strip_comment(m.group(1))))
        skip.append(m.span())
    for m in _MENTION_RE.finditer(reason):
        if not any(a <= m.end() < b for a, b in skip):
            command, clear = _open_command(reason[m.end():].split("\n", 1)[0])
            skip.append((m.end(), m.end() + len(command)))
            if clear:
                found.append((m.end(), command))
    known, out = [span[3] for span in spans], []
    for _, command in sorted(found):
        if not any(command in k for k in known) and "..." not in command and command not in out \
                and len(command) <= COMMAND_MAX and not CONTROL_RE.search(command):
            out.append(command)
    return out


def block_warning(reason: str) -> str:
    """What `wl block` tells the agent when the dashboard cannot take a command from the text as it is, or ""."""
    reason = reason or ""
    spans, dropped = _parse_commands(reason)
    how = "Write each command exact and in backticks after \"run:\" (run: `sudo sh /x/y.sh`), with the explanation " \
          "outside the backticks, then block again."
    if dropped:
        return f"the end of this sudo command is not clear, so the user gets no button for it: {dropped[0][2][:200]}\n  {how}"
    if not spans and _SUDO_RE.search(reason):
        return f"the text contains sudo, but no command was found in it, so the user gets no command buttons.\n  {how}"
    for _, start, _, command in spans:
        marked = reason[start - 1:start] in ("`", "'") or "\n" in reason[max(0, start - 1):start] \
            or reason[max(0, start - 2):start] == "$ "
        if not marked and _holds_prose(command):
            return f"this command seems to hold words of the explanation or a placeholder: {command[:200]}\n  {how}"
    return ""


def block_commands(reason: str) -> list[str]:
    """The one-line commands a block reason asks the user to run, in text order (see _COMMAND_RE).

    Each is the text after "run:" (or "run this one line:", "run on <host>:", "command:") to its end
    (_COMMAND_END_RE), a one-line ``` fence, a "$ " line, or `inline code` with a space in a sentence that
    says run. The explanation after " -- " is not part of it (strip_comment). A command of more than one line is
    not in the list: typed in a terminal, its newline runs it. A sudo command without a clear end is not either."""
    return [span[3] for span in _command_spans(reason or "")]


# A block command that ran with passkey (#2696): passkey_web writes one note for each approval of a work
# item's command. "[passkey ok]" (exit 0 on each host) or "[passkey failed]"; the first line ends with
# "Command: `<the command>`.".
PASSKEY_OK = "[passkey ok]"
PASSKEY_FAILED = "[passkey failed]"


def passkey_form(command: str) -> str:
    """The text that "Approve with passkey" runs for a command (sudoCommandOf of the page, less its sudo
    check): no backticks around it, no explanation after " -- " (strip_comment)."""
    return strip_comment(str(command or "").strip().strip("`").strip())


def passkey_note_command(text: str) -> str | None:
    """The command of a passkey note (the first line ends with "Command: `<command>`."), or None."""
    line = str(text or "").split("\n", 1)[0]
    at = line.find("Command: `")
    return line[at + len("Command: `"):-2] if at >= 0 and line.endswith("`.") else None


# The user did a block command (#2701): "Done" on the dashboard (the user ran it in their own terminal), or
# "Copy to terminal" with the wlrun wrapper that saw exit 0. Same first line as a passkey note
# ("... Command: `<the command>`."), so passkey_ran counts it. "[user reply]": a reply on a blocked work item.
# "[terminal failed]": wlrun saw an exit code other than 0 (the block stays, the owner is told).
USER_DONE = "[user done]"
USER_REPLY = "[user reply]"
TERMINAL_FAILED = "[terminal failed]"
DONE_NOTES = (PASSKEY_OK, USER_DONE)


# A block that went from an ended agent to a live one (tell_owner, #2709): this note, then a claim and the same
# block text again by the new owner. The block is the same one: what ran or failed since its start still counts.
HANDED_OVER = "[handed over]"


def block_start(task) -> float:
    """When the latest block started: blocked_at, or that of the first owner when the block was handed over."""
    since = getattr(task, "blocked_at", 0) or 0
    start = last_at = 0.0
    last, handed = None, False
    for at, _, text in task.notes:
        if text.startswith(HANDED_OVER):
            handed = True
        elif text.startswith("[blocked]"):
            if not (handed and text == last):
                start = at
            last, last_at, handed = text, at, False
        elif text.startswith(("[check-in]", "[released]", "[done]", "[reopened]")):
            last, handed = None, False  # the block ended there
    return start if last_at and last_at == since else since


_FAILED_WHAT_RE = re.compile(r"^(?:Passkey sudo at [^:]*:\d\d UTC: )?(.*?)"
                             r"(?:\. Nothing ran)?(?:\. The block stays)?(?:\. (?:Approved|Asked) by [^ ]+)?\.? Command: `")
_OUTPUT_END_RE = re.compile(r"\nOutput end[^\n]*:\n```\n(.*?)\n?```", re.S)


def block_failures(state: Worklog, task) -> dict[str, dict]:
    """The commands (passkey_form) of the latest block whose last run failed (#2709): {command: {"at", "kind"
    ("passkey" or "terminal"), "what" (host and exit code), "tail" (the output end), "to" (the agent that got
    the error, "" when none did), "live" (that agent was seen in OWNER_GONE)}}."""
    since, out = block_start(task), {}
    for at, _, text in task.notes:
        cmd = passkey_note_command(text) if at >= since else None
        if not cmd:
            continue
        if text.startswith(DONE_NOTES):
            out.pop(cmd, None)
        elif text.startswith((PASSKEY_FAILED, TERMINAL_FAILED)):
            kind = "passkey" if text.startswith(PASSKEY_FAILED) else "terminal"
            line = text.split("\n", 1)[0]
            what = _FAILED_WHAT_RE.match(line[line.index("]") + 1:].strip())
            tail = _OUTPUT_END_RE.search(text)
            out[cmd] = {"at": at, "kind": kind, "what": what.group(1) if what else "failed",
                        "tail": tail.group(1) if tail else "", "to": "", "live": False, "line": line}
    if out:
        for m in state.messages:
            if m.task == task.num and m.at >= since:
                for f in out.values():
                    if m.at >= f["at"] and f["line"] in m.text:
                        f["to"] = m.to
                        w = state.workers.get(m.to)
                        f["live"] = bool(w) and m.at - w.seen < OWNER_GONE
        for f in out.values():
            del f["line"]
    return out


def passkey_ran(task) -> set[str]:
    """The commands (passkey_form) of the latest block that are done: they ran OK with passkey (exit 0 on each
    host), or the user marked them done (USER_DONE), since the latest block."""
    since = block_start(task)
    return {cmd for at, _, text in task.notes if at >= since and text.startswith(DONE_NOTES)
            for cmd in [passkey_note_command(text)] if cmd}


# Who gets a work item back when the user answers its block (#2701). The owner, if it was seen in OWNER_GONE.
# A subagent (x/sub-N) that was not seen in SUB_LIVE has ended (a subagent usually ends right after its block;
# the worklog's GONE_AFTER_SUB, 2 h, is too long here): its parent x gets the item (claimed as the parent, if
# the parent was seen in OWNER_GONE). When neither is live (#2709: placeframe-compute/sub-1747 ended weeks before,
# and nobody read its messages), another live main agent that a harness bot runs gets it (live_stand_in): the
# creator's main agent, else an agent of the item's topic, else of a parent topic. Else nobody is live: the item
# goes back to open, and the message still goes to the owner (or the parent of an ended subagent), for when it
# comes back.
OWNER_GONE = 24 * 3600
SUB_LIVE = 15 * 60


def hand_back_target(state: Worklog, owner: str, now: float | None = None, task=None) -> tuple[str, bool, str]:
    """(target, live, ended) for a work item of `owner`: the agent to tell; live: claim it as the target
    (else release it to open); ended: the owner, when it is a subagent that has ended or when another agent
    stands in for it (else ""). task: the work item, to find a stand-in (live_stand_in)."""
    now = time.time() if now is None else now
    if not owner:
        return "", False, ""
    seen = lambda name, limit: name in state.workers and now - state.workers[name].seen < limit
    if "/" not in owner or PERSON_RE.match(owner):
        found = owner, seen(owner, OWNER_GONE), ""
    elif seen(owner, SUB_LIVE):
        found = owner, True, ""
    else:
        parent = owner.split("/")[0]
        found = parent, seen(parent, OWNER_GONE), owner
    if not found[1] and task is not None and not PERSON_RE.match(owner):
        other = live_stand_in(state, task, now)
        if other:
            return other, True, owner
    return found


def live_stand_in(state: Worklog, task, now: float) -> str:
    """The live main agent that gets the messages of a work item whose owner and its parent are gone (#2709):
    the creator's main agent, else the last seen agent of the item's topic, else of its nearest parent topic
    (on the owner's machine first). Only agents that a harness bot runs: a message starts a turn there. "" when none."""
    gone = task.owner.split("/")[0]
    live = {w.name: w for w in state.workers.values()
            if w.bot and "/" not in w.name and w.name != gone and now - w.seen < OWNER_GONE
            and not PERSON_RE.match(w.name)}
    creator = (task.created_by or "").split("/")[0]
    if creator in live:
        return creator
    machine = state.machine_of(task.owner)
    key, passed = norm_topic(topic_leaf(task.topic)), set()
    while key and key not in passed:
        passed.add(key)
        found = [w for w in live.values() if topic_matches(key, topic_keys(w, config.WORKLOG_TOPIC_ALIASES))]
        if found:
            return max(found, key=lambda w: (state.machine_of(w.name) == machine, w.seen)).name
        key = state.topic_parents.get(key, "")
    return ""


def _lead(num: int, title: str, target: str, ended: str, verb: str) -> str:
    """The start of a message to an agent that is not the owner: why it gets the message."""
    if not ended:
        return ""
    if same_agent(target, ended):
        return f"Your subagent {ended} {verb} #{num} '{title}' and has ended, so this comes to you. "
    return (f"{ended} {verb} #{num} '{title}' and has ended, and its main agent does not run. You are the live agent "
            "nearest to this work item (its creator or its topic), so this comes to you. ")


def hand_back_steps(state: Worklog, num: int, actor: str, message: str, why: str,
                    now: float | None = None) -> tuple[str, bool, list[tuple[str, list[str]]], list[tuple[str, list[str]]]]:
    """The wl calls that take blocked work item `num` off the To-do queue (#2696, #2701) and tell its agent.
    Returns (target, live, claim, rest): run `claim` (a list of (who, argv); empty when nobody is live); when
    it is empty or fails, run the release in `rest[0]`; then the message in `rest[1:]`. `actor` (the user)
    releases and sends. `message` is the text for the agent; this adds who gets the item."""
    task = state.tasks[num]
    target, live, ended = hand_back_target(state, task.owner, now, task)
    lead = _lead(num, task.title, target, ended, "blocked")
    claim = [(target, ["claim", str(num), why[:200]])] if live else []
    release = (actor, ["release", str(num), f"{why} No live owner: the work item is open again.", "--force"])
    return target, live, claim, [release] + ([(actor, ["send", target, lead + message, "--task", str(num)])]
                                              if target else [])


def hand_back_text(num: int, target: str, claimed: bool) -> str:
    """The end of the message to the agent: where the work item is now."""
    return (f" #{num} is claimed by you now: read this and continue it." if claimed else
            f" #{num} is open again (no live owner): claim it (`wl claim {num}`) if you continue it.")


def hand_back(run, state: Worklog, num: int, actor: str, message: str, why: str) -> str:
    """Take blocked work item `num` off the queue with `run(who, argv) -> bool` (a wl call). Returns
    "claimed by <agent>" or "open"."""
    return run_hand_back(run, num, *hand_back_steps(state, num, actor, message, why))


def run_hand_back(run, num: int, target: str, live: bool, claim: list, rest: list) -> str:
    """Run the steps of hand_back_steps with `run(who, argv) -> bool`: "claimed by <agent>" or "open"."""
    claimed = bool(claim) and run(*claim[0])
    if not claimed:
        run(*rest[0])
    for who, argv in rest[1:]:
        run(who, argv[:2] + [argv[2] + hand_back_text(num, target, claimed)] + argv[3:])
    return f"claimed by {target}" if claimed else "open"


def tell_owner(run, state: Worklog, num: int, actor: str, message: str) -> str:
    """Send `message` about work item `num` to its agent (hand_back_target), as `actor`, with `run(who, argv)`.
    The item keeps its state. When another agent stands in for an ended one, a blocked item goes to it first
    (hand_over_steps), so it can correct the block. Returns the agent, or "" (no owner, or the send failed)."""
    task = state.tasks[num]
    target, live, ended = hand_back_target(state, task.owner, None, task)
    if not target:
        return ""
    handed = ""
    if live and ended and not same_agent(target, ended) and task.status == "blocked":
        steps = hand_over_steps(task, target, actor)
        for who, argv in steps:
            if run(who, argv) is False and argv[0] == "claim":
                break  # another agent holds it now: no block in its place
        else:
            if steps:
                handed = (f" #{num} is yours now and still blocked (`wl show {num}`). If the command is wrong, correct "
                          f"the block: `wl block {num} \"<the new text>\"`.")
    sent = run(actor, ["send", target, _lead(num, task.title, target, ended, "owns") + message + handed,
                       "--task", str(num)])
    return "" if sent is False else target


def hand_over_steps(task, target: str, actor: str) -> list[tuple[str, list[str]]]:
    """The wl calls that give the block of `task` to `target` with its text unchanged: a "[handed over]" note
    (block_start), a claim and the same block again. [] for a block with no text."""
    reason = task.result.strip() if task.result_at >= task.blocked_at else ""
    if not reason:
        return []
    num = str(task.num)
    return [(actor, ["note", num, f"{HANDED_OVER} {task.owner} has ended: this block goes to {target}, unchanged."]),
            (target, ["claim", num, "Takes over the block of an ended agent"]),
            (target, ["block", num, "--", reason])]


# The output in a note about a failed command: the last TAIL_LINES lines (at most TAIL_CHARS characters),
# with the value of each NAME=value whose name looks like a secret (token, password, key, ...) hidden.
TAIL_LINES = 20
TAIL_CHARS = 2000
_OUTPUT_SECRET_RE = re.compile(r"\b([A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|_KEY|AUTH|CREDENTIALS?|COOKIE)[A-Z0-9_]*"
                        r"|(?i:password|passwd|token|secret|api[_-]?key|access[_-]?key|secret[_-]?key|auth))"
                        r"(\s*[=:]\s*)(\S+)")
_BEARER_RE = re.compile(r"\b(Bearer|token)\s+[A-Za-z0-9._~+/=-]{12,}", re.I)


def safe_tail(text: str, lines: int = TAIL_LINES) -> str:
    """The end of command output for a note: its last `lines` lines, secrets hidden, no ``` fence."""
    rows = str(text or "").replace("\r\n", "\n").replace("\r", "\n").rstrip().split("\n")[-lines:]
    out = "\n".join(rows)[-TAIL_CHARS:]
    out = _OUTPUT_SECRET_RE.sub(lambda m: m.group(1) + m.group(2) + "***", out)
    out = _BEARER_RE.sub(lambda m: m.group(1) + " ***", out)
    return out.replace("```", "'" * 3)


# Custom answer buttons of a block (#2701): a line "buttons: Worked | Still slow | Skip" in the `wl block` text.
# The terminal bar of the dashboard shows them next to "Copy error" and "Done"; a tap sends the label and the
# end of the command's output as the reply. With no such line: the replies that the block asks for
# (expected_replies, "Reply 'done'"), else none.
BUTTONS_MAX = 6
BUTTON_CHARS = 40
_BUTTONS_RE = re.compile(r"^[ \t>*-]*buttons:[ \t]*(\S.*)$", re.I | re.M)


def block_buttons(reason: str) -> list[str]:
    """The answer buttons of a block: the labels of its "buttons:" line (at most BUTTONS_MAX, each at most
    BUTTON_CHARS characters), else expected_replies."""
    m = _BUTTONS_RE.search(reason or "")
    labels = [b.strip().strip("`'\"") for b in m.group(1).split("|")] if m else expected_replies(reason or "")
    out = []
    for label in labels:
        label = CONTROL_RE.sub("", label)[:BUTTON_CHARS].strip()
        if label and label not in out:
            out.append(label)
    return out[:BUTTONS_MAX]


def block_command(task, command: str) -> str | None:
    """The command of the latest block that is `command` (as passkey_form), or None."""
    want = passkey_form(command)
    return next((c for c in (passkey_form(x) for x in block_commands(block_reason(task))) if c == want), None)


def passkey_left(task, also_ran: str = "") -> tuple[list[str], list[str]]:
    """(commands, left) of a blocked task, as passkey_form: the commands of its block (block_commands; with none,
    the sudo command `also_ran` if the reason holds it) and those that did not run OK with passkey yet.
    The rule (#2696): the work item waits for the user until each command of its block ran OK."""
    reason = block_reason(task)
    commands = [passkey_form(c) for c in block_commands(reason)]
    if not commands and also_ran and also_ran in reason:
        commands = [also_ran]
    ran = passkey_ran(task) | ({also_ran} if also_ran else set())
    return commands, [c for c in commands if c not in ran]


_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9]")
_WHY_PREFIX_RE = re.compile(r"^(?:(?:(?:needs?|waits? for) (?:the )?(?:user|you)|action for you|for you|please|or|and|"
                            r"then|choose one)\b|[A-Z] \(recommended\))\s*[:,.-]?\s*", re.I)
_WHY_SUFFIX_RE = re.compile(r"\s*\b(?:and|or|then|on|in|run)$", re.I)
_WHY_EDGE = " \t\n:;,.-—–`'\""


def machine_named(text: str, machines, last: bool = True) -> str:
    """The machine of `machines` that a word of text names (the last one), or "". A word names a machine
    when it is its name, or the first part of it before a "-" (28palomas: 28palomas-rtx3090), or the
    machine is the first part of the word (acerhelios300-linux: acerhelios300); any case. last=False: the first."""
    names = sorted({m for m in machines if m and len(m) >= 4 and m != "local"}, key=len, reverse=True)
    found = ""
    for word in _NAME_RE.findall(text):
        w = word.lower()
        for name in names:
            n = name.lower()
            if w == n or (len(w) >= 4 and n.startswith(w + "-")) or w.startswith(n + "-"):
                found = name
                if not last:
                    return found
                break
    return found


def _why_text(text: str, machines=()) -> str:
    """A sentence without the command: no "Needs user:", no "on <machine>", no unmatched parenthesis."""
    text = " ".join(text.replace("`", "").split()).strip(_WHY_EDGE)
    text = re.sub(r"\b(?:on|in) ([\w.-]+)", lambda m: "" if machine_named(m.group(1), machines) else m.group(0), text)
    if text.count("(") != text.count(")"):
        text = text.replace("(", "").replace(")", "")
    text = " ".join(text.split()).strip(_WHY_EDGE)
    for _ in range(3):
        text = _WHY_SUFFIX_RE.sub("", _WHY_PREFIX_RE.sub("", text).strip(_WHY_EDGE)).strip(_WHY_EDGE)
    return text


def _short(text: str, limit: int = WHY_WORDS) -> str:
    words = text.split()
    text = " ".join(words[:limit]) + ("…" if len(words) > limit else "")
    return text[:1].upper() + text[1:]


def command_details(reason: str, title: str, machines) -> list[dict]:
    """block_commands() with, for each command, the machine named near it ("" if none) and why it must
    run: the rest of its sentence, else the sentence before it, else the work item title (≤ WHY_WORDS words)."""
    reason = reason or ""
    details = []
    for lead, start, end, command in _command_spans(reason):
        s, e = _sentence(reason, lead, end)
        near = machine_named(reason[s:start], machines)
        after = machine_named(reason[end:e], machines, last=False)
        if after and not near:
            near = after
        why = _why_text(reason[s:lead] + " " + reason[end:e], machines)
        if len(why.split()) < WHY_MIN and s > 0:
            why = _why_text(reason[_sentence(reason, s - 1, s - 1)[0]:s], machines)
        if len(why.split()) < WHY_MIN:
            why = title or why
        details.append({"command": command, "machine": near, "why": _short(why)})
    return details


# Files a work item may link to, by suffix: the dashboard opens these (read-only).
# Text types are sent as plain text, so no file runs scripts in the dashboard.
FILE_TYPES = {
    ".md": "text/plain", ".txt": "text/plain", ".log": "text/plain", ".csv": "text/plain",
    ".json": "text/plain", ".yaml": "text/plain", ".yml": "text/plain", ".html": "text/plain",
    ".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp", ".svg": "image/svg+xml", ".mp4": "video/mp4",
    ".webm": "video/webm", ".mov": "video/quicktime", ".mkv": "video/x-matroska",
}
# Names that may hold secrets: never opened.
_SECRET_RE = re.compile(r"(^|[._-])(env|token|secret|credential|password|private|key|stored_tokens)s?($|[._-])", re.I)
_WORKDIR_RE = re.compile(r"\bin (/\S+)")


def _workdirs(state: Worklog, machine: str, first: list[str]) -> list[Path]:
    """Folders to look for a relative path in: those of the given workers first, then
    of every other agent on this machine (from the "<cli> in <folder>" description)."""
    names = [n for n in first if n] + [n.split("/")[0] for n in first if n]
    ordered = [state.workers[n] for n in dict.fromkeys(names) if n in state.workers]
    ordered += [w for w in state.workers.values() if w.machine == machine]
    dirs: list[Path] = []
    for w in ordered:
        m = _WORKDIR_RE.search(w.desc or "")
        if m and w.machine in ("", machine) and Path(m.group(1)) not in dirs:
            dirs.append(Path(m.group(1)))
    return dirs


def _gdoc_url(path: Path) -> str | None:
    for registry in config.DASHBOARD_GDOC_REGISTRIES:
        try:
            entry = json.loads(registry.read_text()).get(str(path))
        except (OSError, ValueError):
            continue
        if entry and str(entry.get("url", "")).startswith("https://docs.google.com/"):
            return entry["url"]
    return None


def resolve_file(state: Worklog, machine: str, ref: str, task: int | None = None) -> tuple[Path | None, str | None]:
    """A file a work item names, as (path on this machine, Google Doc link of a
    published .md). (None, None) when it is not found or not allowed."""
    ref = ref.strip().strip("`'\"")
    if not ref or len(ref) > 500 or "\0" in ref:
        return None, None
    t = state.tasks.get(task) if task is not None else None
    raw = Path(ref).expanduser()
    tries = [raw] if raw.is_absolute() else [
        d / raw for d in _workdirs(state, machine, [t.owner, t.created_by] if t else [])]
    for candidate in tries:
        try:
            path = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if not path.is_file() or path.suffix.lower() not in FILE_TYPES or _SECRET_RE.search(path.name):
            continue
        root = next((r for r in config.DASHBOARD_FILE_ROOTS if path.is_relative_to(r.resolve())), None)
        if root is None or any(part.startswith(".") for part in path.relative_to(root.resolve()).parts):
            continue
        return path, (_gdoc_url(path) if path.suffix.lower() == ".md" else None)
    return None, None


def file_response(state: Worklog, machine: str, query) -> tuple[int, dict, object]:
    """The answer to GET file?path=..&task=N[&raw=1], as (status, headers, body), where body
    is a Path to send or a text. A published .md goes to its Google Doc unless raw=1."""
    try:
        task = int(query.get("task")) if query.get("task") else None
    except ValueError:
        task = None
    path, doc = resolve_file(state, machine, str(query.get("path", "")), task)
    if path is None:
        return 404, {"Content-Type": "text/plain; charset=utf-8"}, (
            f"Not found on {machine}, or not a file the dashboard may open: {query.get('path', '')}")
    if doc and not query.get("raw"):
        return 302, {"Location": doc}, ""
    mime = FILE_TYPES[path.suffix.lower()]
    return 200, {
        "Content-Type": mime + ("; charset=utf-8" if mime == "text/plain" else ""),
        "Content-Security-Policy": "sandbox", "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    }, path


def focus_agent(state: Worklog, task) -> str:
    """The top-level agent that "Talk to <agent> now" on this work item focuses: its owner, else
    the agent of its latest claim, check-in, done, block or release note, else its creator."""
    agent = ""
    if task.owner and not PERSON_RE.match(task.owner):
        agent = task.owner
    else:
        for _, by, note in reversed(task.notes):
            if by in state.workers and not PERSON_RE.match(by) and re.match(
                    r"\[(check-in|done|blocked|dropped|released)\]", note):
                agent = by
                break
        else:
            if task.created_by in state.workers and not PERSON_RE.match(task.created_by):
                agent = task.created_by
    return agent.split("/")[0]


def waiting(state: Worklog, task, now: float) -> str:
    """Why an open work item is not ready work for agents, short: "until 2026-12-17 UTC", "after #1216, #852"
    (only the unfinished ones), "for arnab" (a human owner), "passed" (every agent of its topic passed);
    parts joined with "; ". "" when it is ready, and for an item that is not open. The rule is
    Worklog.waits (also in the coordinators) and Worklog.passed_by_all."""
    if task.status != "open":
        return ""
    why = state.waits(task, now)
    parts = []
    if "until" in why:
        parts.append("until " + fmt_utc(why["until"]))
    if "after" in why:
        parts.append("after " + ", ".join(f"#{n}" for n in why["after"]))
    if "for" in why:
        parts.append("for " + why["for"])
    elif state.passed_by_all(task, config.WORKLOG_TOPIC_ALIASES):
        parts.append("passed")
    return "; ".join(parts)


def _coord_rows(path: Path) -> list[dict]:
    """The last ~7 days of metrics lines, parsed once per file change."""
    try:
        st = path.stat()
    except OSError:
        return []
    key = (str(path), st.st_mtime_ns, st.st_size)
    if _coord_cache.get("key") != key:
        with open(path, "rb") as f:
            f.seek(max(0, st.st_size - COORD_TAIL_BYTES))
            lines = f.read().splitlines()
        if st.st_size > COORD_TAIL_BYTES:
            lines = lines[1:]  # the first line may be cut
        rows = []
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and isinstance(row.get("t"), (int, float)):
                rows.append(row)
        _coord_cache.update(key=key, rows=rows)
    return _coord_cache["rows"]


def coordinator_metrics(now: float, path: Path | None = None) -> dict:
    """The dashboard card of the worklog coordinator: its last tick, and the open-item trend and the minutes with
    idle agents while ready work waited (24 h). {} when there is no metrics file."""
    rows = _coord_rows(COORD_METRICS if path is None else path)
    if not rows:
        return {}
    last = rows[-1]

    def open_at(ago: float):
        old = [r for r in rows if r["t"] <= now - ago]
        return old[-1].get("open") if old and now - ago - old[-1]["t"] < 3600 else None

    day = [r for r in rows if r["t"] > now - 86400]
    out = {k: last.get(k) for k in ("open", "ready", "ready_unassigned", "oldest_ready_min", "assigned_unacked",
                                     "busy_subagents", "agents_idle_with_ready", "stall_hours",
                                     "ttfa_median_min_24h", "ack_median_min")}
    out.update(at=last["t"], stale=now - last["t"] > COORD_STALE_S, open_24h_ago=open_at(86400),
               open_7d_ago=open_at(7 * 86400),
               idle_with_ready_min_24h=sum(1 for r in day if (r.get("agents_idle_with_ready") or 0) > 0),
               stall_hours_max_24h=max((r.get("stall_hours") or 0 for r in day), default=0))
    return out


def snapshot(state: Worklog, machine: str, now: float | None = None) -> dict:
    generated_at = time.time() if now is None else now
    threads: dict[int, list[dict]] = {}
    for message in state.messages:
        if message.task is not None:
            threads.setdefault(message.task, []).append({
                "id": message.id,
                "sender": message.sender,
                "to": message.to,
                "at": message.at,
                "text": message.text,
            })
    tasks = []
    for task in sorted(state.tasks.values(), key=lambda item: item.num):
        why = waiting(state, task, generated_at)
        tasks.append({
            "num": task.num,
            "title": task.title,
            "desc": task.desc,
            "topic": task.topic,
            "topic_path": state.topic_path(task.topic),
            "files": task.files,
            "prio": task.prio,
            "status": task.status,
            "owner": task.owner,
            "created_by": task.created_by,
            "created": task.created,
            "updated": task.updated,
            "checkin_at": task.checkin_at,
            "progress": task.progress,
            "result": task.result,
            "after": sorted(task.after),
            "until": task.until,
            # "Not before" (`wl defer`), short, while it holds: "2026-12-10 UTC"; "" when none.
            "deferred": fmt_utc(task.until) if task.deferred(generated_at)
            and task.status not in ("done", "dropped") else "",
            # An open item: why it is not ready work for agents ("" when it is ready). See waiting().
            "waiting": why,
            "notes": [_entry(note) for note in task.notes],
            "thread": threads.get(task.num, []),
            "focus_agent": focus_agent(state, task),
        })
    workers = [{
        "name": worker.name,
        "machine": worker.machine,
        "desc": worker.desc,
        "seen": worker.seen,
        "topics": sorted(worker.topics),
    } for worker in sorted(state.workers.values(), key=lambda item: item.name)]
    leases = [{
        "resource": lease.resource,
        "owner": lease.owner,
        "why": lease.why,
        "since": lease.since,
        "expires": lease.expires,
    } for lease in sorted(state.leases.values(), key=lambda item: item.resource)]
    return {
        "generated_at": generated_at,
        "machine": machine,
        "tasks": tasks,
        "todo": todo(state),
        "topics": {key: {"name": info["name"], "links": dict(info["links"]),
                         "notes": [_entry(note) for note in info["notes"]]}
                   for key, info in sorted(state.topics.items())},
        # The parent of each topic that has one (`wl topic-parent`): topic -> parent.
        "topic_parents": dict(sorted(state.topic_parents.items())),
        "workers": workers,
        "leases": leases,
        "history": [_entry(item) for item in state.history[-HISTORY_LIMIT:]],
        # A queued harness update on this machine (harness/update_queue.py), or "".
        "update": update_queue.status_line(update_queue.load()),
        # Agents in focus (harness/focus.py): agent -> {"task", "by", "since", "until"}.
        "focus": {agent: {k: f[k] for k in ("task", "by", "since", "until")}
                  for agent, f in sorted(state.focus.items()) if f["until"] > generated_at},
        # This machine's running turns: agent -> {"turn_since", "tool_since", "background"}.
        "activity": focus_mod.read_activity(),
        # The worklog coordinator's last tick and trend (coordinator_metrics), {} when it does not run here.
        "coordinator": coordinator_metrics(generated_at),
    }


def page() -> str:
    return _PAGE.replace("__TEXT_MAX__", str(TEXT_MAX)).replace("__COMMENT_RE__", COMMENT_PATTERN)


_PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, interactive-widget=resizes-content">
<title>Worklog dashboard</title>
<style>
:root {
  color-scheme: dark;
  --bg: #090d14;
  --panel: rgba(18, 25, 38, .88);
  --panel-strong: #151e2d;
  --line: #283449;
  --text: #edf3fc;
  --muted: #93a4bb;
  --accent: #70d7bd;
  --accent-strong: #a0f0dc;
  --blue: #83b8ff;
  --amber: #f4c876;
  --red: #ff9b9b;
  --radius: 14px;
}
* { box-sizing: border-box; }
[hidden] { display: none !important; }
body {
  margin: 0;
  min-width: 320px;
  background:
    radial-gradient(circle at 12% -10%, rgba(54, 108, 132, .22), transparent 34rem),
    radial-gradient(circle at 95% 0%, rgba(64, 75, 140, .16), transparent 30rem),
    var(--bg);
  color: var(--text);
  font: 14px/1.5 Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
}
button, input, select, textarea { font: inherit; font-weight: normal; }
button.stat { color: inherit; text-align: left; cursor: pointer; }
button, input[type="search"], select, textarea {
  border: 1px solid var(--line);
  border-radius: 9px;
  color: var(--text);
  background: #0e1623;
}
input[type="search"], select { width: 100%; padding: 10px 12px; }
input[type="search"]::placeholder, textarea::placeholder { color: #718299; }
button:focus-visible, input:focus-visible, select:focus-visible, textarea:focus-visible, summary:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 3px;
}
.shell { width: min(1440px, 100%); margin: 0 auto; padding: 30px clamp(16px, 3vw, 42px) 40px; }
.topbar { display: flex; align-items: flex-start; justify-content: space-between; gap: 24px; margin-bottom: 24px; }
.eyebrow { margin: 0 0 5px; color: var(--accent); font-size: 11px; letter-spacing: .16em; text-transform: uppercase; }
h1 { margin: 0; font-size: clamp(27px, 4vw, 38px); line-height: 1.15; letter-spacing: -.035em; }
.subtitle { margin: 8px 0 0; color: var(--muted); }
.live-meta { min-width: 210px; text-align: right; color: var(--muted); font-size: 12px; }
.live-dot { display: inline-block; width: 7px; height: 7px; margin-right: 7px; border-radius: 50%; background: var(--accent); box-shadow: 0 0 12px rgba(112, 215, 189, .6); }
.machine { margin-bottom: 6px; color: var(--text); overflow-wrap: anywhere; }
.usage-line { margin-top: 6px; }
.controls {
  margin: 18px 0;
  display: grid;
  grid-template-columns: minmax(220px, 1fr) auto;
  align-items: end;
  gap: 12px;
  padding: 16px;
  border: 1px solid var(--line);
  border-radius: var(--radius);
  background: var(--panel);
  box-shadow: 0 14px 40px rgba(0, 0, 0, .16);
}
.control-label { display: grid; gap: 6px; color: var(--muted); font-size: 12px; }
.new-toggle { margin-bottom: 10px; min-height: 41px; padding: 9px 17px; border-color: #3d7f73; background: #193b37; cursor: pointer; }
.new-toggle:hover { background: #225049; }
.term-toggle { margin-left: 8px; }
.terminal-box { margin: 14px 0 0; padding: 16px; border: 1px solid #3f6e91; border-radius: var(--radius); background: var(--panel); }
.terminal-box .section-head { margin-top: 0; }
.term-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-bottom: 10px; }
.term-bar select { width: auto; min-width: 12em; padding: 7px 9px; border: 1px solid var(--line); border-radius: 9px; color: var(--text); background: #0e1623; }
.term-frame { display: block; width: 100%; height: 70vh; min-height: 320px; border: 1px solid var(--line); border-radius: 9px; background: #2b2b2b; color-scheme: dark; }
.term-close { margin-left: auto; }
/* The key bar (#2648): keys that a phone keyboard does not have. A press does not take the focus from the terminal. */
.term-keys { display: flex; gap: 6px; margin-top: 6px; overflow-x: auto; scrollbar-width: none; }
.term-keys button { flex: 0 0 auto; min-width: 44px; min-height: 44px; padding: 0 10px; cursor: pointer; font-size: 15px;
  touch-action: manipulation; user-select: none; -webkit-user-select: none; }
.term-keys button[aria-pressed="true"] { border-color: var(--accent); background: var(--accent); color: #062019; }
.term-more { margin-top: 8px; color: var(--muted); font-size: 12px; }
.term-more summary { cursor: pointer; }
.term-help { margin: 6px 0; }
/* Full screen (#2657): the box fills the screen (the visible part above the phone keyboard); the key bar stays. */
.term-keys .term-tool { color: var(--muted); }
.term-keys .term-tool + button[data-key] { margin-left: 8px; }
.term-keys .term-tool[aria-pressed="true"], .term-keys .term-tool[aria-expanded="true"] { border-color: var(--accent); color: var(--text);
  background: #0e1623; }
.term-font { display: flex; align-items: center; gap: 6px; margin-top: 6px; }
.term-font button { min-width: 44px; min-height: 44px; padding: 0 10px; cursor: pointer; font-size: 15px; }
.term-font-size { min-width: 4.5em; text-align: center; color: var(--muted); }
.terminal-box.term-full { position: fixed; z-index: 1000; top: 0; left: 0; right: 0; height: 100vh; height: 100svh; margin: 0; padding: 6px;
  border: 0; border-radius: 0; background: var(--bg); display: flex; flex-direction: column; }
.term-full .term-frame { flex: 1 1 auto; height: auto; min-height: 0; }
.term-full .term-keys { flex: 0 0 auto; }
.term-full .term-more { display: none; }
html.term-full-on, html.term-full-on body { overflow: hidden; }
/* The small viewport height (the address bar shown, #2663): the script reads it; it does not change on a page scroll. */
.term-svh { position: fixed; top: 0; left: 0; width: 0; height: 100vh; height: 100svh; visibility: hidden; pointer-events: none; }
.auto { display: flex; align-items: center; gap: 8px; min-height: 41px; color: var(--muted); white-space: nowrap; cursor: pointer; font-size: 12px; }
.auto input { width: 16px; height: 16px; accent-color: var(--accent); }
.notice { margin: 14px 0 0; padding: 12px 15px; border: 1px solid #70454d; border-radius: 10px; background: rgba(93, 39, 47, .28); color: var(--red); }
.loading { color: var(--muted); }
.stats { display: grid; grid-template-columns: repeat(6, minmax(90px, 1fr)); gap: 10px; margin: 18px 0; }
.stat { padding: 13px 15px; border: 1px solid var(--line); border-radius: 11px; background: rgba(18, 25, 38, .68); }
.stat-value { display: block; font-size: 24px; line-height: 1.15; }
.stat:hover { border-color: #4b5b75; }
.stat.status-chip[aria-pressed="false"] { opacity: .45; border-style: dashed; }
.stat.status-chip[aria-pressed="true"] { border-color: var(--accent); background: rgba(47, 119, 98, .16); }
.stat-sub { display: block; margin-top: 3px; color: var(--muted); font-size: 11px; }
.coord { display: flex; flex-wrap: wrap; gap: 6px 18px; align-items: baseline; margin: -6px 0 18px; padding: 9px 15px; border: 1px solid var(--line); border-radius: 11px; background: rgba(18, 25, 38, .5); color: var(--muted); font-size: 12px; }
.coord .coord-value { color: var(--text); }
.coord .coord-bad .coord-value { color: var(--red); }
.coord .coord-title { text-transform: uppercase; letter-spacing: .06em; font-size: 11px; }
.stat-label { display: block; margin-top: 5px; color: var(--muted); font-size: 11px; letter-spacing: .06em; text-transform: uppercase; }
.todo { margin: 18px 0; padding: 16px; border: 1px solid #3c7d6e; border-radius: var(--radius); background: rgba(22, 48, 44, .45); }
.todo .section-head { margin: 0; }
.todo[open] > .section-head { margin: 0 0 12px; }
summary.panel-summary { justify-content: flex-start; cursor: pointer; list-style: none; }
.panel-summary::-webkit-details-marker { display: none; }
.panel-summary > .disclosure { flex: none; align-self: center; }
.panel-summary > .section-count { margin-left: auto; }
.bulk { display: flex; gap: 6px; }
.bulk-button { padding: 3px 10px; cursor: pointer; font-size: 11px; }
.bulk-button:hover { background: #172234; }
.todo-groups { display: flex; gap: 12px; align-items: flex-start; }
.todo-col { display: flex; flex: 1 1 0; flex-direction: column; gap: 12px; min-width: 0; }
.todo-group { border: 1px solid var(--line); border-radius: 11px; background: rgba(14, 22, 35, .85); }
.todo-group > summary { display: flex; align-items: center; gap: 8px; padding: 10px 13px; cursor: pointer; list-style: none; font-weight: 720; }
.todo-group > summary::-webkit-details-marker { display: none; }
.todo-group > summary .topic-total { margin-left: auto; }
.todo-items { margin: 0; padding: 0 13px 10px; list-style: none; }
.todo-item { padding: 8px 0; border-top: 1px solid rgba(40, 52, 73, .7); }
.todo-item a { color: var(--blue); text-decoration: none; font-variant-numeric: tabular-nums; }
.todo-item a:hover { text-decoration: underline; }
.todo-action { overflow-wrap: anywhere; }
.todo-topic { display: inline-block; padding: 0 7px; border: 1px solid #3f6e91; border-radius: 999px; color: var(--blue); font-size: 11px; vertical-align: 1px; }
.todo-meta { color: var(--muted); font-size: 11px; overflow-wrap: anywhere; }
.topic-link { flex: none; padding: 2px 9px; border: 1px solid #3f6e91; border-radius: 999px; color: var(--blue); font-size: 12px; text-decoration: none; }
.topic-link:hover { background: rgba(52, 105, 145, .2); }
.topic-details { margin: 0 4px 12px; padding: 4px 10px 8px; border: 1px dashed #334158; border-radius: 10px; }
.topic-links { margin: 6px 0; padding-left: 18px; }
.topic-links a { color: var(--blue); }
.link-remove { padding: 1px 7px; cursor: pointer; font-size: 11px; }
.topic-link-form { display: grid; grid-template-columns: minmax(120px, 1fr) minmax(160px, 2fr) auto; gap: 8px; margin: 8px 0; }
.topic-link-form input { padding: 8px 10px; border: 1px solid var(--line); border-radius: 9px; color: var(--text); background: #0e1623; }
.todo-answer { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; margin-top: 6px; }
.quick-answer { padding: 5px 12px; }
.live-status.on { color: var(--accent-strong); }
.live-status.off { color: var(--amber); }
.draft-saved { min-height: 14px; color: var(--muted); font-size: 11px; }
.todo-answered { margin-top: 6px; padding: 6px 9px; border-left: 2px solid var(--accent); border-radius: 0 7px 7px 0; background: rgba(47, 119, 98, .12); font-size: 12px; overflow-wrap: anywhere; }
.todo-ack { margin-top: 3px; color: var(--accent-strong); }
.todo-wait { margin-top: 3px; color: var(--muted); }
.doc-link { color: var(--blue); text-decoration: underline; text-underline-offset: 2px; overflow-wrap: anywhere; }
.doc-link:hover { color: #b3d4ff; }
.copy-block { display: flex; flex-wrap: wrap; gap: 6px; align-items: flex-start; margin: 6px 0; }
.copy-block code { flex: 1 1 20em; min-width: 0; padding: 7px 9px; border: 1px solid var(--line); border-radius: 7px; background: #0a111b; font-size: 12px; white-space: pre-wrap; overflow-wrap: anywhere; }
.rich-text { margin: 0 0 4px; overflow-wrap: anywhere; white-space: pre-wrap; }
.inline-code { padding: 1px 5px; border-radius: 5px; background: #0a111b; font-size: .92em; cursor: copy; }
.section-hint { margin: 0 0 6px; color: var(--muted); font-size: 11px; font-style: italic; }
.entry-kind { display: inline-block; margin-right: 4px; padding: 0 6px; border-radius: 999px; font-size: 10px; letter-spacing: .04em; text-transform: uppercase; }
.entry-kind.log { border: 1px solid #44516a; color: #bac7da; }
.entry-kind.message { border: 1px solid #3d7f73; color: var(--accent-strong); }
.note-meta { margin-bottom: 4px; }
.copy { flex: none; padding: 4px 9px; cursor: pointer; font-size: 11px; }
.copy-block .run-host { flex: none; max-width: 11em; padding: 3px 5px; border: 1px solid var(--line); border-radius: 7px; color: var(--text); background: #0e1623; font-size: 11px; }
.copy.run { border-color: #3f6e91; }
.copy.done-reply { border-color: #3f8a5e; }
/* Done and Reply of a block command (#2701) */
.copy.cmd-done { border-color: #3f8a5e; }
.copy.cmd-reply { border-color: #3d7f73; }
.cmd-reply-form { display: flex; flex-wrap: wrap; gap: 6px; margin: 0 0 8px; }
.cmd-reply-form textarea { flex: 1 1 16em; min-height: 54px; padding: 6px 8px; resize: vertical; }
.cmd-status { flex-basis: 100%; }
/* The terminal bar (#2701): the answers to the command typed last, below the terminal. */
.term-answer { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 6px; padding: 6px 8px;
  border: 1px solid #3f6e91; border-radius: 7px; background: #0e1623; }
.term-answer-what { flex: 1 1 100%; min-width: 0; font-size: 12px; overflow-wrap: anywhere; }
.term-answer-what code { padding: 1px 5px; border-radius: 5px; background: #0a111b; }
.term-answer button { flex: 0 0 auto; min-height: 36px; padding: 0 10px; cursor: pointer; font-size: 13px; }
.term-answer .term-answer-close { margin-left: auto; color: var(--muted); }
.term-full .term-answer { flex: 0 0 auto; }
/* Passkey approval (#2649) */
.copy.passkey { border-color: #8a6d3f; }
.passkey-box { margin-top: 8px; }
.passkey-box summary { cursor: pointer; }
.passkey-keys { margin: 6px 0; padding-left: 18px; }
.passkey-dialog { width: min(760px, 96vw); max-height: 92vh; padding: 14px; border: 1px solid var(--line); border-radius: var(--radius); color: var(--text); background: var(--panel-strong); }
.passkey-dialog::backdrop { background: rgba(0, 0, 0, .6); }
.passkey-dialog h2 { margin: 0 0 8px; font-size: 16px; }
.passkey-dialog .passkey-host { color: var(--amber); }
.passkey-dialog pre { max-height: 40vh; margin: 6px 0; padding: 8px; overflow: auto; border: 1px solid var(--line); border-radius: 7px; background: #0a111b; font-size: 12px; white-space: pre-wrap; overflow-wrap: anywhere; }
.passkey-dialog .passkey-warn { color: var(--amber); font-size: 12px; }
.passkey-dialog .passkey-meta { color: var(--muted); font-size: 11px; overflow-wrap: anywhere; }
.passkey-buttons { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
.passkey-form label { display: block; margin: 6px 0; color: var(--muted); font-size: 12px; }
.passkey-form textarea, .passkey-form input[type=text] { box-sizing: border-box; width: 100%; padding: 6px; border: 1px solid var(--line); border-radius: 7px; color: var(--text); background: #0a111b; font: 13px ui-monospace, monospace; }
.passkey-form input.passkey-num { width: 8em; }
.passkey-hosts { display: flex; flex-wrap: wrap; gap: 4px 14px; margin: 4px 0; }
.passkey-hosts label { display: inline-flex; gap: 4px; align-items: center; margin: 0; color: var(--text); font-size: 13px; }
.passkey-row { margin: 8px 0; padding: 6px 8px; border: 1px solid var(--line); border-radius: 7px; }
.passkey-row.refused { border-color: var(--red); }
.passkey-inline { flex: 1 1 100%; min-width: 0; font-size: 12px; }
.passkey-inline-status { margin: 2px 0; }
.passkey-inline.success .passkey-inline-status { color: var(--accent); }
.passkey-inline.error .passkey-inline-status { color: var(--red); }
.passkey-inline .passkey-meta { color: var(--muted); font-size: 11px; overflow-wrap: anywhere; }
.passkey-inline .passkey-warn { color: var(--amber); }
.passkey-root-warn { flex: 1 1 100%; min-width: 0; color: var(--amber); font-size: 12px; }
.passkey-inline pre { max-height: 30vh; margin: 4px 0; padding: 6px; overflow: auto; border: 1px solid var(--line); border-radius: 7px; background: #0a111b; white-space: pre-wrap; overflow-wrap: anywhere; }
.passkey-out.error pre { border-color: var(--red); color: var(--red); }
.passkey-inline summary { cursor: pointer; color: var(--muted); }
.passkey-other { margin-top: 2px; padding: 1px 6px; border: 1px solid var(--line); border-radius: 6px; color: var(--muted); background: none; font-size: 11px; }
.passkey-pick { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; margin: 4px 0; }
.passkey-pick .passkey-cwd { max-width: 100%; padding: 3px 5px; border: 1px solid var(--line); border-radius: 7px; color: var(--text); background: #0a111b; font: 12px ui-monospace, monospace; }
.term-passkey { margin: 6px 0; }
.passkey-toast { position: fixed; right: 12px; bottom: 12px; z-index: 50; display: flex; flex-wrap: wrap; gap: 8px; align-items: center; max-width: min(560px, 94vw); padding: 8px 12px; border: 1px solid var(--accent); border-radius: var(--radius); color: var(--text); background: var(--panel-strong); font-size: 13px; }
.passkey-toast.error { border-color: var(--red); }
.passkey-toast.error #passkey-toast-text { color: var(--red); }
.term-backlog { margin: 0 0 10px; }
.term-backlog-head { color: var(--muted); font-size: 12px; margin-bottom: 4px; }
.term-backlog-list { margin: 0; padding: 0; list-style: none; }
.term-backlog-item { padding: 6px 0; border-top: 1px solid var(--line); }
.term-backlog-why { font-size: 13px; overflow-wrap: anywhere; }
.term-backlog-other { color: var(--muted); font-size: 12px; margin-top: 4px; }
.preview { margin: 18px 0; scroll-margin-top: 12px; padding: 16px; border: 1px solid #3f6e91; border-radius: var(--radius); background: rgba(20, 34, 54, .7); box-shadow: 0 14px 40px rgba(0, 0, 0, .16); }
.todo .preview { margin: 12px 0 0; }
.preview-head { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 12px; margin: 0 0 10px; }
.preview-head h2 { margin-right: auto; }
.preview-buttons { display: flex; flex-wrap: wrap; gap: 6px; }
.preview-button { padding: 5px 12px; cursor: pointer; font-size: 12px; }
.preview-button:hover { background: #172234; }
.preview-button:disabled { cursor: not-allowed; opacity: .5; }
.preview-meta { margin: 0 0 10px; color: var(--muted); font-size: 12px; overflow-wrap: anywhere; }
.preview .task { border-color: var(--line); }
.preview .task > summary { cursor: default; }
.preview-here { padding: 9px 14px; border: 1px dashed #3f6e91; border-radius: 10px; color: var(--muted); font-size: 12px; }
.preview-here + .task, .task + .preview-here { margin-top: 8px; }
.preview-here a { color: var(--blue); }
.task.flash { border-color: var(--accent); box-shadow: 0 0 0 2px rgba(112, 215, 189, .35); }
.content { display: grid; grid-template-columns: minmax(0, 1fr) 330px; align-items: start; gap: 18px; }
main > .controls { margin-top: 0; }
.section-head { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; margin: 8px 2px 12px; }
h2 { margin: 0; font-size: 17px; letter-spacing: -.01em; }
.section-count { color: var(--muted); font-size: 12px; }
.topic { margin-bottom: 12px; border: 1px solid var(--line); border-radius: var(--radius); background: var(--panel); overflow: hidden; }
.topic > summary { display: flex; align-items: center; gap: 10px; padding: 14px 17px; cursor: pointer; list-style: none; background: rgba(26, 36, 53, .75); }
.topic > summary::-webkit-details-marker, .task > summary::-webkit-details-marker { display: none; }
.disclosure { width: 14px; color: var(--muted); transition: transform .15s ease; }
details[open] > summary > .disclosure { transform: rotate(90deg); }
.topic-name { flex: 1; min-width: 0; overflow-wrap: anywhere; }
.topic-total { color: var(--muted); font-size: 12px; }
.topic-tasks { padding: 10px; }
.topic.subtopic { margin: 10px 0 0; border-radius: 10px; background: rgba(17, 26, 40, .9); }
.topic.subtopic > summary { padding: 10px 13px; background: rgba(30, 42, 61, .6); }
.topic.subtopic .topic-name { }
.task { border: 1px solid transparent; border-radius: 10px; background: #101824; }
.task + .task { margin-top: 8px; }
.task[open] { border-color: var(--line); }
.task > summary { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 9px 14px; padding: 13px 14px; cursor: pointer; list-style: none; }
.task-heading { display: flex; align-items: center; gap: 9px; min-width: 0; }
.task-title { min-width: 0; overflow-wrap: anywhere; }
.task-number { color: var(--blue); font-variant-numeric: tabular-nums; }
.status { flex: none; padding: 2px 7px; border: 1px solid #44516a; border-radius: 999px; color: #bac7da; font-size: 10px; letter-spacing: .06em; text-transform: uppercase; }
.status.open { border-color: #3f6e91; color: var(--blue); background: rgba(52, 105, 145, .12); }
.status.claimed { border-color: #3c7d6e; color: var(--accent-strong); background: rgba(47, 119, 98, .13); }
.status.blocked { border-color: #865a45; color: var(--amber); background: rgba(133, 82, 46, .12); }
.status.done { border-color: #426451; color: #9bc7a8; background: rgba(58, 105, 72, .12); }
.status.dropped { color: #8895a8; }
.priority { color: var(--muted); font-size: 12px; white-space: nowrap; }
.deferred { color: var(--amber); font-size: 12px; white-space: nowrap; }
.waiting { color: var(--amber); font-size: 12px; overflow-wrap: anywhere; }
.ready { color: var(--accent-strong); font-size: 12px; white-space: nowrap; }
.latest { grid-column: 1 / -1; margin: 0; color: var(--muted); font-size: 12px; overflow-wrap: anywhere; white-space: pre-wrap; }
.task-body { padding: 2px 16px 16px; border-top: 1px solid rgba(40, 52, 73, .65); }
.task-body h3, .side-section h3 { margin: 16px 0 7px; color: var(--muted); font-size: 11px; letter-spacing: .09em; text-transform: uppercase; }
.description { margin: 0; color: #d5dfec; overflow-wrap: anywhere; white-space: pre-wrap; }
.section { margin-top: 12px; }
.section > summary { display: flex; align-items: center; gap: 7px; padding: 4px 0; cursor: pointer; list-style: none; color: var(--muted); font-size: 11px; font-weight: 700; letter-spacing: .09em; text-transform: uppercase; }
.section > summary::-webkit-details-marker { display: none; }
.section > summary .disclosure { width: 10px; font-size: 9px; }
.section > .fields { margin-top: 8px; }
.notes .thread-message { padding: 10px 12px; margin: 6px 0; border-top: 0; }
.fields { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px 18px; margin: 16px 0 0; }
.field { min-width: 0; padding: 9px 11px; border-radius: 8px; background: rgba(8, 13, 21, .38); }
.field.wide { grid-column: 1 / -1; }
.field-label { display: block; margin-bottom: 3px; color: var(--muted); font-size: 10px; letter-spacing: .06em; text-transform: uppercase; }
.field-value { display: block; overflow-wrap: anywhere; white-space: pre-wrap; }
.notes { margin: 0; padding: 0; list-style: none; }
.note { padding: 10px 0; border-top: 1px solid rgba(40, 52, 73, .65); }
.note-text { margin: 0 0 4px; overflow-wrap: anywhere; white-space: pre-wrap; }
.note-meta { color: var(--muted); font-size: 11px; }
.thread-message { padding: 10px 12px; border-left: 2px solid #3d7f73; border-radius: 0 8px 8px 0; background: rgba(8, 13, 21, .38); }
.thread-message + .thread-message { margin-top: 8px; }
.thread-message p { margin: 0 0 5px; overflow-wrap: anywhere; white-space: pre-wrap; }
.reply-form { display: grid; gap: 9px; margin-top: 12px; }
.reply-form textarea { width: 100%; min-height: 84px; padding: 10px 12px; resize: vertical; }
.reply-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; }
.reply-submit { padding: 8px 14px; border-color: #3d7f73; background: #193b37; cursor: pointer; }
.drop-task { margin-left: auto; padding: 8px 14px; border-color: #70454d; background: rgba(93, 39, 47, .35); color: var(--red); cursor: pointer; }
.drop-task:hover { background: rgba(120, 45, 55, .5); }
.drop-task:disabled { cursor: not-allowed; opacity: .6; }
.reply-submit:disabled, .reply-form textarea:disabled { cursor: not-allowed; opacity: .6; }
.reply-status { margin: 0; color: var(--muted); font-size: 12px; overflow-wrap: anywhere; }
.reply-status.error { color: var(--red); }
.reply-status.success { color: var(--accent-strong); }
.new-item { margin: 14px 0 0; padding: 16px; border: 1px solid #3f6e91; border-radius: var(--radius); background: var(--panel); }
.new-item .section-head { margin-top: 0; }
.new-cancel { padding: 8px 14px; cursor: pointer; }
.new-item-row { display: grid; grid-template-columns: minmax(160px, 2fr) minmax(120px, 1fr); gap: 12px; }
.new-item input { width: 100%; padding: 9px 11px; border: 1px solid var(--line); border-radius: 9px; color: var(--text); background: #0e1623; }
.new-item input:disabled, .new-item select:disabled { cursor: not-allowed; opacity: .6; }
.aside { display: grid; gap: 14px; }
/* Charts over time (data: <token>/history, harness/dashboard_history.py). Series colors: the
   dataviz reference palette, dark steps, slots 1-3 in fixed order; validated against the panel
   surface #121926 (scripts/validate_palette.js --mode dark: all checks pass). */
.trends {
  --series-1: #338ced;
  --series-2: #e76624;
  --series-3: #00a888;
  --grid: #222d3f;
  margin: 18px 0; padding: 16px; border: 1px solid var(--line); border-radius: var(--radius); background: var(--panel);
}
.trends .section-head { margin: 0; }
.trends[open] > .section-head { margin: 0 0 12px; }
.window-toggle { display: flex; gap: 6px; margin-left: auto; }
.window-toggle button { padding: 3px 10px; cursor: pointer; font-size: 11px; }
.window-toggle button[aria-pressed="true"] { border-color: var(--accent); background: rgba(47, 119, 98, .22); }
.chart-row { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; }
.chart { position: relative; min-width: 0; margin: 0; padding: 12px 12px 8px; border: 1px solid var(--line); border-radius: 11px; background: rgba(14, 22, 35, .55); }
.chart h3 { margin: 0 0 6px; font-size: 13px; }
.chart-summary { margin: 0 0 6px; color: var(--text); font-size: 13px; }
.chart-legend { display: flex; flex-wrap: wrap; gap: 4px 14px; margin: 0 0 6px; color: var(--muted); font-size: 12px; }
.chart-legend .key { display: inline-flex; align-items: center; gap: 6px; }
.chart-legend .swatch { display: inline-block; width: 14px; height: 0; border-top: 2px solid currentColor; border-radius: 1px; }
.chart-legend .total .swatch { border-top-style: dotted; }
.chart-legend .val { color: var(--text); }
.chart svg { display: block; width: 100%; height: 190px; overflow: visible; }
.chart svg:focus-visible { outline: 2px solid var(--accent); outline-offset: 3px; }
.chart svg text { fill: var(--muted); font-size: 10px; }
.chart svg text.end-label { fill: var(--text); font-size: 11px; }
.chart-tip { position: absolute; z-index: 2; min-width: 120px; padding: 7px 9px; border: 1px solid var(--line); border-radius: 8px; background: var(--panel-strong); box-shadow: 0 8px 24px rgba(0, 0, 0, .35); font-size: 12px; pointer-events: none; }
.chart-tip .tip-time { margin-bottom: 3px; color: var(--muted); font-size: 11px; }
.chart-tip .tip-row { display: flex; align-items: center; gap: 6px; }
.chart-tip .tip-row .val { min-width: 1.6em; color: var(--text); text-align: right; }
.chart-tip .swatch { display: inline-block; width: 10px; border-top: 2px solid currentColor; }
.chart-table { margin-top: 4px; color: var(--muted); font-size: 11px; }
.chart-table summary { cursor: pointer; }
.chart-table table { width: 100%; margin-top: 6px; border-collapse: collapse; }
.chart-table th, .chart-table td { padding: 2px 6px; border-top: 1px solid var(--line); text-align: right; font-weight: normal; }
.chart-table th:first-child, .chart-table td:first-child { text-align: left; }
.chart .empty { margin: 8px 0; padding: 30px 8px; }
.side-section { padding: 16px; border: 1px solid var(--line); border-radius: var(--radius); background: var(--panel); }
.side-section .section-head { margin: 0; }
.side-section[open] > .section-head { margin: 0 0 11px; }
.worker, .lease, .history-item { padding: 11px 0; border-top: 1px solid var(--line); }
.worker:first-child, .lease:first-child, .history-item:first-child { border-top: 0; padding-top: 2px; }
.worker-name, .lease-name { overflow-wrap: anywhere; }
.agent-row { padding: 6px 0; border-top: 1px solid var(--line); }
.agent-sub { padding-left: 16px; }
.agent-state { display: inline-block; min-width: 5.5em; padding: 0 6px; border-radius: 5px; font-size: 11px; text-align: center; }
.agent-working { background: #12392f; color: var(--accent-strong); }
.agent-idle { background: #3a2f17; color: var(--amber); }
.agent-stopped { background: #202c3f; color: var(--muted); }
.worker-desc, .lease-why, .history-text { margin: 4px 0; color: #c6d2e1; overflow-wrap: anywhere; white-space: pre-wrap; }
.item-meta { color: var(--muted); font-size: 11px; overflow-wrap: anywhere; }
.tags { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 7px; }
.tag { padding: 2px 6px; border-radius: 5px; background: #202c3f; color: #b8c7da; font-size: 10px; }
.empty { margin: 12px 0; padding: 22px 16px; border: 1px dashed #334158; border-radius: 10px; color: var(--muted); text-align: center; }
.side-section .empty { padding: 14px 8px; border: 0; }
footer { margin-top: 22px; color: #718299; font-size: 11px; text-align: center; }
@media (max-width: 1050px) {
  .auto { grid-column: 1 / -1; min-height: auto; }
  .content { grid-template-columns: minmax(0, 1fr) 280px; }
  .stats { grid-template-columns: repeat(3, 1fr); }
}
@media (max-width: 780px) {
  .chart-row { grid-template-columns: 1fr; }
  .shell { padding-top: 20px; }
  .topbar { display: block; }
  .live-meta { margin-top: 14px; text-align: left; }
  .content { grid-template-columns: 1fr; }
  .aside { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .side-section:last-child { grid-column: 1 / -1; }
}
@media (max-width: 560px) {
  .controls { grid-template-columns: 1fr; padding: 13px; }
  .auto { grid-column: 1 / -1; }
  .stats { grid-template-columns: repeat(2, 1fr); }
  .aside { grid-template-columns: 1fr; }
  .side-section:last-child { grid-column: auto; }
  .task-heading { flex-wrap: wrap; }
  /* A command takes the full width; its buttons (host, Copy to terminal, Reply 'X done') go on a row below it (#1590). */
  .copy-block code { flex-basis: 100%; }
  .fields { grid-template-columns: 1fr; }
  /* The terminal takes most of the screen height; the key bar stays on screen below it (#2648). The script sets the
     height from the visible viewport (above the phone keyboard, #2657); this is the height before the script runs. */
  .terminal-box { padding: 8px; }
  .term-bar { margin-bottom: 6px; }
  .term-bar select { min-width: 0; max-width: 40vw; }
  .term-frame { height: calc(100vh - 140px); height: calc(100svh - 140px); min-height: 200px; }
  .field.wide { grid-column: auto; }
}
</style>
</head>
<body>
<div class="shell">
<header class="topbar">
  <div>
    <p class="eyebrow">Operations · live view</p>
    <h1>Worklog dashboard</h1>
    <p class="subtitle">Work items, owners, leases and recent activity across projects.</p>
  </div>
  <div class="live-meta">
    <button id="new-item-toggle" class="new-toggle" type="button" aria-expanded="false" aria-controls="new-item">New work item</button><button id="terminal-toggle" class="new-toggle term-toggle" type="button" aria-expanded="false" aria-controls="terminal-box" hidden>Terminal</button>
    <div class="machine"><span class="live-dot"></span><span id="machine">Machine: —</span></div>
    <div id="generated">Waiting for state</div>
    <div id="usage-line" class="usage-line"></div>
  </div>
</header>
<section id="new-item" class="new-item" aria-label="New work item" hidden>
  <form id="new-item-form" class="reply-form" novalidate>
    <div class="section-head"><h2>New work item</h2><span class="section-count">Give it a topic. An idle agent of that topic takes it.</span></div>
    <label class="control-label">Title
      <input id="new-title" type="text" maxlength="200" required autocomplete="off" placeholder="What must be done">
    </label>
    <label class="control-label">Description (optional)
      <textarea id="new-desc" maxlength="__TEXT_MAX__" placeholder="Details, links, what done looks like…"></textarea>
    </label>
    <div class="new-item-row">
      <label class="control-label">Topic
        <input id="new-topic" type="text" list="new-topic-list" maxlength="60" required autocomplete="off" placeholder="Pick or type a topic (e.g. placeframe/app)">
      </label>
      <label class="control-label">Priority
        <select id="new-prio"><option value="1">1 · high</option><option value="2" selected>2 · normal</option><option value="3">3 · low</option></select>
      </label>
    </div>
    <datalist id="new-topic-list"></datalist>
    <div id="new-actions" class="reply-actions">
      <button id="new-submit" class="reply-submit" type="submit">Create</button>
      <button id="new-cancel" class="new-cancel" type="button">Cancel</button>
    </div>
    <p id="new-status" class="reply-status" role="status"></p>
  </form>
</section>
<section id="terminal-box" class="terminal-box" aria-label="Terminal" hidden>
  <div class="term-bar">
    <select id="term-host" aria-label="Host" title="The terminal shows this machine"></select>
    <button id="term-close" class="new-cancel term-close" type="button" title="Close the terminal" aria-label="Close the terminal">✕</button>
  </div>
  <p id="term-status" class="reply-status" role="status"></p>
  <iframe id="term-frame" class="term-frame" title="Terminal"></iframe>
  <div id="term-answer" class="term-answer" role="group" aria-label="Answer the command" hidden></div>
  <div id="term-passkey" class="term-passkey" role="status" aria-label="Passkey run" hidden></div>
  <div id="term-svh" class="term-svh" aria-hidden="true"></div>
  <div id="term-font" class="term-font" role="group" aria-label="Font size" hidden>
    <button id="term-font-down" class="new-cancel" type="button" title="Smaller text" aria-label="Smaller text">A−</button>
    <span id="term-font-size" class="term-font-size"></span>
    <button id="term-font-up" class="new-cancel" type="button" title="Larger text" aria-label="Larger text">A+</button>
    <button id="term-font-reset" class="new-cancel" type="button" title="Normal text size">Reset</button>
  </div>
  <div id="term-keys" class="term-keys" role="toolbar" aria-label="Keys for the terminal">
    <button id="term-full" class="term-tool" type="button" aria-pressed="false" title="Full screen (the key bar stays)" aria-label="Full screen">⛶</button>
    <button id="term-font-toggle" class="term-tool" type="button" aria-expanded="false" aria-controls="term-font" title="Font size">Aa</button>
    <button type="button" data-key="ctrl" aria-pressed="false" title="Ctrl: applies to the next key, then turns off">Ctrl</button>
    <button type="button" data-key="esc">Esc</button>
    <button type="button" data-key="tab">Tab</button>
    <button type="button" data-key="up" aria-label="Up">↑</button>
    <button type="button" data-key="down" aria-label="Down">↓</button>
    <button type="button" data-key="left" aria-label="Left">←</button>
    <button type="button" data-key="right" aria-label="Right">→</button>
    <button type="button" data-key="ctrl-c" title="Ctrl+C">^C</button>
    <button type="button" data-key="ctrl-x" title="Ctrl+X">^X</button>
    <button type="button" data-key="ctrl-o" title="Ctrl+O">^O</button>
  </div>
  <details id="term-more" class="term-more">
    <summary>More<span id="term-more-count"></span></summary>
    <p class="term-help">A shell on this machine (tmux session "web"). A page reload keeps the sessions.
      The key bar types into the terminal. Ctrl applies to the next key that you type, then turns off.</p>
    <div class="term-bar">
      <button id="term-reply" class="new-cancel" type="button" hidden title="Put the terminal text (the selection, or the screen and its scrollback) into the reply box of the work item of your last command. It does not send: check the reply, then send it."></button>
      <a href="terminal/?disableResizeOverlay=true" target="_blank" rel="noopener" title="The terminal on a full page">Full page ↗</a>
    </div>
    <div id="term-backlog" class="term-backlog" aria-label="Commands to run on this host"></div>
    <details id="passkey-box" class="passkey-box">
      <summary>Passkey</summary>
      <p class="term-help">Run a sudo command as root with your passkey: the button "Approve with passkey" next to a
        sudo command (one tap, then your fingerprint: it runs on the host of the block and the output shows in
        the row; "Other hosts…" there picks others), or "Run as root" here. Pick one host or several: one passkey approval runs it on all of them.
        A root service on each machine checks the passkey and runs the command. Enroll a passkey once here, then
        confirm it with one sudo command on each machine.</p>
      <div id="passkey-info"></div>
      <div class="term-bar"><button id="passkey-run" class="new-cancel" type="button">Run as root…</button>
        <button id="passkey-enroll" class="new-cancel" type="button">Enroll a passkey</button></div>
      <p id="passkey-status" class="reply-status" role="status"></p>
      <div id="passkey-next"></div>
    </details>
  </details>
</section>
<dialog id="passkey-dialog" class="passkey-dialog" aria-labelledby="passkey-title">
  <h2 id="passkey-title">Run as root with a passkey</h2>
  <div id="passkey-form" class="passkey-form">
    <label>Command (it starts with sudo; a line with &amp;&amp;, | or ; runs as one root command)
      <textarea id="passkey-command" rows="2" spellcheck="false" autocapitalize="off"></textarea></label>
    <div class="passkey-meta">Hosts (one passkey approval runs it on each):</div>
    <div id="passkey-hosts" class="passkey-hosts"></div>
    <label>Working folder, for a relative script path (empty: the repo of the work item, if known)
      <input id="passkey-cwd" type="text" list="passkey-cwd-list" spellcheck="false" autocapitalize="off"></label>
    <datalist id="passkey-cwd-list"></datalist>
    <label>Work item (optional: each result goes there as a note)
      <input id="passkey-num" class="passkey-num" type="text" inputmode="numeric"></label>
  </div>
  <div id="passkey-body"></div>
  <p id="passkey-dialog-status" class="reply-status" role="status"></p>
  <div id="passkey-results"></div>
  <div class="passkey-buttons">
    <button id="passkey-review" class="reply-submit" type="button">Review</button>
    <button id="passkey-approve" class="reply-submit" type="button" hidden>Approve with passkey</button>
    <button id="passkey-edit" class="new-cancel" type="button" hidden title="Pick other hosts, or change the command or the working folder">Other hosts…</button>
    <button id="passkey-cancel" class="new-cancel" type="button">Close</button>
  </div>
</dialog>
<div id="passkey-toast" class="passkey-toast" role="status" hidden>
  <span id="passkey-toast-text"></span>
  <button id="passkey-toast-show" class="new-cancel" type="button">Show output</button>
  <button id="passkey-toast-close" class="new-cancel" type="button" aria-label="Close">✕</button>
</div>
<details id="todo" class="todo" aria-label="Work items for you" hidden>
  <summary class="section-head panel-summary"><span class="disclosure">▶</span><h2>Work items for you</h2><span id="todo-count" class="section-count"></span></summary>
  <div id="todo-groups" class="todo-groups"></div>
  <section id="preview" class="preview" aria-label="Work item preview" hidden>
    <div class="preview-head">
      <h2 id="preview-title">Preview</h2>
      <span id="preview-count" class="section-count"></span>
      <span class="preview-buttons">
        <button id="preview-next" class="preview-button" type="button">Next waiting ▶</button>
        <button id="preview-list" class="preview-button" type="button" title="Close the preview and show this work item in the topic list">Show in list</button>
        <button id="preview-close" class="preview-button" type="button" title="Close the preview. The work item goes back to the topic list.">Close ✕</button>
      </span>
    </div>
    <p id="preview-meta" class="preview-meta"></p>
    <div id="preview-body"></div>
  </section>
</details>
<p id="error" class="notice" role="alert" hidden></p>
<p id="loading" class="loading">Loading worklog…</p>
<section id="stats" class="stats" aria-label="Work item counts. Tap a status to show or hide its work items. Tap Total to show all."></section>
<section id="coord" class="coord" aria-label="Worklog coordinator: assignment metrics" hidden></section>
<details id="trends" class="trends">
  <summary class="section-head panel-summary"><span class="disclosure">▶</span><h2>Over time</h2>
    <span id="window-toggle" class="window-toggle" role="group" aria-label="Time window"><button type="button" data-window="24h" aria-pressed="true">24 h</button><button type="button" data-window="7d" aria-pressed="false">7 days</button></span></summary>
  <div class="chart-row">
    <figure id="chart-agents" class="chart" aria-label="Agents and subagents over time"></figure>
    <figure id="chart-items" class="chart" aria-label="Work items over time"></figure>
  </div>
</details>
<div class="content">
  <main>
    <section class="controls" aria-label="Dashboard controls">
      <label class="control-label search-control">Search work items
        <input id="search" type="search" placeholder="Title, description, file, owner, note…" autocomplete="off">
      </label>
      <span id="live-status" class="auto live-status off" title="The page updates in place when the worklog changes">Connecting…</span>
    </section>
    <details id="topics" class="topics">
      <summary class="section-head panel-summary"><span class="disclosure">▶</span><h2>Work items by topic</h2><span id="visible-count" class="section-count"></span>
        <span class="bulk"><button id="collapse-all" class="bulk-button" type="button" title="Close the topic list, every topic and every work item">Collapse all</button><button id="expand-all" class="bulk-button" type="button" title="Open the topic list and every topic and subtopic">Expand all</button></span></summary>
      <div id="topic-list"></div>
      <p id="no-matches" class="empty" hidden>No work items match the current search and the selected statuses.</p>
      <p id="older-box" class="empty" hidden><span id="older-text"></span> <button id="show-older" class="bulk-button" type="button">Show older</button></p>
    </details>
  </main>
  <aside class="aside">
    <details id="side-agents" class="side-section">
      <summary class="section-head panel-summary"><span class="disclosure">▶</span><h2>Agents</h2><span id="agents-count" class="section-count"></span></summary>
      <div id="agents"></div>
    </details>
    <details id="side-usage" class="side-section">
      <summary class="section-head panel-summary"><span class="disclosure">▶</span><h2>Models &amp; usage</h2><span id="usage-count" class="section-count"></span></summary>
      <div id="usage"></div>
    </details>
    <details id="side-leases" class="side-section">
      <summary class="section-head panel-summary"><span class="disclosure">▶</span><h2>Leases</h2><span id="lease-count" class="section-count"></span></summary>
      <div id="leases"></div>
    </details>
    <details id="side-history" class="side-section">
      <summary class="section-head panel-summary"><span class="disclosure">▶</span><h2>Recent history</h2><span id="history-count" class="section-count"></span></summary>
      <div id="history"></div>
    </details>
  </aside>
</div>
<footer>Same-origin state · Dynamic text is rendered without HTML interpretation.</footer>
</div>
<script>
(() => {
  'use strict';
  const search = document.getElementById('search');
  const STATUSES = ['open', 'claimed', 'blocked', 'done', 'dropped'];
  const DEFAULT_STATUSES = ['open', 'blocked'];
  // The chips the user selected last are kept in this browser (localStorage 'worklog-statuses': a JSON list).
  // The page asks the server only for the work items of these statuses (#2406: a small first load), and for
  // the items of a status when the user selects its chip.
  const STATUS_KEY = 'worklog-statuses';
  const shownStatuses = new Set((() => {
    try {
      const value = JSON.parse(localStorage.getItem(STATUS_KEY) || 'null');
      if (Array.isArray(value)) return value.filter(s => STATUSES.includes(s));
    } catch (err) { /* the default */ }
    return DEFAULT_STATUSES;
  })());
  let loadedStatuses = new Set();  // the statuses whose work items the last state has (data.statuses)
  // #2697: the state has only the finished work items of the last 48 hours; "Show older" asks for all of them
  // (older=1) until the next page load.
  let showOlder = false;

  function saveStatuses() {
    try { localStorage.setItem(STATUS_KEY, JSON.stringify([...shownStatuses].sort())); } catch (err) { /* in memory only */ }
  }

  // The selected statuses whose work items are not loaded yet.
  function missingStatuses() {
    return STATUSES.filter(s => shownStatuses.has(s) && !loadedStatuses.has(s));
  }

  // The URL of the state for the selected chips (each filter has its own cache entry and ETag).
  function stateUrl() {
    const params = new URLSearchParams(window.location.search);
    params.set('statuses', [...shownStatuses].sort().join(','));
    if (showOlder) params.set('older', '1');
    return 'state?' + params.toString();
  }
  const liveStatus = document.getElementById('live-status');
  const errorBox = document.getElementById('error');
  const loading = document.getElementById('loading');
  const replyPending = new Set();
  const replyFeedback = new Map();
  const dropPending = new Set();
  let currentState = null;
  let inFlight = false;
  let hashHandled = false;

  function node(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined) element.textContent = String(text);
    return element;
  }

  function empty(text) {
    return node('p', 'empty', text);
  }

  // Open or closed: every section of the page is closed until the user opens it.
  // The state the user set is kept in this browser (localStorage 'worklog-open': a
  // JSON map of ids such as 'todo', 'topic:placeframe/app', 'task:12', 'task:12:timeline',
  // 'side:workers' -> true or false). Live updates read it; only the user changes it
  // (and a #task-N link, which opens that work item).
  const OPEN_KEY = 'worklog-open';
  let openState = readOpen();

  function readOpen() {
    try {
      const value = JSON.parse(localStorage.getItem(OPEN_KEY) || '{}');
      return value && typeof value === 'object' && !Array.isArray(value) ? value : {};
    } catch (err) { return {}; }
  }

  // Change the stored map. Read it again first: another tab can have changed it.
  function changeOpen(fn) {
    const stored = readOpen();
    fn(stored);
    openState = stored;
    try { localStorage.setItem(OPEN_KEY, JSON.stringify(stored)); } catch (err) { /* in memory only */ }
  }

  function isOpen(id, dflt = false) {
    return Object.prototype.hasOwnProperty.call(openState, id) ? openState[id] === true : dflt;
  }

  function setOpen(id, open) {
    if (openState[id] === open) return;
    changeOpen(stored => { stored[id] = open; });
  }

  // Give a details element its stored state, and store each change the user makes.
  // A change to the state it has without a stored value (dflt) is not stored.
  // Not stored: a change in the preview panel, and a change the page made (setQuiet).
  function remember(details, id, dflt = false, onToggle) {
    details.open = isOpen(id, dflt);
    details.addEventListener('toggle', () => {
      const quiet = details.closest('#preview') ||
        (details.quietUntil > performance.now() && details.quietOpen === details.open);
      if (!quiet && isOpen(id, dflt) !== details.open) setOpen(id, details.open);
      if (onToggle) onToggle(details.open);
    });
    return details;
  }

  // Open or close a details element for the preview, without storing the change.
  // (The toggle event comes later, when the element can be back in the list.)
  function setQuiet(details, open) {
    if (details.open === open) return;
    details.quietUntil = performance.now() + 300;
    details.quietOpen = open;
    details.open = open;
  }

  // Make parent's children equal list. The child that holds the focus never moves
  // (moving an element takes the focus and the cursor away); the others are put
  // around it. Nothing moves when the order is already right.
  function reconcile(parent, list) {
    const current = Array.from(parent.childNodes);
    if (current.length === list.length && current.every((child, i) => child === list[i])) return;
    const keep = new Set(list);
    current.forEach(child => { if (!keep.has(child)) parent.removeChild(child); });
    const active = document.activeElement;
    const pinned = active && active !== document.body &&
      list.find(item => item.parentNode === parent && item.contains(active));
    if (!pinned) {
      list.forEach((item, i) => { if (parent.childNodes[i] !== item) parent.insertBefore(item, parent.childNodes[i] || null); });
      return;
    }
    const at = list.indexOf(pinned);
    for (let i = at - 1, next = pinned; i >= 0; next = list[i], i--) {
      if (list[i].nextSibling !== next || list[i].parentNode !== parent) parent.insertBefore(list[i], next);
    }
    for (let i = at + 1, prev = pinned; i < list.length; prev = list[i], i++) {
      if (prev.nextSibling !== list[i]) parent.insertBefore(list[i], prev.nextSibling);
    }
  }

  // Run fn (which changes the page) without moving the view or the focus: the
  // element at the top of the view (or the focused one) stays where it is.
  function keepView(fn) {
    const active = document.activeElement;
    const focused = active && active !== document.body && active !== search ? active : null;
    const anchor = focused || Array.from(document.querySelectorAll('.todo-item, .stat, .panel-summary, .topic > summary, .task, .side-section'))
      .find(el => el.getBoundingClientRect().bottom > 0);
    const top = anchor ? anchor.getBoundingClientRect().top : 0;
    const selection = focused && 'selectionStart' in focused ? [focused.selectionStart, focused.selectionEnd] : null;
    fn();
    if (anchor && anchor.isConnected) {
      const moved = anchor.getBoundingClientRect().top - top;
      if (Math.abs(moved) >= 1) window.scrollBy(0, moved);
    }
    if (focused && focused.isConnected && document.activeElement !== focused) {
      focused.focus({preventScroll: true});
      if (selection) { try { focused.setSelectionRange(selection[0], selection[1]); } catch (err) {} }
    }
  }

  // Drafts: the text in a reply or note box. Every 5 s a draft that changed is
  // saved in this browser (localStorage), so a reload or a crash does not lose
  // a long message. A draft with no change is not saved again.
  const DRAFT_PREFIX = 'worklog-draft:';
  const TEXT_MAX = __TEXT_MAX__;  // characters in one reply (the server refuses more)

  // The JSON answer of a request; an answer that is not JSON becomes an error with its HTTP status.
  async function readJson(response) {
    try {
      return await response.json();
    } catch (error) {
      return {ok: false, text: 'the server answered HTTP ' + response.status + ' without JSON'};
    }
  }

  function overLimit(text) {
    return text.trim().length > TEXT_MAX;
  }

  function limitText(text) {
    return 'The reply has ' + text.trim().length + ' characters; the limit is ' + TEXT_MAX + '.';
  }
  const DRAFT_EVERY = 5000;
  const drafts = new Map();       // 'task:N' or 'topic:NAME' -> the text in the box
  const savedDrafts = new Map();  // the same keys -> {text, at} as last saved

  function loadDrafts() {
    try {
      for (let i = 0; i < localStorage.length; i++) {
        const name = localStorage.key(i);
        if (!name || !name.startsWith(DRAFT_PREFIX)) continue;
        if (name.startsWith(DRAFT_PREFIX + 'quick:')) {  // the old separate note box of Send OK / Done: gone
          localStorage.removeItem(name); i--; continue;
        }
        const value = JSON.parse(localStorage.getItem(name) || 'null');
        if (value && typeof value.text === 'string' && value.text) {
          const key = name.slice(DRAFT_PREFIX.length);
          drafts.set(key, value.text);
          savedDrafts.set(key, {text: value.text, at: Number(value.at) || 0});
        }
      }
    } catch (err) { /* no localStorage: drafts stay in memory only */ }
  }

  function two(n) { return String(n).padStart(2, '0'); }

  function stamp(ms) {
    const d = new Date(ms);
    return d.getFullYear() + '-' + two(d.getMonth() + 1) + '-' + two(d.getDate()) + ' ' +
      two(d.getHours()) + ':' + two(d.getMinutes()) + ':' + two(d.getSeconds());
  }

  function draftLabel(key) {
    const saved = savedDrafts.get(key);
    return saved && saved.text ? 'Draft saved at ' + stamp(saved.at) : '';
  }

  function showDraftLabel(key) {
    document.querySelectorAll('.draft-saved').forEach(label => {
      if (label.dataset.draft === key) label.textContent = draftLabel(key);
    });
  }

  function saveDrafts() {
    drafts.forEach((text, key) => {
      const saved = savedDrafts.get(key);
      if (saved ? saved.text === text : !text) return;  // no change since the last save
      try {
        if (text) {
          const at = Date.now();
          localStorage.setItem(DRAFT_PREFIX + key, JSON.stringify({text: text, at: at}));
          savedDrafts.set(key, {text: text, at: at});
        } else {
          localStorage.removeItem(DRAFT_PREFIX + key);
          savedDrafts.delete(key);
        }
      } catch (err) { return; }
      showDraftLabel(key);
    });
  }

  function clearDraft(key) {
    drafts.delete(key);
    savedDrafts.delete(key);
    try { localStorage.removeItem(DRAFT_PREFIX + key); } catch (err) { /* nothing saved */ }
    showDraftLabel(key);
  }

  // Connect a text box to its draft; returns the "Draft saved at" label.
  function draftBox(key, textarea) {
    textarea.value = drafts.get(key) || '';
    textarea.addEventListener('input', () => drafts.set(key, textarea.value));
    const label = node('span', 'draft-saved', draftLabel(key));
    label.dataset.draft = key;
    return label;
  }

  async function copyText(text, button) {
    try { await navigator.clipboard.writeText(text); button.textContent = 'Copied'; }
    catch (err) { button.textContent = 'Select and copy'; }
    window.setTimeout(() => { button.textContent = 'Copy'; }, 2000);
  }

  // A command or text to paste, with a Copy button.
  function copyBlock(text, num) {
    const row = node('div', 'copy-block');
    const copy = node('button', 'copy', 'Copy');
    copy.type = 'button';
    copy.addEventListener('click', event => { event.preventDefault(); void copyText(text, copy); if (num) commandCopied(num, text); });
    row.append(node('code', '', text), copy);
    return row;
  }

  // "Copy to terminal" (#1576; was "Run in terminal", #1665). terminal-hosts gives the host list and the
  // backlog: each command of a blocked work item with the host it is for. The page sends only the work item
  // and the command index. The server types the command at the prompt; it does not press Enter.
  let termEnabled = false;
  let termHostList = [];
  let termBacklog = [];
  let termHostsAt = 0;  // when terminal-hosts was last asked
  // The work item of the last command the user acted on, by any path (#2709): Copy to terminal, Copy, Approve with
  // passkey (To-do, item view or terminal panel). "Copy to #N reply" puts the text in its reply box. It ends when the
  // item is answered, done or no longer blocked (syncTermTarget).
  let termItem = null;
  let termActs = 0;  // counts these actions: a late answer of an older one changes nothing

  function commandActed(num) {
    termActs++;
    termItem = num;
    hideTermAnswer();  // the bar was about the command before this one
  }

  // Copy of a command: the user pastes it in a terminal. With the panel open, the answer bar goes to it.
  function commandCopied(num, text) {
    const item = todoItem(num);
    if (!item) return;
    commandActed(num);
    const index = (item.commands || []).indexOf(String(text).trim());
    if (index >= 0 && termEnabled && !termBox.hidden && termHost.value) showTermAnswer(num, index, termHost.value);
  }

  function backlogEntry(num, index) {
    return termBacklog.find(entry => entry.num === num && entry.index === index) || null;
  }

  function runButton(num, index, hostOf) {
    const run = node('button', 'copy run', 'Copy to terminal');
    run.type = 'button';
    run.title = 'Type the command in the terminal of the host. It does not press Enter: check the command, then press Enter.';
    run.addEventListener('click', event => { event.preventDefault(); void runInTerminal(num, index, hostOf()); });
    return run;
  }

  // Passkey approval (#2649, #2674, harness/passkey_web.py). "Run as root": one command on one or more hosts.
  // The root helper of each host gives its own request: id, challenge (16 random bytes + the command hash),
  // script text, warnings. The server gives the batch of these requests and its challenge (SHA-256 of the
  // batch). The passkey signs that challenge once (rpId of the helpers, user verification required). Each
  // helper checks that its request is in the signed batch, checks the assertion and runs the command.
  // The page shows each host's command, script, warnings and hash before the approval.
  const passkeyDialog = document.getElementById('passkey-dialog');
  let passkeyGroup = null;
  // The dialog closes by itself 1.5 s after each host accepts the approval (#2696). A toast on the page then
  // shows the state, and the final result when it comes; "Show output" opens the dialog with that result again.
  // passkeyShown counts the contents of the dialog: an approval changes the dialog only while it shows it.
  let passkeyShown = 0;
  let passkeyLast = null;

  function bytesToB64u(buffer) {
    const bytes = new Uint8Array(buffer);
    let text = '';
    for (let i = 0; i < bytes.length; i++) text += String.fromCharCode(bytes[i]);
    return btoa(text).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  }

  function b64uToBytes(text) {
    const b64 = String(text).replace(/-/g, '+').replace(/_/g, '/');
    const raw = atob(b64 + '='.repeat((4 - b64.length % 4) % 4));
    return Uint8Array.from(raw, ch => ch.charCodeAt(0));
  }

  async function passkeyFetch(path, body) {
    const response = await fetch(path, {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body)});
    const data = await readJson(response);
    return {ok: response.ok && !!data.ok, data: data, status: response.status};
  }

  async function passkeyPost(path, body) {
    const {ok, data, status} = await passkeyFetch(path, body);
    if (!ok) throw new Error(data.text || (path + ' returned HTTP ' + status));
    return data;
  }

  function setPasskeyStatus(id, kind, text) {
    const el = document.getElementById(id);
    el.className = 'reply-status' + (kind ? ' ' + kind : '');
    el.textContent = text;
  }

  // The command of a command text that a passkey can approve, or null (#2674): "sudo" at the start of a
  // command of the line (not in quotes: "ssh host 'sudo x'" is not one). An explanation after " -- " (" -- it
  // sets ...", the server's COMMENT_PATTERN) and backticks around it are not part of the command.
  const COMMENT_RE = /__COMMENT_RE__/i;

  function maskQuotes(text) { return text.replace(/'[^'\n]*'|"(?:[^"\\\n]|\\.)*"/g, quoted => 'x'.repeat(quoted.length)); }

  function commandForm(text) {  // passkey_form of the server
    const t = String(text || '').trim().replace(/^`+|`+$/g, '').trim();
    const comment = COMMENT_RE.exec(maskQuotes(t));
    return comment ? t.slice(0, comment.index).trim() : t;
  }

  function sudoCommandOf(text) {
    const t = commandForm(text);
    return /(^|&&|\|\||[;|(])\s*sudo\s+\S/.test(maskQuotes(t)) ? t : null;
  }

  function isSudoCommand(text) { return sudoCommandOf(text) !== null; }

  // Inline passkey approval (#2704): "Approve with passkey" next to a block command runs in its row. It opens no
  // dialog: the command in the row is the review, and the row adds the host, the hash, the warnings and the script.
  // A tap gets the request and calls the passkey prompt at once (in the click chain: the user activation of the
  // tap must still hold). The row then shows "Running on <host>…" and the result: on success "Done ✓" and the
  // output (collapsed), then the row goes away (the server marked the command as ran and told the agent, #2696);
  // on failure the end of the output in red (the server wrote it to the work item and told the agent, #2701).
  // The fallbacks stay in the row: "Tap to approve" when the browser wants one more tap (NotAllowedError), and a
  // small host and folder picker (no host, a working folder to pick, "Other hosts…"). A command of the terminal
  // bar shows its state and output under the terminal (#term-passkey).
  // origin: 'todo' (a To-do row), 'item' (the same command in the work item's own view: each has its own status
  // line, #2709: the status of a To-do row showed in the open item), 'term' (the terminal bar) or 'enroll' (the enroll command of a new passkey).
  const passkeyRuns = new Map();
  let passkeyEpoch = 0;  // changes when a done row must go away: the To-do draws again
  const PASSKEY_KEEP_MS = 2500;  // the "Done ✓" flash

  function passkeyRunOf(command, num, origin) {
    const key = origin + '\n' + (num || '') + '\n' + command;
    let run = passkeyRuns.get(key);
    if (!run) {
      run = {key: key, command: command, num: num || null, origin: origin, phase: 'idle', group: null, meta: null,
        keepUntil: 0, button: null, hostOf: () => '', el: node('div', 'passkey-inline')};
      run.el.hidden = true;
      passkeyRuns.set(key, run);
    }
    return run;
  }

  // True while a To-do command that just ran OK shows its "Done ✓" (the server already hides it).
  function passkeyKeep(num, text) {
    const command = sudoCommandOf(text);
    const run = command ? passkeyRuns.get('todo\n' + num + '\n' + command) : null;
    return !!run && run.phase === 'done' && run.keepUntil > Date.now();
  }

  // The button (and, in a To-do row, the status line under the row) of a sudo command. A new draw of the row
  // gets the same status line: the state of a run stays.
  function passkeyControls(command, num, hostOf, origin) {
    const run = passkeyRunOf(command, num, origin || 'todo');
    if (hostOf) run.hostOf = hostOf;
    const button = node('button', 'copy passkey', 'Approve with passkey');
    button.type = 'button';
    button.title = 'Run this command as root on the host of the row after you approve it with your passkey. ' +
      'The row shows the host, the hash and then the output.';
    button.addEventListener('click', event => { event.preventDefault();
      run.button = button;
      if (run.origin !== 'term' && button.parentElement) button.parentElement.append(run.el);  // the status goes to the tapped row
      void passkeyInlineRun(run);
    });
    run.button = button;
    passkeyPaint(run);
    const warning = run.origin === 'enroll' ? '' : rootLoginWarning(command);
    const warn = warning ? [node('div', 'passkey-root-warn', '⚠ ' + warning)] : [];
    return run.origin === 'term' ? [button, ...warn] : [button, ...warn, run.el];
  }

  function passkeyPaint(run) {
    const b = run.button;
    if (!b) return;
    b.textContent = run.phase === 'tap' ? 'Tap to approve' : run.phase === 'running' ? 'Running…' : 'Approve with passkey';
    b.disabled = run.phase === 'busy' || run.phase === 'running';
  }

  function passkeySet(run, phase, kind, text, more) {
    run.phase = phase;
    run.el.hidden = false;
    run.el.className = 'passkey-inline' + (kind ? ' ' + kind : '');
    const parts = [node('div', 'passkey-inline-status', text)];
    if (run.meta && phase !== 'pick') parts.push(...run.meta);
    parts.push(...(more || []));
    if (run.origin !== 'enroll' && ['tap', 'done', 'failed', 'error'].includes(phase)) {
      const other = node('button', 'passkey-other', 'Other hosts…');
      other.type = 'button';
      other.title = 'Pick other hosts or a working folder, then approve';
      other.addEventListener('click', event => { event.preventDefault(); passkeyPicker(run, null, 'Pick the hosts.'); });
      parts.push(other);
    }
    run.el.replaceChildren(...parts);
    passkeyPaint(run);
  }

  // The review in small text: host and hash (the full text in the tooltip), the warnings, the script (collapsed).
  function passkeyMeta(data) {
    const out = [];
    data.requests.filter(r => r.ok).forEach(req => {
      const meta = node('div', 'passkey-meta', (req.helper_host || req.host) + ' · SHA-256 ' + String(req.hash || '').slice(0, 16) + '…');
      meta.title = 'SHA-256 ' + req.hash + '\nRequest ' + req.id + (req.run && req.run !== req.command ? '\nRuns as root (bash -c): ' + req.run : '') +
        (req.run_cwd ? '\nIn the folder ' + req.run_cwd : '') + '\nExpires in ' + Math.round((req.expires_in || 0) / 60) +
        ' min · timeout ' + Math.round((req.timeout || 0) / 60) + ' min';
      out.push(meta);
      (req.warnings || []).forEach(text => out.push(node('div', 'passkey-warn', text)));
      if (req.script !== null && req.script !== undefined) {
        const script = node('details', 'passkey-script');
        script.append(node('summary', '', 'Script ' + req.script_path + ' (this copy runs)'), node('pre', '', req.script));
        out.push(script);
      }
    });
    if (data.cwd_guess) out.push(node('div', 'passkey-warn', 'Working folder (the repo of the work item): ' + data.cwd_guess));
    return out;
  }

  // The small host and folder picker in the row.
  function passkeyPicker(run, ctx, text) {
    run.group = null;
    const chosen = ctx && ctx.hosts ? ctx.hosts : [run.hostOf()].filter(Boolean);
    const box = node('div', 'passkey-pick');
    const boxes = termHostList.map(h => {
      const input = node('input');
      input.type = 'checkbox';
      input.dataset.host = h.name;
      input.checked = chosen.includes(h.name);
      const label = node('label');
      label.append(input, document.createTextNode(h.label));
      return {input: input, label: label};
    });
    const hostRow = node('div', 'passkey-hosts');
    if (boxes.length) hostRow.append(...boxes.map(b => b.label));
    else hostRow.append(node('span', 'passkey-meta', 'No host list yet (open the terminal once).'));
    box.append(hostRow);
    let folder = null;
    if (ctx && ctx.need) {
      const choices = ctx.choices || [];
      if (choices.length) {
        folder = node('select', 'passkey-cwd');
        folder.append(...choices.map(dir => { const o = node('option', '', dir); o.value = dir; return o; }));
        folder.value = choices[0];
      } else {
        folder = node('input', 'passkey-cwd');
        folder.type = 'text';
        folder.placeholder = 'The working folder (absolute path)';
      }
      const label = node('label', 'passkey-meta', 'Working folder: ');
      label.append(folder);
      box.append(label);
    }
    const go = node('button', 'copy passkey', 'Approve with passkey');
    go.type = 'button';
    go.addEventListener('click', event => {
      event.preventDefault();
      const hosts = boxes.length ? boxes.filter(b => b.input.checked).map(b => b.input.dataset.host) : chosen;
      run.phase = 'idle';
      void passkeyInlineRun(run, {hosts: hosts, cwd: folder ? String(folder.value || '').trim() : ''});
    });
    const cancel = node('button', 'new-cancel', 'Cancel');
    cancel.type = 'button';
    cancel.addEventListener('click', event => {
      event.preventDefault();
      run.phase = 'idle';
      run.el.hidden = true;
      run.el.replaceChildren();
      passkeyPaint(run);
    });
    box.append(go, cancel);
    passkeySet(run, 'pick', ctx && ctx.need ? 'error' : '', text, [box]);
    if (!termHostList.length && !(ctx && ctx.loaded)) {
      void loadTermHosts().then(() => {
        if (run.phase === 'pick' && termHostList.length) passkeyPicker(run, {...(ctx || {hosts: chosen}), loaded: true}, text);
      });
    }
  }

  // A failure in the browser goes to the work item and its agent (#2704): one "[passkey failed]" note for each
  // attempt (passkey-report). The server notes the failures that it sees itself (reply.noted).
  function passkeyReport(run, hosts, reason) {
    if (!run.num || run.reported) return '';
    run.reported = true;
    void passkeyFetch('passkey-report', {num: run.num, command: run.command, hosts: hosts, reason: reason}).catch(() => {});
    return passkeySending(run);
  }

  // The agent that gets an answer or an error of a work item now ("placeframe"), or "the agent".
  function shortAgent(name) {
    return String(name || '').replace(/@[^/]*/, '') || 'the agent';
  }

  // The last failed run of a command of a blocked work item (block_failures on the server), or null.
  function failureOf(num, command) {
    const item = num ? todoItem(num) : null;
    return (item && item.failures && item.failures[command]) || null;
  }

  function failureSentText(failure) {
    if (!failure.to) return Date.now() / 1000 - failure.at < 60 ? 'Sending the error…' : 'No agent got the error.';
    return 'Error sent to ' + shortAgent(failure.to) + (failure.live ? '.' : ' (it does not run now).');
  }

  // " Sending the error to placeframe…" at the end of a failure. passkeyConfirm changes it to "Error sent to
  // placeframe." when the state shows the message (#2709).
  function passkeySending(run) {
    const item = todoItem(run.num);
    run.sending = 'Sending the error to ' + shortAgent(item && item.agent) + '…';
    return ' ' + run.sending;
  }

  function passkeyConfirm() {
    passkeyRuns.forEach(run => {
      if (!run.sending) return;
      const failure = failureOf(run.num, run.command);
      if (!failure || !failure.to || failure.at === run.failedBefore) return;
      const status = run.el.querySelector('.passkey-inline-status');
      if (status) status.textContent = status.textContent.replace(run.sending, failureSentText(failure));
      run.sending = null;
    });
  }

  // The last failure of a command in its row, also after a reload (#2709): when, what, who got the error and the
  // end of the output. Not while the row shows a passkey run of this page (it has the same text). Or null.
  function failureLine(num, text, origin) {
    const command = commandForm(text);
    const failure = failureOf(num, command);
    if (!failure) return null;
    const run = passkeyRuns.get(origin + '\n' + num + '\n' + command);
    if (run && !run.el.hidden && failure.kind === 'passkey') return null;
    const box = node('div', 'passkey-inline error cmd-failed');
    box.append(node('div', 'passkey-inline-status', 'Failed ' + formatTime(failure.at) + ': ' + failure.what + '. ' + failureSentText(failure)));
    if (failure.tail) {
      const out = node('details', 'passkey-out error');
      out.append(node('summary', '', 'Output end'), node('pre', '', failure.tail));
      box.append(out);
    }
    return box;
  }

  // A passkey run is root on the host: root has no GitHub login and none of the user's SSH keys (#2709). The text of
  // a warning for a command with git pull, fetch or push, or ssh, that runs as root ("sudo -u <user> git pull" does
  // not), or ''.
  function rootLoginWarning(command) {
    const found = String(command || '').split(/&&|\|\||[;|\n]/).map(part =>
      /^[\s(]*(?:sudo\s+(?:-[A-Za-z]+\s+)*)?(git\s+(?:-\S+\s+(?:[^-\s]\S*\s+)?)*(?:pull|fetch|push)|ssh)(?=\s|$)/.exec(part)).find(Boolean);
    if (!found) return '';
    const what = found[1] === 'ssh' ? 'ssh' : 'git ' + /\S+$/.exec(found[1])[0];
    return 'With passkey, all of this runs as root. Root has no GitHub login and no SSH key of yours, so "' + what +
      '" will probably fail. Use Copy to terminal, or ask the agent for a command without it.';
  }

  // A tap on the row's button (or "Approve" of the picker: pick = {hosts, cwd}).
  async function passkeyInlineRun(run, pick) {
    if (run.phase === 'busy' || run.phase === 'running') return;
    if (run.num) commandActed(run.num);
    if (run.origin === 'term') {
      const box = document.getElementById('term-passkey');
      box.replaceChildren(run.el);
      box.hidden = false;
    }
    if (run.phase === 'tap' && run.group && !pick) { await passkeyInlineApprove(run, run.group, true); return; }
    const hosts = pick ? pick.hosts : [run.hostOf()].filter(Boolean);
    const cwd = pick ? pick.cwd : '';
    run.meta = null;
    run.group = null;
    if (!(pick && pick.again)) {  // a new attempt
      run.reported = false;
      run.sending = null;
      const before = failureOf(run.num, run.command);
      run.failedBefore = before ? before.at : 0;
    }
    if (!window.PublicKeyCredential || !navigator.credentials) {
      const why = 'This browser has no passkey support here (it needs the HTTPS tailnet link).';
      passkeySet(run, 'error', 'error', why + passkeyReport(run, hosts, why));
      return;
    }
    if (!hosts.length) { passkeyPicker(run, null, 'Pick the host to run it on.'); return; }
    passkeySet(run, 'busy', '', 'Asking ' + hosts.join(', ') + '…');
    let reply;
    try {
      reply = await passkeyFetch('passkey-multi-request', {command: run.command, hosts: hosts, num: run.num, cwd: cwd || null});
    } catch (error) {
      passkeySet(run, 'error', 'error', error.message + passkeyReport(run, hosts, 'The request failed: ' + error.message));
      return;
    }
    const data = reply.data;
    const need = (data.requests || []).find(r => r.need_cwd);
    if (!reply.ok && need) {
      const choices = need.choices || [];
      if (choices.length === 1 && !cwd) {  // one folder has it: ask again with it (no picker)
        run.phase = 'idle';
        await passkeyInlineRun(run, {hosts: hosts, cwd: choices[0], again: true});
        return;
      }
      passkeyPicker(run, {hosts: hosts, need: need.need_cwd, choices: choices}, 'The script path ' + need.need_cwd +
        ' is relative: pick the working folder, then approve.');
      return;
    }
    if (!reply.ok) {
      const why = data.text || ('HTTP ' + reply.status);
      if (data.noted && run.num) run.reported = true;
      passkeySet(run, 'error', 'error', why + (data.noted && run.num ? passkeySending(run) : passkeyReport(run, hosts, why)));
      return;
    }
    run.meta = passkeyMeta(data);
    const good = data.requests.filter(r => r.ok);
    if (!(data.allow_credentials || []).length) {
      const why = 'No passkey is enrolled on ' + good.map(r => r.helper_host || r.host).join(', ') + '.';
      passkeySet(run, 'error', 'error', why + ' Enroll one: More, Passkey.' + passkeyReport(run, hosts, why));
      return;
    }
    const refused = data.requests.filter(r => !r.ok);
    if (refused.length) {
      run.group = data;
      passkeySet(run, 'tap', 'error', 'Refused on ' + refused.map(r => r.host + ' (' + (r.text || 'refused') + ')').join(', ') +
        '. Tap to approve runs it on ' + good.map(r => r.helper_host || r.host).join(', ') + '.');
      return;
    }
    await passkeyInlineApprove(run, data);
  }

  async function passkeyInlineApprove(run, group, retry) {
    run.group = group;
    const asked = group.requests.filter(r => r.ok).map(r => r.helper_host || r.host);
    passkeySet(run, 'busy', '', 'Waiting for your passkey…');
    let cred;
    try {
      cred = await navigator.credentials.get({publicKey: {
        challenge: b64uToBytes(group.challenge), rpId: group.rp_id, userVerification: 'required', timeout: 120000,
        allowCredentials: (group.allow_credentials || []).map(id => ({type: 'public-key', id: b64uToBytes(id)}))}});
    } catch (error) {
      // NotAllowedError: the user cancelled, it timed out, or the browser wants a new tap (no user activation
      // after the request). The request stays valid: "Tap to approve" tries again with it. A second refusal
      // (or another error) goes to the work item.
      const allowed = error && error.name === 'NotAllowedError';
      const why = allowed ? 'the passkey prompt was cancelled or timed out (NotAllowedError) after a retry'
        : 'the passkey prompt failed: ' + (error && error.message ? error.message : error);
      const sent = !allowed || retry ? passkeyReport(run, asked, why) : '';
      passkeySet(run, 'tap', allowed && !retry ? '' : 'error', allowed
        ? 'No approval yet (cancelled, timed out, or the browser wants one more tap). Tap to approve.' + sent
        : 'No approval: ' + (error && error.message ? error.message : error) + '. Tap to approve.' + sent);
      return;
    }
    run.group = null;  // one attempt for each challenge
    const names = group.requests.filter(r => r.ok).map(r => r.helper_host || r.host);
    passkeySet(run, 'running', '', 'Running on ' + names.join(', ') + '…');
    let reply;
    try {
      reply = await passkeyFetch('passkey-multi-approve', {group: group.group, credential: {
        id: bytesToB64u(cred.rawId), client_data_json: bytesToB64u(cred.response.clientDataJSON),
        authenticator_data: bytesToB64u(cred.response.authenticatorData), signature: bytesToB64u(cred.response.signature)}});
    } catch (error) {
      passkeySet(run, 'error', 'error', 'Refused: ' + error.message + passkeyReport(run, asked, 'The approval failed: ' + error.message));
      return;
    }
    const results = reply.data.results || [];
    if (!results.some(r => r.ok)) {
      const why = reply.data.text || results.map(r => (r.helper_host || r.host) + ': ' + (r.text || '?')).join('; ') || 'no result';
      if (reply.data.noted && run.num) run.reported = true;  // the server noted the refusals
      passkeySet(run, 'error', 'error', 'Refused: ' + why + (reply.data.noted && run.num
        ? passkeySending(run) : passkeyReport(run, asked, 'Refused: ' + why)));
      return;
    }
    const rows = results.map(r => ({host: r.helper_host || r.host, id: r.id, done: !r.ok, ok: !!r.ok,
      text: r.ok ? '' : 'refused: ' + (r.text || '?'), tail: ''}));
    const started = Date.now();
    while (rows.some(r => !r.done) && Date.now() - started < 720000) {
      await new Promise(resolve => window.setTimeout(resolve, 2000));
      await Promise.all(rows.filter(r => !r.done).map(async r => {
        let result;
        try { result = await passkeyPost('passkey-result', {id: r.id}); } catch (error) { return; }
        if (result.state !== 'done') return;
        r.done = true;
        r.ok = result.exit_code === 0 && !result.timed_out;
        r.text = result.timed_out ? 'timed out' : 'exit code ' + result.exit_code;
        r.tail = result.output_tail || '';
      }));
      const waiting = rows.filter(r => !r.done).map(r => r.host);
      if (waiting.length) passkeySet(run, 'running', '', 'Running on ' + waiting.join(', ') + '…');
    }
    const output = rows.filter(r => r.done && r.text).map(r => (rows.length > 1 ? '== ' + r.host + ' (' + r.text + ')\n' : '') + (r.tail || '(no output)')).join('\n');
    const waiting = rows.filter(r => !r.done);
    if (waiting.length) {
      passkeySet(run, 'failed', '', 'No result yet from ' + waiting.map(r => r.host).join(', ') + '.' +
        (run.num ? ' The server writes it to #' + run.num + ' when it comes.' : ''));
      return;
    }
    if (rows.every(r => r.ok)) {
      const out = node('details', 'passkey-out');
      out.append(node('summary', '', 'Output'), node('pre', '', output));
      run.keepUntil = Date.now() + PASSKEY_KEEP_MS;
      passkeySet(run, 'done', 'success', 'Done ✓ on ' + rows.map(r => r.host).join(', ') + ' (exit 0).', [out]);
      window.setTimeout(() => {  // the server hid the command: draw the To-do and the terminal bar again
        run.keepUntil = 0;
        passkeyEpoch++;
        void refresh();
        if (termEnabled) void loadTermHosts();
      }, PASSKEY_KEEP_MS);
      return;
    }
    const failed = rows.filter(r => !r.ok);
    const out = node('details', 'passkey-out error');
    out.open = true;
    const copy = node('button', 'copy', 'Copy error');
    copy.type = 'button';
    copy.addEventListener('click', event => { event.preventDefault(); void copyText(output, copy); });
    out.append(node('summary', '', 'Output end'), node('pre', '', output), copy);
    passkeySet(run, 'failed', 'error', failed.map(r => r.host + ': ' + r.text).join('; ') + '.' +
      (run.num ? passkeySending(run) : ''), [out]);
    passkeyConfirm();  // the state can have it already
  }

  // The dialog steps: 'form' (command, hosts, folder; Review), 'busy' (the request is on its way: no Review,
  // no Approve) and 'review' (the requests; Approve with passkey).
  function passkeyStep(step) {
    document.getElementById('passkey-form').hidden = step !== 'form';
    document.getElementById('passkey-review').hidden = step !== 'form';
    document.getElementById('passkey-approve').hidden = step !== 'review';
    document.getElementById('passkey-edit').hidden = step === 'form';
    if (step === 'form') {
      document.getElementById('passkey-body').replaceChildren();
      document.getElementById('passkey-results').replaceChildren();
    }
  }

  function passkeyHostBoxes() {
    return Array.from(document.querySelectorAll('#passkey-hosts input[data-host]'));
  }

  function renderPasskeyHosts(chosen) {
    const box = document.getElementById('passkey-hosts');
    const all = node('input');
    all.type = 'checkbox';
    all.id = 'passkey-all-hosts';
    const allLabel = node('label');
    allLabel.append(all, document.createTextNode('All hosts'));
    const labels = termHostList.map(h => {
      const input = node('input');
      input.type = 'checkbox';
      input.dataset.host = h.name;
      input.checked = chosen.includes(h.name);
      input.addEventListener('change', () => { all.checked = passkeyHostBoxes().every(b => b.checked); });
      const label = node('label');
      label.append(input, document.createTextNode(h.label));
      return label;
    });
    all.addEventListener('change', () => passkeyHostBoxes().forEach(b => { b.checked = all.checked; }));
    box.replaceChildren(allLabel, ...labels);
    all.checked = labels.length > 0 && passkeyHostBoxes().every(b => b.checked);
    if (!labels.length) box.append(node('span', 'passkey-meta', 'No host list yet (open the terminal once).'));
  }

  function passkeyOpen(opts) {
    passkeyGroup = null;
    passkeyShown++;
    document.getElementById('passkey-command').value = opts.command || '';
    document.getElementById('passkey-num').value = opts.num ? String(opts.num) : '';
    document.getElementById('passkey-cwd').value = '';
    document.getElementById('passkey-cwd-list').replaceChildren();
    const chosen = opts.host ? [opts.host] : [];
    renderPasskeyHosts(chosen);
    passkeyStep('form');
    setPasskeyStatus('passkey-dialog-status', '', '');
    if (!passkeyDialog.open) passkeyDialog.showModal();
    if (!termHostList.length) void loadTermHosts().then(() => renderPasskeyHosts(chosen));
  }

  function passkeyRequestRow(req) {
    const row = node('div', 'passkey-row' + (req.ok ? '' : ' refused'));
    const where = node('p', '');
    where.append(node('span', 'passkey-host', req.helper_host || req.host),
      document.createTextNode(req.helper_host && req.host !== req.helper_host && req.host !== 'local' ? ' (host ' + req.host + ')' : ''));
    row.append(where);
    if (!req.ok) {
      row.append(node('p', 'passkey-warn', 'No request: ' + (req.text || 'refused')));
      return row;
    }
    if (req.run && req.run !== req.command) row.append(node('div', 'passkey-meta', 'Runs as root (bash -c):'), node('pre', '', req.run));
    if (req.run_cwd) row.append(node('div', 'passkey-meta', 'In the folder ' + req.run_cwd));
    if (req.script !== null && req.script !== undefined) {
      row.append(node('div', 'passkey-meta', 'Script ' + req.script_path + ' (this copy runs, not a later change):'),
        node('pre', '', req.script));
    }
    (req.warnings || []).forEach(text => row.append(node('p', 'passkey-warn', text)));
    row.append(node('p', 'passkey-meta', 'SHA-256 ' + req.hash + ' · expires in ' + Math.round(req.expires_in / 60) +
      ' min · timeout ' + Math.round(req.timeout / 60) + ' min · request ' + req.id));
    if (!(req.allow_credentials || []).length) row.append(node('p', 'passkey-warn', 'No passkey is enrolled here. Enroll one: More, Passkey.'));
    return row;
  }

  // Gets the requests and shows them (step 'review'). Returns the group, or null with the reason in the status.
  // The hosts come from the form, or from the caller (the one-tap flow: the host list can still be loading).
  async function passkeyReview(onlyHosts) {
    const command = document.getElementById('passkey-command').value.trim();
    const hosts = onlyHosts || passkeyHostBoxes().filter(b => b.checked).map(b => b.dataset.host);
    const numText = document.getElementById('passkey-num').value.trim().replace(/^#/, '');
    const cwd = document.getElementById('passkey-cwd').value.trim();
    if (!command) { setPasskeyStatus('passkey-dialog-status', 'error', 'Type the command.'); return null; }
    if (!hosts.length) { setPasskeyStatus('passkey-dialog-status', 'error', 'Pick at least one host.'); return null; }
    if (numText && !/^\d+$/.test(numText)) { setPasskeyStatus('passkey-dialog-status', 'error', 'The work item is a number.'); return null; }
    if (!window.PublicKeyCredential || !navigator.credentials) {
      setPasskeyStatus('passkey-dialog-status', 'error', 'This browser has no passkey support here (it needs the HTTPS tailnet link).');
      return null;
    }
    const review = document.getElementById('passkey-review');
    review.disabled = true;
    setPasskeyStatus('passkey-dialog-status', '', 'Asking ' + hosts.length + ' host(s)…');
    let reply;
    try {
      reply = await passkeyFetch('passkey-multi-request', {command: command, hosts: hosts,
        num: numText ? Number(numText) : null, cwd: cwd || null});
    } catch (error) {
      setPasskeyStatus('passkey-dialog-status', 'error', error.message);
      return null;
    } finally { review.disabled = false; }
    const data = reply.data;
    const need = (data.requests || []).find(r => r.need_cwd);
    if (!reply.ok && need) {
      const list = document.getElementById('passkey-cwd-list');
      list.replaceChildren(...(need.choices || []).map(dir => { const o = node('option'); o.value = dir; return o; }));
      if ((need.choices || []).length === 1) document.getElementById('passkey-cwd').value = need.choices[0];
      setPasskeyStatus('passkey-dialog-status', 'error', 'The script path ' + need.need_cwd + ' is relative. Pick the working folder' +
        ((need.choices || []).length ? ' (folders that have it: ' + need.choices.join(', ') + ')' : '') + ', then Review again.');
      return null;
    }
    if (!reply.ok) { setPasskeyStatus('passkey-dialog-status', 'error', data.text || ('HTTP ' + reply.status)); return null; }
    passkeyGroup = data;
    passkeyStep('review');
    const good = data.requests.filter(r => r.ok);
    const parts = [node('p', '', (data.num ? '#' + data.num + ' · ' : '') + 'One passkey approval runs this as root on ' +
      good.length + ' host(s): ' + good.map(r => r.helper_host || r.host).join(', ') + '.'),
      node('div', 'passkey-meta', 'Command:'), node('pre', '', data.command)];
    if (data.cwd_guess) parts.push(node('p', 'passkey-warn', 'Working folder (the repo of the work item): ' + data.cwd_guess));
    if (!(data.allow_credentials || []).length) parts.push(node('p', 'passkey-warn', 'No passkey is enrolled on all of these hosts.'));
    parts.push(...data.requests.map(passkeyRequestRow));
    document.getElementById('passkey-body').replaceChildren(...parts);
    setPasskeyStatus('passkey-dialog-status', '', '');
    document.getElementById('passkey-approve').focus();
    return data;
  }

  async function passkeyApprove() {
    const group = passkeyGroup;
    if (!group) return;
    const approve = document.getElementById('passkey-approve');
    approve.disabled = true;
    setPasskeyStatus('passkey-dialog-status', '', 'Waiting for your passkey…');
    let cred;
    try {
      cred = await navigator.credentials.get({publicKey: {
        challenge: b64uToBytes(group.challenge), rpId: group.rp_id, userVerification: 'required', timeout: 120000,
        allowCredentials: (group.allow_credentials || []).map(id => ({type: 'public-key', id: b64uToBytes(id)}))}});
    } catch (error) {
      approve.disabled = false;
      approve.hidden = false;
      approve.focus();
      // NotAllowedError: the user cancelled the prompt, it timed out, or the browser wants a new tap (no user
      // activation after the request). The request stays valid: Approve tries again.
      setPasskeyStatus('passkey-dialog-status', 'error', error && error.name === 'NotAllowedError'
        ? 'No approval yet (cancelled, timed out, or the browser wants a new tap). Tap Approve with passkey to try again.'
        : 'No approval: ' + (error && error.message ? error.message : error) + '.');
      return;
    }
    passkeyGroup = null;  // one attempt for each challenge
    approve.disabled = false;
    approve.hidden = true;
    setPasskeyStatus('passkey-dialog-status', '', 'Checking the approval on each host…');
    let reply;
    try {
      reply = await passkeyFetch('passkey-multi-approve', {group: group.group, credential: {
        id: bytesToB64u(cred.rawId), client_data_json: bytesToB64u(cred.response.clientDataJSON),
        authenticator_data: bytesToB64u(cred.response.authenticatorData), signature: bytesToB64u(cred.response.signature)}});
    } catch (error) {
      setPasskeyStatus('passkey-dialog-status', 'error', 'Refused: ' + error.message);
      return;
    }
    const results = reply.data.results || [];
    if (!results.length) { setPasskeyStatus('passkey-dialog-status', 'error', 'Refused: ' + (reply.data.text || 'no result')); return; }
    const rows = results.map(r => {
      const row = node('div', 'passkey-row' + (r.ok ? '' : ' refused'));
      const status = node('p', '', (r.helper_host || r.host) + ': ' + (r.ok ? 'approved, it runs…' : 'refused: ' + (r.text || '?')));
      row.append(status);
      row.dataset.id = r.id;
      return {row: row, status: status, result: r, done: !r.ok, ok: !!r.ok, exit: null, timedOut: false};
    });
    document.getElementById('passkey-results').replaceChildren(...rows.map(r => r.row));
    const shown = passkeyShown;
    const last = {body: Array.from(document.getElementById('passkey-body').children || []), rows: rows.map(r => r.row),
      kind: '', text: ''};
    passkeyLast = last;
    const setStatus = (kind, text) => {
      last.kind = kind;
      last.text = text;
      if (passkeyShown === shown) setPasskeyStatus('passkey-dialog-status', kind, text);
    };
    const accepted = results.filter(r => r.ok).length;
    setStatus('', 'Approved on ' + accepted + ' of ' + results.length + ' host(s).');
    if (accepted === results.length) {
      // Each host accepted: the dialog closes by itself, unless a host failed or the dialog shows other contents by then.
      setStatus('', 'Approved on ' + accepted + ' host(s). It runs; this dialog closes.');
      passkeyToast(rows, group, last);
      window.setTimeout(() => {
        if (passkeyShown === shown && passkeyDialog.open && rows.every(r => r.ok)) passkeyDialog.close();
      }, 1500);
    }
    const started = Date.now();
    while (rows.some(r => !r.done) && Date.now() - started < 720000) {
      await new Promise(resolve => window.setTimeout(resolve, 2000));
      await Promise.all(rows.filter(r => !r.done).map(async r => {
        let result;
        try { result = await passkeyPost('passkey-result', {id: r.result.id}); } catch (error) { return; }
        if (result.state !== 'done') return;
        r.done = true;
        r.exit = result.exit_code;
        r.timedOut = !!result.timed_out;
        r.ok = result.exit_code === 0 && !result.timed_out;
        r.row.classList.toggle('refused', !r.ok);
        r.status.textContent = (r.result.helper_host || r.result.host) + ': ' + (result.timed_out ? 'timed out' : 'exit code ' + result.exit_code);
        r.row.append(node('pre', '', result.output_tail || '(no output)'));
      }));
      if (last.toast) passkeyToast(rows, group, last);
    }
    const failed = rows.filter(r => !r.ok).length;
    setStatus(failed ? 'error' : 'success', rows.some(r => !r.done)
      ? 'No result yet from some hosts. Check later.'
      : 'Done on ' + (rows.length - failed) + ' of ' + rows.length + ' host(s).' + (group.num ? ' The results go to #' + group.num + ' as notes.' : ''));
    if (last.toast) passkeyToast(rows, group, last);
  }

  // The toast of an approval (#2696): "Approved on <host>: it runs…", then "ran OK, exit 0" or the failure.
  function passkeyToast(rows, group, last) {
    last.toast = true;
    if (passkeyLast !== last) return;  // a later approval owns the toast
    const hosts = rows.map(r => r.result.helper_host || r.result.host);
    const where = 'Approved on ' + (hosts.length === 1 ? hosts[0] : hosts.length + ' hosts') + (group.num ? ' (#' + group.num + ')' : '') + ': ';
    const failed = rows.filter(r => r.done && !r.ok);
    const waiting = rows.filter(r => !r.done).length;
    let text;
    if (failed.length) {
      text = where + failed.map(r => (hosts.length > 1 ? (r.result.helper_host || r.result.host) + ' ' : '') +
        (r.timedOut ? 'timed out' : 'failed, exit ' + r.exit)).join(', ') + (waiting ? ' (' + waiting + ' still run)' : '') + '.';
    } else if (waiting) {
      text = where + 'it runs…' + (rows.length - waiting ? ' (' + (rows.length - waiting) + ' ran OK)' : '');
    } else {
      text = where + 'ran OK, exit 0' + (hosts.length > 1 ? ' on each' : '') + '.';
    }
    const toast = document.getElementById('passkey-toast');
    document.getElementById('passkey-toast-show').hidden = false;
    toast.className = 'passkey-toast' + (failed.length ? ' error' : '');
    document.getElementById('passkey-toast-text').textContent = text;
    toast.hidden = false;
  }

  // "Show output" of the toast: the dialog with the last approval and its results again.
  function passkeyShowLast() {
    const last = passkeyLast;
    if (!last) return;
    passkeyGroup = null;
    passkeyShown++;
    passkeyStep('busy');
    document.getElementById('passkey-body').replaceChildren(...last.body);
    document.getElementById('passkey-results').replaceChildren(...last.rows);
    setPasskeyStatus('passkey-dialog-status', last.kind, last.text);
    if (!passkeyDialog.open) passkeyDialog.showModal();
  }

  async function loadPasskeyInfo() {
    const box = document.getElementById('passkey-info');
    let data;
    try {
      const response = await fetch('passkey-info', {headers: {'Accept': 'application/json'}});
      data = await readJson(response);
      if (!response.ok || !data.ok) throw new Error(data.text || ('HTTP ' + response.status));
    } catch (error) { box.replaceChildren(node('p', '', 'Passkey info failed: ' + error.message)); return; }
    const parts = [];
    const local = data.local || {};
    if (local.ok) {
      parts.push(node('p', '', 'Root helper on this machine (' + local.host + '): ' + (local.credentials || []).length +
        ' passkey(s) enrolled' + ((local.credentials || []).length ? ': ' + local.credentials.map(c => c.fingerprint + ' ' + (c.label || '')).join(', ') : '') + '.'));
    } else {
      parts.push(node('p', '', 'The root helper does not run on this machine. Install it in a terminal:'), copyBlock(data.install));
    }
    const keys = data.keys || [];
    parts.push(node('p', '', keys.length ? 'Passkeys made here (public keys in the key file):' : 'No passkey made here yet.'));
    if (keys.length) {
      const list = node('ul', 'passkey-keys');
      keys.forEach(k => list.append(node('li', '', k.fingerprint + ' · ' + (k.label || '') + ' · ' + (k.created || ''))));
      parts.push(list, node('p', '', 'All Linux hosts at once: run this here. It skips hosts that are up to date, not Linux or offline, and asks for sudo once on each other host:'),
        copyBlock(data.deploy_all),
        node('p', '', 'One other Linux machine: run this here (the ssh host name instead of <host>); it asks for sudo there and shows the fingerprint:'),
        copyBlock(data.deploy));
    }
    box.replaceChildren(...parts);
  }

  async function passkeyEnroll() {
    const next = document.getElementById('passkey-next');
    next.replaceChildren();
    if (!window.PublicKeyCredential || !navigator.credentials) {
      setPasskeyStatus('passkey-status', 'error', 'This browser has no passkey support here (it needs the HTTPS tailnet link).');
      return;
    }
    setPasskeyStatus('passkey-status', '', 'Make the passkey on your device…');
    let cred;
    try {
      const user = crypto.getRandomValues(new Uint8Array(16));
      cred = await navigator.credentials.create({publicKey: {
        rp: {id: window.location.hostname, name: 'Passkey sudo'},
        user: {id: user, name: 'passkey-sudo', displayName: 'Passkey sudo (' + window.location.hostname.split('.')[0] + ')'},
        challenge: crypto.getRandomValues(new Uint8Array(32)),
        pubKeyCredParams: [{type: 'public-key', alg: -7}, {type: 'public-key', alg: -8}, {type: 'public-key', alg: -257}],
        authenticatorSelection: {userVerification: 'required', residentKey: 'preferred'},
        attestation: 'none', timeout: 120000}});
    } catch (error) {
      setPasskeyStatus('passkey-status', 'error', 'No passkey made: ' + (error && error.message ? error.message : error));
      return;
    }
    const spki = cred.response.getPublicKey ? cred.response.getPublicKey() : null;
    if (!spki) { setPasskeyStatus('passkey-status', 'error', 'This browser does not give the public key (getPublicKey).'); return; }
    let data;
    try {
      data = await passkeyPost('passkey-enroll', {id: bytesToB64u(cred.rawId), spki: bytesToB64u(spki),
        client_data_json: bytesToB64u(cred.response.clientDataJSON),
        authenticator_data: bytesToB64u(cred.response.getAuthenticatorData()),
        label: (navigator.userAgentData && navigator.userAgentData.platform) || navigator.platform || 'passkey'});
      setPasskeyStatus('passkey-status', 'success', 'Passkey made. Fingerprint ' + data.fingerprint +
        '. It is not active yet: confirm it as root.');
      next.replaceChildren(
        node('p', '', 'This machine: run this in a terminal. It installs (or updates) the root helper, shows the fingerprint ' + data.fingerprint + ' and asks y/N:'),
        copyBlock(data.install),
        node('p', '', 'Another Linux machine: run this here (the ssh host name instead of <host>):'),
        copyBlock(data.deploy));
      void loadPasskeyInfo();
    } catch (error) {
      setPasskeyStatus('passkey-status', 'error', error.message);
      return;
    }
    await passkeyConfirmEnroll(data);
  }

  // After a new passkey (#2696), root confirms it: install.sh --enroll FP (the server makes the command). With a
  // passkey enrolled on this machine, that passkey approves the command at once (the one-tap flow; a phone
  // through the QR code works too). With none (the first passkey), the command runs in the local window of the
  // web terminal, and sudo asks for the password there. The fingerprint stays in the status line to compare.
  async function passkeyConfirmEnroll(data) {
    const made = 'Passkey made. Fingerprint ' + data.fingerprint + '. ';
    let local = {};
    try {
      const info = await readJson(await fetch('passkey-info', {headers: {'Accept': 'application/json'}}));
      local = (info && info.local) || {};
    } catch (error) { local = {}; }
    if (local.ok && (local.credentials || []).length) {
      setPasskeyStatus('passkey-status', 'success', made + 'Approve the enroll command with a passkey that is enrolled here. ' +
        'The command must end with ' + data.fingerprint + '.');
      const row = node('div', 'copy-block');
      row.append(node('code', '', data.install), ...passkeyControls(data.install, null, () => 'local', 'enroll'));
      document.getElementById('passkey-next').append(row);
      await passkeyInlineRun(passkeyRunOf(data.install, null, 'enroll'));
      return;
    }
    setPasskeyStatus('passkey-status', '', made + 'The enroll command starts in the terminal…');
    const fresh = !termFrame.getAttribute('src');
    showTerminal(true);
    termHost.value = 'local';
    termBox.scrollIntoView({block: 'start', behavior: 'smooth'});
    if (fresh) {  // the terminal page starts the tmux session: wait for it
      await new Promise(resolve => {
        termFrame.addEventListener('load', () => window.setTimeout(resolve, 1500), {once: true});
        window.setTimeout(resolve, 8000);
      });
    }
    let reply;
    try {
      reply = await passkeyFetch('passkey-enroll-terminal', {fingerprint: data.fingerprint});
    } catch (error) { reply = {ok: false, data: {text: error.message}}; }
    if (!reply.ok) {
      setPasskeyStatus('passkey-status', 'error', made + 'The terminal did not start the enroll command (' +
        (reply.data.text || 'HTTP ' + reply.status) + '). Run the command below in a terminal.');
      return;
    }
    setPasskeyStatus('passkey-status', 'success', made + 'The enroll command runs in the terminal: type your sudo password there. ' +
      'The fingerprint there must be ' + data.fingerprint + '.');
    setTermStatus('success', 'Enroll of passkey ' + data.fingerprint + ': type your sudo password in the terminal.');
    termFrame.focus();
  }

  function initPasskey() {
    document.getElementById('passkey-box').addEventListener('toggle', event => { if (event.target.open) void loadPasskeyInfo(); });
    document.getElementById('passkey-enroll').addEventListener('click', () => void passkeyEnroll());
    document.getElementById('passkey-run').addEventListener('click', () => passkeyOpen({}));
    document.getElementById('passkey-review').addEventListener('click', () => void passkeyReview());
    document.getElementById('passkey-approve').addEventListener('click', () => void passkeyApprove());
    document.getElementById('passkey-edit').addEventListener('click', () => { passkeyGroup = null; passkeyStep('form'); });
    document.getElementById('passkey-cancel').addEventListener('click', () => { passkeyGroup = null; passkeyDialog.close(); });
    document.getElementById('passkey-toast-show').addEventListener('click', passkeyShowLast);
    document.getElementById('passkey-toast-close').addEventListener('click', () => { document.getElementById('passkey-toast').hidden = true; });
  }

  // The number of work items with a command that waits to run on a host (#1665).
  function hostItemCount(name) {
    return new Set(termBacklog.filter(entry => entry.host === name).map(entry => entry.num)).size;
  }

  function hostOption(h) {
    const count = hostItemCount(h.name);
    const option = node('option', '', count ? h.label + ' · ' + count : h.label);
    option.value = h.name;
    if (count) option.title = count + (count === 1 ? ' work item has a command' : ' work items have a command') + ' to run here';
    return option;
  }

  // The replies that a blocked work item asks for ("S10 done", "installed", "phone on": replies on the server,
  // #1665, #1772): one button for each, that sends this exact text as a reply to the item, as the reply box
  // does. No such reply: no button ([]).
  function replyButtons(num, onStatus) {
    const item = todoItem(num);
    const texts = item && Array.isArray(item.replies) ? item.replies.map(String).filter(Boolean) : [];
    return texts.map(text => {
      const button = node('button', 'copy done-reply', "Reply '" + text + "'");
      button.type = 'button';
      button.title = 'Send the reply "' + text + '" to #' + num + (item.owner ? ' (' + item.owner + ')' : '') +
        ' now. Send it only after you did the step.';
      button.disabled = !item.owner || replyPending.has(num);
      button.addEventListener('click', async event => {
        event.preventDefault();
        event.stopPropagation();
        button.disabled = true;
        replyPending.add(num);
        try {
          const response = await fetch('reply' + window.location.search, {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({task: num, text: text})
          });
          const data = await readJson(response);
          if (!response.ok || !data.ok) throw new Error(data.text || ('Reply request returned HTTP ' + response.status));
          replyFeedback.set(num, {kind: 'success', text: '"' + text + '" sent to #' + num + ' (' + item.owner + ').'});
        } catch (error) {
          replyFeedback.set(num, {kind: 'error', text: "Reply '" + text + "' failed: " +
            (error instanceof Error ? error.message : String(error))});
        } finally {
          replyPending.delete(num);
          if (onStatus) onStatus(replyFeedback.get(num));
          await refresh();
        }
      });
      return button;
    });
  }

  // A command of a blocked work item (commands: block_commands() on the server). Terminal on: the host
  // (chosen by the server; the user can change it) and "Copy to terminal" (one button, no separate Copy);
  // else a Copy button. After the last command of an item that asks for replies: their buttons (#1665, #1772).
  // "Done" and "Reply" of a command of a blocked work item (#2701). Done: the user ran it (in their own
  // terminal); when each command of the block is done, the work item goes back to its agent. Reply: the text
  // goes to the work item log ("[user reply]"), the item leaves the To-do and its agent gets the text.
  // Optimistic answers (#2704): a tap on Done, Reply, "Copy error" or a button of the terminal bar hides the
  // To-do row (and the bar) at once; the POST runs after it. The server answers when its note is written and
  // hands the item back in the background. A failed POST shows the row again, with the error in a toast.
  // answerHidden: num + '\n' + command (one command), or num + '\n' (the whole item) -> until (ms).
  const answerHidden = new Map();
  let answerEpoch = 0;
  let answerTarget = null;  // the item that the last answer took from "Copy to #N reply"
  const ANSWER_HIDE_MS = 60000;  // the state shows the answer by then

  function answerHide(num, command, on) {
    const key = num + '\n' + (command || '');
    if (on && termItem === num) { termItem = null; answerTarget = num; }  // answered (#2709)
    else if (!on && termItem === null && answerTarget === num) termItem = num;  // the answer failed
    if (on) answerHidden.set(key, Date.now() + ANSWER_HIDE_MS);
    else answerHidden.delete(key);
    answerEpoch++;
    if (currentState) render(currentState);
    if (termEnabled) renderTermBacklog();
  }

  function answerIsHidden(num, command) {
    const now = Date.now();
    return [num + '\n', ...(command ? [num + '\n' + command] : [])].some(key => (answerHidden.get(key) || 0) > now);
  }

  function showToast(kind, text) {
    const toast = document.getElementById('passkey-toast');
    toast.className = 'passkey-toast' + (kind ? ' ' + kind : '');
    document.getElementById('passkey-toast-text').textContent = text;
    document.getElementById('passkey-toast-show').hidden = true;
    toast.hidden = false;
  }

  function commandAnswer(text, num) {
    const item = todoItem(num);
    if (!item) return null;
    const form = node('div', 'cmd-reply-form');
    form.hidden = true;
    const box = node('textarea');
    box.placeholder = 'Reply about this command (output, "it failed: …")';
    box.setAttribute('aria-label', 'Reply about the command of #' + num);
    const send = node('button', 'copy cmd-reply', 'Send reply');
    send.type = 'button';
    const status = node('p', 'reply-status cmd-status');
    form.append(box, send, status);
    const post = async (path, body, button, ok) => {
      button.disabled = true;
      status.className = 'reply-status cmd-status';
      status.textContent = 'Sending…';
      form.hidden = false;
      const hidden = path === 'command-done' ? text : null;  // Done: this command; a reply: the whole item
      answerHide(num, hidden, true);
      try {
        const response = await fetch(path + window.location.search, {method: 'POST',
          headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
        const data = await readJson(response);
        if (!response.ok || !data.ok) throw new Error(data.text || ('HTTP ' + response.status));
        status.className = 'reply-status cmd-status success';
        status.textContent = ok + ' ' + (data.text || '');
        replyFeedback.set(num, {kind: 'success', text: ok + ' ' + (data.text || '')});
        await refresh();
      } catch (error) {
        const why = 'Failed: ' + (error instanceof Error ? error.message : String(error));
        status.className = 'reply-status cmd-status error';
        status.textContent = why;
        button.disabled = false;
        replyFeedback.set(num, {kind: 'error', text: why});
        answerHide(num, hidden, false);
        showToast('error', '#' + num + ': ' + why);
      }
    };
    const done = node('button', 'copy cmd-done', 'Done');
    done.type = 'button';
    done.title = 'You ran this command yourself. A note goes on #' + num + '; when each command of the block is done, ' +
      '#' + num + ' goes back to ' + (item.owner || 'its agent') + ', who gets a message.';
    done.addEventListener('click', event => {
      event.preventDefault();
      void post('command-done', {task: num, command: text, text: box.value.trim()}, done, 'Done noted.');
    });
    const reply = node('button', 'copy cmd-reply', 'Reply');
    reply.type = 'button';
    reply.title = 'Write a reply about this command. It goes to the log of #' + num + ', #' + num +
      ' leaves the To-do, and ' + (item.owner || 'its agent') + ' gets it.';
    reply.addEventListener('click', event => { event.preventDefault(); form.hidden = !form.hidden; if (!form.hidden) box.focus(); });
    send.addEventListener('click', event => {
      event.preventDefault();
      const value = box.value.trim();
      if (!value) { status.className = 'reply-status cmd-status error'; status.textContent = 'Write a reply first.'; return; }
      if (overLimit(value)) { status.className = 'reply-status cmd-status error'; status.textContent = limitText(value); return; }
      void post('reply', {task: num, text: value, command: text}, send, 'Reply sent.');
    });
    return {buttons: [done, reply], form: form};
  }

  function commandBlock(text, num, index, origin = 'todo') {
    const item = todoItem(num);
    const last = !!item && index === (item.commands || []).length - 1;
    const replies = last ? replyButtons(num, null) : [];
    const answer = commandAnswer(text, num);
    const withAnswer = row => {
      if (!answer) return row;
      row.append(...answer.buttons);
      const both = node('div', 'cmd-wrap');
      both.append(row, answer.form);
      return both;
    };
    if (!termEnabled) {
      const row = copyBlock(text, num);
      row.append(...replies);
      const failed = failureLine(num, text, origin);
      if (failed) row.append(failed);
      return withAnswer(row);
    }
    const row = node('div', 'copy-block');
    const entry = backlogEntry(num, index);
    const select = node('select', 'run-host');
    select.title = 'The computer to run it on' + (entry && entry.machine ? ' (chosen for ' + entry.machine + ')' : '');
    select.setAttribute('aria-label', 'Host for the command of #' + num);
    const none = node('option', '', entry && entry.machine ? entry.machine + ': pick a host' : 'Pick a host');
    none.value = '';
    select.append(none, ...termHostList.map(hostOption));
    select.value = entry && entry.host ? entry.host : '';
    row.append(node('code', '', text), select, runButton(num, index, () => select.value));
    const sudo = sudoCommandOf(text);
    if (sudo) row.append(...passkeyControls(sudo, num, () => select.value, origin));
    row.append(...replies);
    const failed = failureLine(num, text, origin);
    if (failed) row.append(failed);
    return withAnswer(row);
  }

  // Text from agents, as DOM nodes (never HTML). Copy blocks for: ``` fences,
  // the command after "run:" / "run this one line:" / "command:", and lines that
  // start with "$ ". `inline code` shows as code; tap it to copy.
  // commands (optional): the work item's commands that "Copy to terminal" can type. A copy block of one of
  // them gets the button; with the terminal on, the others follow at the end.
  function richText(text, className, task, commands) {
    const box = node('div', 'rich ' + (className || ''));
    const source = String(text || '');
    const used = new Set();
    const block = text => {
      const t = text.trim();
      let index = (commands || []).indexOf(t);
      // "run: <command>  (more text)": the server ends the command at two spaces, a dash, "; then", a new
      // sentence (_COMMAND_END_RE). Show the command with its buttons, then the rest as text (#1665).
      if (index < 0) index = (commands || []).findIndex(c => t.startsWith(c) && /^\s/.test(t.slice(c.length)));
      // A sudo command of a blocked item that the server did not take: its end is not clear, so no button (#2714).
      if (index < 0 && commands && !t.includes('\n') && /\bsudo\s/.test(t)) return inlineCode(text, task);
      if (index < 0) return copyBlock(text, task);
      used.add(index);
      const row = commandBlock(commands[index], task, index, 'item');
      const rest = t.slice(commands[index].length).trim();
      if (!rest) return row;
      const both = document.createDocumentFragment();
      both.append(row, inlineCode(rest, task));
      return both;
    };
    const fence = /```[\w-]*\n?([\s\S]*?)```/g;
    let last = 0;
    let match;
    while ((match = fence.exec(source)) !== null) {
      plainText(box, source.slice(last, match.index), task, block);
      if (match[1].trim()) box.append(block(match[1].replace(/\n$/, '')));
      last = fence.lastIndex;
    }
    plainText(box, source.slice(last), task, block);
    if (termEnabled) (commands || []).forEach((command, index) => { if (!used.has(index)) box.append(commandBlock(command, task, index, 'item')); });
    return box;
  }

  function plainText(box, text, task, block = copyBlock) {
    if (!text.trim()) return;
    const run = /\b(?:run(?: this)?(?: one)?(?: line)?|command):\s*(\S[\s\S]*)$/i.exec(text);
    let body = text;
    let command = '';
    if (run) {
      body = text.slice(0, run.index + run[0].length - run[1].length);
      command = run[1].trim().replace(/^`([^`]+)`$/, '$1');
    }
    const lines = body.split('\n');
    let para = [];
    const flush = () => {
      if (para.join('').trim()) box.append(inlineCode(para.join('\n').replace(/^\n+|\n+$/g, ''), task));
      para = [];
    };
    lines.forEach(line => {
      if (/^\s*\$ \S/.test(line)) { flush(); box.append(block(line.replace(/^\s*\$ /, ''))); }
      else para.push(line);
    });
    flush();
    if (command) box.append(block(command));
  }

  function inlineCode(text, task) {
    const p = node('p', 'rich-text');
    text.split(/(`[^`\n]+`)/).forEach(part => {
      if (/^`[^`]+`$/.test(part)) {
        const inner = part.slice(1, -1);
        const code = node('code', 'inline-code', inner);
        code.title = 'Tap to copy';
        code.addEventListener('click', () => { void navigator.clipboard.writeText(inner).catch(() => {}); });
        p.append(code);
        const whole = new RegExp('^(?:' + URL_PART + '|' + PATH_PART + ')$', 'i').exec(inner.trim());
        if (whole) p.append(docLink('↗', inner.trim(), task));  // a URL or file in code: link it too
      } else if (part) {
        linkify(p, part, task);
      }
    });
    return p;
  }

  // Links in text from agents: [label](target), web addresses, and file names with a
  // document, image or video suffix. A file opens through this dashboard (file?path=..),
  // which finds it on this machine and sends a published .md to its Google Doc.
  const URL_PART = 'https?:\\/\\/[^\\s<>"\'`]+';
  const PATH_PART = '(?:~|\\.{0,2}\\/)?(?:[\\w.@+-]+\\/)*[\\w@+-][\\w.@+-]*\\.' +
    '(?:md|txt|log|csv|json|ya?ml|html|pdf|png|jpe?g|gif|webp|svg|mp4|webm|mov|mkv)(?![\\w\\/])';

  function fileHref(path, task) {
    const query = new URLSearchParams(window.location.search);
    query.set('path', path);
    if (task !== undefined && task !== null) query.set('task', String(task));
    return 'file?' + query.toString();
  }

  function docLink(label, target, task) {
    const own = /^#task-(\d+)$/.exec(target);
    if (own) {  // a link to a work item: open it in the preview
      const link = node('a', 'doc-link', label);
      link.href = target;
      link.addEventListener('click', event => { event.preventDefault(); event.stopPropagation(); showTask(Number(own[1])); });
      return link;
    }
    const link = node('a', 'doc-link', label);
    link.href = /^https?:\/\//i.test(target) ? target : fileHref(target, task);
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    link.title = target;
    link.addEventListener('click', event => event.stopPropagation());
    return link;
  }

  function linkify(parent, text, task) {
    const pattern = new RegExp('\\[([^\\]\\n]+)\\]\\(([^)\\s]+)\\)|(' + URL_PART + ')|(' + PATH_PART + ')', 'gi');
    let last = 0;
    for (const match of text.matchAll(pattern)) {
      let [whole, label, target, url, path] = match;
      let tail = '';
      if (url) {  // a sentence's closing punctuation is not part of the address
        const cut = /[.,;:!?)\]]+$/.exec(url);
        if (cut) { tail = cut[0]; url = url.slice(0, -tail.length); }
      }
      if (match.index > last) parent.append(document.createTextNode(text.slice(last, match.index)));
      if (label) parent.append(docLink(label, target, task));
      else if (url) parent.append(docLink(url, url, task));
      else parent.append(docLink(path, path, task));
      if (tail) parent.append(document.createTextNode(tail));
      last = match.index + whole.length;
    }
    if (last < text.length) parent.append(document.createTextNode(text.slice(last)));
  }

  // Note prefixes the worklog adds, as a label for each activity entry.
  const NOTE_KINDS = {'check-in': 'Check-in', 'blocked': 'Blocked', 'done': 'Done', 'dropped': 'Dropped',
                      'released': 'Released', 'comment': 'Comment', 'reopened': 'Reopened'};

  function noteKind(text) {
    const match = /^\[([a-z-]+)\]\s*/i.exec(String(text || ''));
    if (match && NOTE_KINDS[match[1].toLowerCase()]) {
      return [NOTE_KINDS[match[1].toLowerCase()], String(text).slice(match[0].length)];
    }
    return ['Note', String(text || '')];
  }

  function formatTime(value) {
    const seconds = Number(value);
    if (!Number.isFinite(seconds) || seconds <= 0) return '—';
    const date = new Date(seconds * 1000);
    return Number.isNaN(date.getTime()) ? '—' : date.toLocaleString();
  }

  function notesFor(task) {
    return Array.isArray(task.notes) ? task.notes : [];
  }

  // A finished work item comes "partial" in the state (no messages, few notes, a short description and result:
  // a small first load, #2403). All of it comes from the route "task" when the user opens it; it is kept here.
  const taskDetails = new Map();  // num -> {key, task}
  const detailPending = new Set();
  const detailKey = task => [task.updated, task.notes_n, task.thread_n].join(':');

  // The work item with its loaded notes and messages, or as it is (still partial) when they are not loaded.
  function full(task) {
    if (!task || !task.partial) return task;
    const d = taskDetails.get(task.num);
    return d && d.key === detailKey(task) ? Object.assign({}, task, d.task, {partial: false}) : task;
  }

  async function loadDetail(num) {
    if (detailPending.has(num)) return;
    detailPending.add(num);
    try {
      const query = new URLSearchParams(window.location.search);
      query.set('num', String(num));
      const response = await fetch('task?' + query.toString(), {headers: {'Accept': 'application/json'}});
      if (!response.ok) return;
      const task = await response.json();
      const notes = Array.isArray(task.notes) ? task.notes : [];
      const thread = Array.isArray(task.thread) ? task.thread : [];
      taskDetails.set(num, {key: [task.updated, notes.length, thread.length].join(':'), task: {notes, thread, desc: task.desc, result: task.result}});
    } catch (error) {
      return;
    } finally {
      detailPending.delete(num);
    }
    keepView(() => { renderTasks(); renderPreview(); });
  }

  // The page searches the fields it has; the server searches all the text of partial work items.
  let serverHits = {q: '', nums: new Set(), others: {}, older: 0};
  let searchTimer = null;

  function matches(task, query) {
    return !query || searchText(task).includes(query) ||
      (!!task.partial && serverHits.q === query && serverHits.nums.has(task.num));
  }

  function searchServer() {
    window.clearTimeout(searchTimer);
    const query = search.value.trim().toLowerCase();
    if (!query) { serverHits = {q: '', nums: new Set(), others: {}, older: 0}; return; }
    searchTimer = window.setTimeout(async () => {
      try {
        const params = new URLSearchParams(window.location.search);
        params.set('q', query);
        params.set('statuses', [...shownStatuses].sort().join(','));
        const response = await fetch('search?' + params.toString(), {headers: {'Accept': 'application/json'}});
        if (!response.ok) return;
        const data = await response.json();
        if (search.value.trim().toLowerCase() !== query) return;  // the user typed on
        serverHits = {q: query, nums: new Set(Array.isArray(data.nums) ? data.nums : []),
          others: data.others && typeof data.others === 'object' ? data.others : {}, older: Number(data.older) || 0};
        keepView(renderTasks);
      } catch (error) { /* the page's own search stays */ }
    }, 300);
  }

  function latestStatus(task) {
    const notes = notesFor(task);
    if (task.status === 'claimed' && task.progress) return task.progress;
    if (['done', 'blocked'].includes(task.status) && task.result) return task.result;
    if (notes.length) return notes[notes.length - 1].text;
    return task.progress || task.result || 'No status message yet.';
  }

  function field(label, value, wide = false) {
    const wrapper = node('div', wide ? 'field wide' : 'field');
    wrapper.append(node('span', 'field-label', label), node('span', 'field-value', value || '—'));
    return wrapper;
  }

  function threadFor(task) {
    return Array.isArray(task.thread) ? task.thread : [];
  }

  // One-tap answers to a task that waits for the user (see "answer" in todo()).
  const QUICK = {
    ok: {label: 'OK', text: 'OK, go ahead.', title: 'Tell the agent you agree, so it continues'},
    done: {label: 'Done', text: 'Done: I ran the command. Please check the result and continue.',
           title: 'Tell the agent you ran the command'}
  };

  function todoItem(num) {
    for (const group of (currentState && currentState.todo) || []) {
      const item = (group.items || []).find(entry => entry.num === num);
      if (item) return item;
    }
    return null;
  }

  // A one-tap answer has no text box of its own: its optional note ("OK, but only
  // for X") is the text in the work item's one reply box (its draft 'task:N' when
  // the box is not on the page). Empty: the button sends just its canned text.
  function replyText(num) {
    const f = replyForms.get(num);
    return f ? f.textarea.value : (drafts.get('task:' + num) || '');
  }

  function clearReply(num) {
    const f = replyForms.get(num);
    if (f) f.textarea.value = '';
    clearDraft('task:' + num);
  }

  function quickButton(num, owner, answer, onStatus) {
    const quick = QUICK[answer];
    const button = node('button', 'reply-submit quick-answer', quick.label);
    button.type = 'button';
    button.title = quick.title + ' (sends: "' + quick.text + '", then the text in the reply box of #' + num + ' if any)';
    button.disabled = !owner || replyPending.has(num);
    button.addEventListener('click', async event => {
      event.preventDefault();
      event.stopPropagation();
      const note = replyText(num).trim();
      const text = note ? quick.text + ' ' + note : quick.text;
      if (overLimit(text)) {  // the note is too long: keep it, send nothing
        replyFeedback.set(num, {kind: 'error', text: limitText(text)});
        if (onStatus) onStatus(replyFeedback.get(num));
        return;
      }
      button.disabled = true;
      replyPending.add(num);
      try {
        const response = await fetch('reply' + window.location.search, {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({task: num, text: text})
        });
        const data = await readJson(response);
        if (!response.ok || !data.ok) throw new Error(data.text || ('Reply request returned HTTP ' + response.status));
        replyFeedback.set(num, {kind: 'success', text: '"' + text + '" sent to ' + owner + '.'});
        if (note) clearReply(num);
      } catch (error) {
        replyFeedback.set(num, {kind: 'error', text: quick.label + ' failed: ' +
          (error instanceof Error ? error.message : String(error))});
      } finally {
        replyPending.delete(num);
        if (onStatus) onStatus(replyFeedback.get(num));
        await refresh();
      }
    });
    return button;
  }

  const replyForms = new Map();  // task num -> the reply form, made once and then updated in place

  function replyForm(task) {
    let f = replyForms.get(task.num);
    if (!f) {
      const form = node('form', 'reply-form');
      const textarea = node('textarea');
      textarea.name = 'reply';
      textarea.required = true;
      textarea.setAttribute('aria-label', 'Reply about work item #' + task.num);
      const label = draftBox('task:' + task.num, textarea);
      textarea.addEventListener('input', () => {
        replyFeedback.delete(task.num);
        // Do not cut a long paste: show the count and stop the send until it is short enough.
        if (!f.status || !f.submit) return;
        const over = overLimit(textarea.value);
        f.submit.disabled = over || replyPending.has(task.num);
        if (over) {
          f.status.textContent = limitText(textarea.value);
          f.status.className = 'reply-status error';
        } else if (f.status.classList.contains('error')) {
          f.status.textContent = '';
          f.status.className = 'reply-status';
        }
      });
      const actions = node('div', 'reply-actions');
      form.append(textarea, label, actions);
      f = {form: form, textarea: textarea, actions: actions, submit: null, status: null};
      form.addEventListener('submit', event => {
        event.preventDefault();
        void sendReply(task, f);
      });
      replyForms.set(task.num, f);
    }
    // Only attributes and the buttons change: the text box keeps its text, focus and cursor.
    // No owner: the text is a comment, stored on the work item for whoever picks it up.
    // Done or dropped: the reply reopens the work item (see sendReply).
    const finished = isFinished(task);
    const placeholder = finished ? 'Say what is not finished; the work item goes back to open…' :
      task.owner ? 'Write a reply for ' + task.owner + '…' :
      'Comment on this work item — whoever picks it up sees it…';
    if (f.textarea.placeholder !== placeholder) f.textarea.placeholder = placeholder;
    const pending = replyPending.has(task.num);
    if (f.textarea.disabled !== pending) f.textarea.disabled = pending;
    const submit = node('button', 'reply-submit',
      finished ? (pending ? 'Reopening…' : 'Reopen and send') :
      pending ? (task.owner ? 'Sending…' : 'Saving…') : (task.owner ? 'Send reply' : 'Add comment'));
    submit.type = 'submit';
    submit.disabled = pending || overLimit(f.textarea.value);
    const feedback = replyFeedback.get(task.num);
    const status = node('p', 'reply-status' + (feedback ? ' ' + feedback.kind : ''));
    status.setAttribute('aria-live', 'polite');
    status.textContent = pending ? pendingText(task) :
      (feedback ? feedback.text : finished ? REOPEN_HINT : (task.owner ? 'The assigned agent is notified immediately.' :
        'The comment is saved on the work item; no agent is notified.'));
    if (!feedback && !replyPending.has(task.num) && overLimit(f.textarea.value)) {
      status.textContent = limitText(f.textarea.value);
      status.className = 'reply-status error';
    }
    const buttons = [submit];
    const quick = todoItem(task.num);
    if (finished) {
      // No one-tap answers on a finished work item: they would reopen it.
    } else if (quick && quick.answered && !feedback && !replyPending.has(task.num)) {
      status.textContent = 'You answered ' + formatTime(quick.answered.at) + '. ' +
        (quick.ack ? quick.ack.by + ' replied ' + formatTime(quick.ack.at) + '.' : 'Waiting for the agent.');
    } else if (quick && (quick.replies || []).length) {
      // The replies it asks for, not the general Done (#1772); with commands, they follow the last command.
      if (!(quick.commands || []).length) buttons.push(...replyButtons(task.num, null));
    } else if (quick && QUICK[quick.answer]) {
      buttons.push(quickButton(task.num, task.owner, quick.answer, null));
    }
    if (!finished && task.focus_agent) buttons.push(...focusControls(task, f, status));
    buttons.push(status);
    if (!finished) buttons.push(dropButton(task, status));
    f.actions.replaceChildren(...buttons);
    f.submit = submit;
    f.status = status;
    return f.form;
  }

  // Focus (harness/focus.py): the agent answers the user first about this work item.
  function focusOf(num) {
    const all = (currentState && currentState.focus) || {};
    for (const agent of Object.keys(all)) if (all[agent].task === num) return Object.assign({agent: agent}, all[agent]);
    return null;
  }

  function activityOf(agent) {
    return ((currentState && currentState.activity) || {})[agent] || null;
  }

  function clock(seconds) {
    return new Date(Number(seconds) * 1000).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'});
  }

  async function focusPost(fields, status, done) {
    try {
      const response = await fetch('focus' + window.location.search, {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(fields)
      });
      const data = await readJson(response);
      if (!response.ok || !data.ok) throw new Error(data.text || ('HTTP ' + response.status));
      status.textContent = data.text || done;
      status.className = 'reply-status success';
    } catch (error) {
      status.textContent = 'Failed: ' + (error instanceof Error ? error.message : String(error));
      status.className = 'reply-status error';
    }
    await refresh();
  }

  function focusControls(task, f, status) {
    const agent = task.focus_agent;
    const out = [];
    const focus = focusOf(task.num);
    if (focus && focus.agent === agent) {
      out.push(node('span', 'reply-status success', '🎯 ' + agent + ' answers ' + focus.by + ' first, since ' +
        clock(focus.since) + ', until ' + clock(focus.until)));
      const end = node('button', 'reply-submit', 'End focus');
      end.type = 'button';
      end.title = agent + ' goes back to its other work; held worklog messages are delivered';
      end.addEventListener('click', () => void focusPost({agent: agent, off: true}, status, 'Focus ended.'));
      out.push(end);
    } else if (!replyPending.has(task.num)) {
      const talk = node('button', 'reply-submit', 'Talk to ' + agent + ' now');
      talk.type = 'button';
      talk.title = 'Send the reply, and ' + agent + ' answers you first about #' + task.num +
        ': its other worklog messages and new work wait until the focus ends (30 min after your last message)';
      talk.disabled = overLimit(f.textarea.value);
      talk.addEventListener('click', () => {
        if (f.textarea.value.trim()) void sendReply(task, f, true);
        else void focusPost({agent: agent, task: task.num}, status, 'Focus started.');
      });
      out.push(talk);
    }
    const act = activityOf(agent);
    if (act && act.tool_since && Date.now() / 1000 - act.tool_since > 60) {
      out.push(node('span', 'reply-status', agent + ' is busy in a tool call since ' + clock(act.tool_since) +
        ': it reads your message when the call ends.'));
      const stop = node('button', 'drop-task', 'Interrupt and answer');
      stop.type = 'button';
      stop.title = 'Stop the running turn of ' + agent + ' (the session is kept), so it reads your message now';
      stop.addEventListener('click', () => {
        if (window.confirm('Interrupt the running turn of ' + agent + '? The session is kept.')) {
          void focusPost({agent: agent, interrupt: true}, status, 'Interrupted.');
        }
      });
      out.push(stop);
    }
    return out;
  }

  function dropButton(task, status) {
    const button = node('button', 'drop-task', dropPending.has(task.num) ? 'Dropping…' : 'Drop work item');
    button.type = 'button';
    button.disabled = dropPending.has(task.num);
    button.title = 'Drop #' + task.num + (task.owner ? ' and tell ' + task.owner + ' to stop work on it' : '');
    button.addEventListener('click', () => void dropTask(task, button, status));
    return button;
  }

  async function dropTask(task, button, status) {
    const reason = window.prompt('Drop #' + task.num + ' "' + (task.title || '') + '"?\n' +
      (task.owner ? task.owner + ' is told to stop work on it.\n' : '') + 'Reason (optional):', '');
    if (reason === null) return;
    dropPending.add(task.num);
    button.disabled = true;
    button.textContent = 'Dropping…';
    status.textContent = 'Dropping #' + task.num + '…';
    status.className = 'reply-status';
    try {
      const response = await fetch('drop' + window.location.search, {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({task: task.num, reason: reason.trim()})
      });
      const data = await readJson(response);
      if (!response.ok || !data.ok) throw new Error(data.text || ('Drop request returned HTTP ' + response.status));
      replyFeedback.set(task.num, {kind: 'success', text: '#' + task.num + ' dropped' + (task.owner ? '; ' + task.owner + ' was told.' : '.')});
      dropPending.delete(task.num);
      await refresh();
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      replyFeedback.set(task.num, {kind: 'error', text: 'Drop failed: ' + message});
      status.textContent = 'Drop failed: ' + message;
      status.className = 'reply-status error';
    } finally {
      dropPending.delete(task.num);
      button.disabled = false;
      button.textContent = 'Drop work item';
    }
  }

  const REOPEN_HINT = 'The work item goes back to open; its agent gets your reply.';

  function isFinished(task) { return ['done', 'dropped'].includes(task.status); }

  function pendingText(task) {
    if (isFinished(task)) return 'Reopening #' + task.num + '…';
    return task.owner ? 'Sending to the assigned agent…' : 'Saving the comment on the work item…';
  }

  async function sendReply(task, f, focus) {
    task = findTask(task.num) || task;  // the form is made once: use the latest state, not the first task
    const num = task.num;
    const text = f.textarea.value.trim();
    if (!text) {
      f.status.textContent = isFinished(task) ? 'Write what is not finished before you reopen.' :
        task.owner ? 'Write a reply before sending.' : 'Write a comment before saving.';
      f.status.className = 'reply-status error';
      return;
    }
    if (overLimit(text)) {
      f.status.textContent = limitText(text) + ' Your text is kept.';
      f.status.className = 'reply-status error';
      return;
    }
    replyPending.add(num);
    replyFeedback.delete(num);
    f.submit.disabled = true;
    const finished = isFinished(task);
    f.submit.textContent = finished ? 'Reopening…' : task.owner ? 'Sending…' : 'Saving…';
    f.status.textContent = pendingText(task);
    f.status.className = 'reply-status';
    try {
      const response = await fetch('reply' + window.location.search, {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(focus ? {task: num, text: text, focus: true} : {task: num, text: text})
      });
      const data = await readJson(response);
      if (!response.ok || !data.ok) throw new Error(data.text || ('Reply request returned HTTP ' + response.status));
      f.textarea.value = '';
      clearDraft('task:' + num);
      if (data.reopened) {
        // Show the new status now; the next state refresh confirms it.
        task.status = data.status || 'open';
        task.owner = '';
        replyFeedback.set(num, {kind: 'success', text: '#' + num + ' reopened' +
          (data.agent ? '; ' + data.agent + ' got your reply.' : '; your reply is a note on it.')});
      } else {
        replyFeedback.set(num, {kind: 'success', text: task.owner ? 'Reply sent to the assigned agent.' :
          'Comment saved on #' + num + '.'});
      }
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      replyFeedback.set(num, {kind: 'error', text: (finished ? 'Reopen' : task.owner ? 'Reply' : 'Comment') + ' failed: ' + message +
        ' (your text is kept)'});
    } finally {
      replyPending.delete(num);
      await refresh();
    }
  }

  const sectionEls = new Map();   // 'num:key' -> the section element, made once

  function section(task, key, title, openByDefault, ...content) {
    const id = task.num + ':' + key;
    let details = sectionEls.get(id);
    if (!details) {
      details = node('details', 'section');
      details.dataset.section = key;
      remember(details, 'task:' + id, openByDefault);
      if (task.num === previewNum && key !== 'information') setQuiet(details, true);
      sectionEls.set(id, details);
    }
    const summary = node('summary', 'section-title');
    summary.append(node('span', 'disclosure', '▶'), node('span', '', title));
    reconcile(details, [summary, ...content]);
    return details;
  }

  const taskEls = new Map();  // task num -> {el, body, sig}: made once, changed only when the task changes

  function taskNode(task) {
    task = full(task);
    const sig = JSON.stringify([task, todoItem(task.num), termEnabled, termBacklog.filter(entry => entry.num === task.num),
      termHostList, replyFeedback.get(task.num) || null,
      replyPending.has(task.num), dropPending.has(task.num), focusOf(task.num), activityOf(task.focus_agent)]);
    let t = taskEls.get(task.num);
    if (t && t.sig === sig) return t.el;
    if (!t) {
      const details = node('details', 'task');
      details.id = 'task-' + task.num;
      remember(details, 'task:' + task.num, false, open => {
        if (open && full(findTask(task.num) || {}).partial) void loadDetail(task.num);
        // Closed: a #task-N in the address does not open it again at the next reload.
        if (!open && window.location.hash === '#task-' + task.num) {
          history.replaceState(null, '', window.location.pathname + window.location.search);
        }
      });
      t = {el: details, body: node('div', 'task-body'), sig: ''};
      taskEls.set(task.num, t);
    }
    const summary = node('summary');
    const heading = node('div', 'task-heading');
    const knownStatus = ['open', 'claimed', 'blocked', 'done', 'dropped'].includes(task.status) ? task.status : 'other';
    heading.append(
      node('span', 'status ' + knownStatus, task.status || 'unknown'),
      node('span', 'task-title', '#' + task.num + ' ' + (task.title || '(untitled)'))
    );
    if (task.status === 'open') {
      heading.append(task.waiting ? node('span', 'waiting', 'waiting: ' + task.waiting) : node('span', 'ready', 'ready'));
    } else if (task.deferred) heading.append(node('span', 'deferred', 'deferred until ' + task.deferred));
    summary.append(heading, node('span', 'priority', 'Priority ' + task.prio));
    summary.append(node('p', 'latest', latestStatus(task)));

    const sections = [];
    sections.push(section(task, 'description', 'Description', false,
      richText(task.desc || 'No description.', 'description', task.num)));
    if (task.result) {
      sections.push(section(task, 'result', 'Status report', false,
        node('p', 'section-hint', 'What the owner wrote when it last finished or blocked this work item.'),
        richText(task.result, 'description', task.num, (todoItem(task.num) || {}).commands)));
    }
    sections.push(section(task, 'reply',
      isFinished(task) ? 'Reopen with a reply' : (task.owner ? 'Reply' : 'Comment') + ' or drop',
      !!drafts.get('task:' + task.num), replyForm(task)));  // a saved draft: open the reply

    // Notes and task messages in one timeline, the most recent on top.
    const timeline = notesFor(task).map(note => ({at: note.at, kind: 'note', note}))
      .concat(threadFor(task).map(message => ({at: message.at, kind: 'message', message})))
      .sort((a, b) => (Number(b.at) || 0) - (Number(a.at) || 0));
    const entries = [];
    const count = task.partial ? (task.notes_n || 0) + (task.thread_n || 0) : timeline.length;
    if (task.partial) {
      if (t.el.open || task.num === previewNum) void loadDetail(task.num);
      entries.push(empty('Loading ' + (task.notes_n || 0) + ' log entries and ' + (task.thread_n || 0) + ' messages…'));
    } else if (!timeline.length) {
      entries.push(empty('No notes or messages for this work item.'));
    } else {
      const list = node('ol', 'notes');
      timeline.forEach(entry => {
        if (entry.kind === 'note') {
          const [kind, text] = noteKind(entry.note.text);
          const item = node('li', 'note');
          const meta = node('div', 'note-meta');
          meta.append(node('span', 'entry-kind log', 'Log · ' + kind),
            document.createTextNode(' ' + (entry.note.by || 'Unknown agent') + ' · ' + formatTime(entry.note.at)));
          item.append(meta, richText(text, 'note-text', task.num));
          list.append(item);
        } else {
          const item = node('li', 'note thread-message');
          const meta = node('div', 'note-meta');
          meta.append(node('span', 'entry-kind message', 'Message'),
            document.createTextNode(' ' + (entry.message.sender || 'Unknown sender') + ' → ' +
              (entry.message.to || 'Unknown recipient') + ' · ' + formatTime(entry.message.at)));
          item.append(meta, richText(entry.message.text, '', task.num));
          list.append(item);
        }
      });
      entries.push(list);
    }
    sections.push(section(task, 'timeline', 'Activity · ' + count, false,
      node('p', 'section-hint', 'Newest first. Log: what agents recorded on the work item (check-ins, notes, ' +
        'status changes). Message: sent between you and the agents; use Reply to add one.'),
      ...entries));

    const fields = node('div', 'fields');
    fields.append(
      field('Topic', task.topic_path || task.topic || 'Unassigned'),
      field('Owner', task.owner || 'Unclaimed'),
      field('Created by', task.created_by),
      field('Depends on', (task.after || []).map(num => '#' + num).join(', ') || 'None'),
      field('Not before', task.deferred || 'None'),
      field('Files', task.files, true),
      field('Created', formatTime(task.created)),
      field('Updated', formatTime(task.updated)),
      field('Last check-in', formatTime(task.checkin_at))
    );
    sections.push(section(task, 'information', 'Information', false, fields));
    reconcile(t.body, sections);
    reconcile(t.el, [summary, t.body]);
    t.sig = sig;
    return t.el;
  }

  function searchText(task) {
    task = full(task);
    const notes = notesFor(task).map(note => [note.by, note.text]);
    const thread = threadFor(task).map(message => [message.sender, message.to, message.text]);
    return [
      task.num, task.title, task.desc, task.topic, task.topic_path, task.files, task.status, task.owner,
      task.created_by, task.progress, task.result, task.after, notes, thread
    ].flat(3).join(' ').toLowerCase();
  }

  const panelSigs = new Map();  // panel -> the data it shows now

  // True when the panel's data changed since it was drawn (then it is drawn again).
  function changed(panel, data) {
    const sig = JSON.stringify(data);
    if (panelSigs.get(panel) === sig) return false;
    panelSigs.set(panel, sig);
    return true;
  }

  // counts: the number of work items per status, from the server (data.counts: also the statuses not loaded).
  function statusCounts(tasks) {
    const c = currentState && currentState.counts;
    if (c && typeof c === 'object') return c;
    const counts = {total: tasks.length, waiting: tasks.filter(task => task.status === 'open' && task.waiting).length};
    STATUSES.forEach(s => { counts[s] = tasks.filter(task => task.status === s).length; });
    return counts;
  }

  function renderStats(tasks) {
    const counts = statusCounts(tasks);
    if (!changed('stats', [counts, [...shownStatuses].sort(), missingStatuses()])) return;
    const stats = document.getElementById('stats');
    const labels = [['total', 'Total'], ['open', 'Open'], ['claimed', 'Claimed'], ['blocked', 'Blocked'], ['done', 'Done'], ['dropped', 'Dropped']];
    stats.replaceChildren();
    labels.forEach(([key, label]) => {
      const count = Number(counts[key]) || 0;
      const card = node('button', 'stat' + (key === 'total' ? '' : ' status-chip'));
      card.type = 'button';
      card.dataset.status = key;
      if (key === 'total') {
        const all = STATUSES.every(s => shownStatuses.has(s));
        card.title = all ? 'Show the default statuses (open and blocked)' : 'Show all statuses';
      } else {
        card.setAttribute('aria-pressed', shownStatuses.has(key) ? 'true' : 'false');
        card.title = (shownStatuses.has(key) ? 'Hide ' : 'Show ') + label.toLowerCase() + ' work items';
        if (missingStatuses().includes(key)) card.title += ' (loading)';
      }
      card.append(node('span', 'stat-value', count), node('span', 'stat-label', label));
      if (key === 'open') {
        // Ready: agents can take it now. Waiting: deferred, after unfinished items, for a person, or passed.
        const waiting = Number(counts.waiting) || 0;
        card.append(node('span', 'stat-sub', (count - waiting) + ' ready, ' + waiting + ' waiting'));
        card.title += '. Ready: agents can take it now. Waiting: deferred, after unfinished work items, ' +
          'for a person, or every agent passed.';
      }
      card.addEventListener('click', () => toggleStatus(key));
      stats.append(card);
    });
  }

  // The worklog coordinator card (snapshot "coordinator", data/wlcoord/metrics.jsonl): one line of its numbers.
  function renderCoord(m) {
    const section = document.getElementById('coord');
    if (!changed('coord', [m])) return;
    section.replaceChildren();
    section.hidden = !m || m.at === undefined;
    if (section.hidden) return;
    const num = v => (v === null || v === undefined) ? '–' : String(Math.round(v * 10) / 10);
    const item = (label, value, bad, title) => {
      const span = node('span', bad ? 'coord-bad' : '');
      span.append(label + ' ', node('span', 'coord-value', value));
      if (title) span.title = title;
      section.append(span);
    };
    section.append(node('span', 'coord-title', 'Coordinator'));
    item('last tick', formatTime(m.at) + (m.stale ? ' (not running)' : ''), m.stale,
      'The coordinator ticks each minute (wlcoord.timer).');
    item('open', num(m.open) + ' (24 h ago ' + num(m.open_24h_ago) + ', 7 d ago ' + num(m.open_7d_ago) + ')', false);
    item('ready, no agent', num(m.ready_unassigned), m.ready_unassigned > 0,
      'Ready work items that no agent on this machine takes; oldest ' + num(m.oldest_ready_min) + ' min.');
    item('idle agents with ready work', num(m.agents_idle_with_ready) + ' (' + num(m.idle_with_ready_min_24h)
      + ' min in 24 h)', m.agents_idle_with_ready > 0 && m.assigned_unacked === 0,
      'Usually a dispatch that is not acked yet: ' + num(m.assigned_unacked) + ' now.');
    item('stall h', num(m.stall_hours) + ' (max 24 h ' + num(m.stall_hours_max_24h) + ')', m.stall_hours > 0,
      'Time over the progress prompt limit, summed over all claims.');
    item('first agent', num(m.ttfa_median_min_24h) + ' min', false, 'Median time to first agent, last 24 h.');
    item('ack', num(m.ack_median_min) + ' min', false, 'Median dispatch ack time, last 50 acks.');
    item('busy subagents', num(m.busy_subagents), false);
  }

  function renderTodo(groups) {
    const nums = groups.flatMap(group => (group.items || []).map(item => item.num));
    if (!changed('todo', [groups, nums.map(num => replyFeedback.get(num) || null),
      nums.map(num => replyPending.has(num)), termEnabled, termBacklog, termHostList, passkeyEpoch, answerEpoch])) return;
    const section = document.getElementById('todo');
    const container = document.getElementById('todo-groups');
    const panels = [];
    const total = groups.reduce((sum, group) => sum + group.items.length, 0);
    const answered = groups.filter(group => group.key === 'answered').reduce((sum, group) => sum + group.items.length, 0);
    const waiting = total - answered;
    todoTotal = total;
    showTodoSection();
    document.getElementById('todo-count').textContent = waiting + (waiting === 1 ? ' work item waits' : ' work items wait') +
      ' for you' + (answered ? ' · ' + answered + ' answered' : '');
    groups.forEach(group => {
      const details = node('details', 'todo-group');
      remember(details, 'todo:' + group.key, false, () => keepView(packTodo));  // its height changed: balance the columns again
      const summary = node('summary');
      summary.append(node('span', 'disclosure', '▶'), node('span', '', group.title),
        node('span', 'topic-total', String(group.items.length)));
      const list = node('ul', 'todo-items');
      group.items.forEach(item => {
        if (answerIsHidden(item.num, null)) return;  // answered just now (#2704)
        const li = node('li', 'todo-item');
        const line = node('div', 'todo-action');
        const link = node('a', '', '#' + item.num);
        link.href = '#task-' + item.num;
        link.title = 'Open the work item with its full status, notes and messages';
        link.addEventListener('click', event => { event.preventDefault(); showTask(item.num); });
        line.append(link);
        if (item.topic) line.append(document.createTextNode(' '), node('span', 'todo-topic', item.topic_path || item.topic));
        linkify(line, ' ' + item.action, item.num);
        li.title = item.reason;
        li.append(line, node('div', 'todo-meta', (item.title || '') + ' · ' + (item.owner || 'no owner')));
        // A command that ran OK with passkey (#2696) has no block: only the others wait for the user.
        const ran = item.ran || [];
        if (item.commands && item.commands.length) item.commands.forEach((text, i) => { if ((!ran.includes(i) || passkeyKeep(item.num, text)) && !answerIsHidden(item.num, text)) li.append(commandBlock(text, item.num, i)); });
        else if (item.command) li.append(copyBlock(item.command, item.num));
        // Sudo commands in the sentences of the reason, that no command block has (#2674, sudo_mentions() on the server).
        if (termEnabled) (item.sudo_more || []).filter(c => !(item.ran_commands || []).includes(c) || passkeyKeep(item.num, c)).forEach(c => {
          const row = node('div', 'copy-block');
          const entry = termBacklog.find(e => e.num === item.num && e.host);
          row.append(node('code', '', c), ...passkeyControls(c, item.num, () => entry ? entry.host : '', 'todo'));
          const failed = failureLine(item.num, c, 'todo');
          if (failed) row.append(failed);
          li.append(row);
        });
        if (item.answered) {
          // The user acted: show that (and the agent's answer) instead of the buttons again.
          const done = node('div', 'todo-answered');
          done.append(node('div', '', '✔ You answered ' + formatTime(item.answered.at) + ': “' +
            String(item.answered.text).slice(0, 160) + '”'));
          done.append(item.ack
            ? node('div', 'todo-ack', '↩ ' + item.ack.by + ' ' + formatTime(item.ack.at) + ': ' + String(item.ack.text).slice(0, 200))
            : node('div', 'todo-wait', 'Waiting for ' + (item.owner || 'the agent') + ' to answer.'));
          li.append(done);
        } else {
          // Short buttons: Reply opens the work item's reply box (there: Send, or "Talk to <agent> now"
          // for focus); OK / Done (if the item asks for one) send their canned answer at once.
          const row = node('div', 'todo-answer');
          const feedback = replyFeedback.get(item.num);
          const note = node('span', 'reply-status' + (feedback ? ' ' + feedback.kind : ''), feedback ? feedback.text : '');
          const reply = node('button', 'reply-submit', 'Reply');
          reply.type = 'button';
          reply.title = 'Open #' + item.num + ' and its reply box (there you can also ask the agent to answer you first)';
          reply.addEventListener('click', () => {
            showTask(item.num);
            const f = replyForms.get(item.num);
            if (f) f.textarea.focus();
          });
          row.append(reply);
          const replies = (item.replies || []).length && !(item.commands || []).length ? replyButtons(item.num, result => {
            if (result) { note.textContent = result.text; note.className = 'reply-status ' + result.kind; }
          }) : [];
          row.append(...replies);  // with commands, they follow the last command (commandBlock)
          if (!(item.replies || []).length && QUICK[item.answer]) {
            row.append(quickButton(item.num, item.owner, item.answer, result => {
              if (result) { note.textContent = result.text; note.className = 'reply-status ' + result.kind; }
            }));
          }
          row.append(note);
          li.append(row);
        }
        list.append(li);
      });
      details.append(summary, list);
      panels.push(details);
    });
    todoPanels = panels;
    packTodo();
  }

  // The to-do panels in columns of about the same length: as many columns of at
  // least 320 px as fit; the panels go, tallest first, each into the shortest column.
  const TODO_MIN_COLUMN = 320;
  const TODO_GAP = 12;
  let todoPanels = [];
  let todoTotal = 0;  // the work items in "Work items for you"

  // The section shows when work items wait for the user or the preview (in the section) has a work item.
  function showTodoSection() {
    document.getElementById('todo').hidden = !todoTotal && previewNum === null;
  }

  function packTodo() {
    const container = document.getElementById('todo-groups');
    if (!todoPanels.length) { container.replaceChildren(); return; }
    const width = container.clientWidth || TODO_MIN_COLUMN;
    const count = Math.max(1, Math.min(todoPanels.length, Math.floor((width + TODO_GAP) / (TODO_MIN_COLUMN + TODO_GAP))));
    // Measure each panel at the column width, in one column.
    const measure = node('div', 'todo-col');
    measure.style.width = ((width - TODO_GAP * (count - 1)) / count) + 'px';
    measure.style.flex = 'none';
    container.replaceChildren(measure);
    todoPanels.forEach(panel => measure.append(panel));
    const heights = new Map(todoPanels.map(panel => [panel, panel.offsetHeight]));
    const columns = Array.from({length: count}, () => ({el: node('div', 'todo-col'), height: 0}));
    todoPanels.slice().sort((a, b) => heights.get(b) - heights.get(a)).forEach(panel => {
      const shortest = columns.reduce((low, column) => column.height < low.height ? column : low);
      shortest.el.append(panel);
      shortest.height += heights.get(panel) + TODO_GAP;
    });
    container.replaceChildren(...columns.map(column => column.el));
  }

  // A new width can fit more or fewer columns.
  let packTimer = null;
  window.addEventListener('resize', () => {
    window.clearTimeout(packTimer);
    packTimer = window.setTimeout(() => keepView(packTodo), 150);
  });

  // The preview panel, below "Work items for you": a work item link (a to-do "#N",
  // a #task-N link, the #task-N address) shows the work item there, not in the list.
  // The work item has one element (taskNode) and one reply form: while it is in the
  // preview, that element moves into the panel and the list shows a short line in
  // its place. It moves only when the user opens, changes or closes the preview,
  // never at a live update. The preview's open sections are not stored.
  const PREVIEW_KEY = 'worklog-preview';
  const previewPanel = document.getElementById('preview');
  const previewBody = document.getElementById('preview-body');
  const previewNext = document.getElementById('preview-next');
  let previewNum = null;   // the work item in the preview, or null
  let previewTask = null;  // its last data: kept when it goes from the state
  const placeholders = new Map();  // num -> the line in the list while it is in the preview

  function storedPreview() {
    try {
      const value = Number(localStorage.getItem(PREVIEW_KEY));
      return Number.isInteger(value) && value > 0 ? value : null;
    } catch (err) { return null; }
  }

  function setHash(num) {
    const base = window.location.pathname + window.location.search;
    const want = num === null ? '' : '#task-' + num;
    if (window.location.hash !== want) history.replaceState(null, '', base + want);
  }

  function stateTask(num) {
    return (currentState && Array.isArray(currentState.tasks) ? currentState.tasks : []).find(t => t.num === num) || null;
  }

  // Work items of statuses that are not loaded, got alone (route "task") for a #task-N link or the preview.
  const extraTasks = new Map();  // num -> task

  function findTask(num) {
    return stateTask(num) || extraTasks.get(num) || null;
  }

  // Get one work item from the server. True when it is in the worklog.
  async function fetchTask(num) {
    try {
      const params = new URLSearchParams(window.location.search);
      params.set('num', String(num));
      const response = await fetch('task?' + params.toString(), {headers: {'Accept': 'application/json'}});
      if (!response.ok) { extraTasks.delete(num); return false; }
      extraTasks.set(num, await response.json());
      return true;
    } catch (error) {
      return extraTasks.has(num);
    }
  }

  // The work items that wait for the user, in the order of "Work items for you" (not the answered ones).
  function waitingNums() {
    return ((currentState && currentState.todo) || []).filter(group => group.key !== 'answered')
      .flatMap(group => (group.items || []).map(item => item.num));
  }

  function nextWaiting() {
    const nums = waitingNums();
    const at = nums.indexOf(previewNum);
    if (!nums.length || (at >= 0 && nums.length === 1)) return null;
    return nums[(at + 1) % nums.length];  // at -1 (not waiting): the first one
  }

  // The element in the list for a work item: the line "is open in the preview above" while it is there.
  function listNode(task) {
    if (task.num !== previewNum) return taskNode(task);
    let line = placeholders.get(task.num);
    if (!line) {
      line = node('div', 'preview-here');
      const link = node('a', '', '#' + task.num);
      link.href = '#task-' + task.num;
      link.addEventListener('click', event => {
        event.preventDefault();
        document.getElementById('todo').open = true;  // the preview is in it
        showPreviewPanel(true);
      });
      line.append(link, document.createTextNode(' is open in the preview above.'));
      placeholders.set(task.num, line);
    }
    return line;
  }

  function sectionDefault(id) {
    return id.endsWith(':reply') && !!drafts.get('task:' + id.split(':')[0]);
  }

  // The work item's element goes back to the list: closed, its sections as stored.
  function releasePreview(num) {
    const t = taskEls.get(num);
    if (t) setQuiet(t.el, false);
    sectionEls.forEach((el, id) => { if (Number(id.split(':')[0]) === num) setQuiet(el, isOpen('task:' + id, sectionDefault(id))); });
    changeOpen(stored => { delete stored['task:' + num]; });
  }

  function renderPreview() {
    showTodoSection();
    if (previewNum === null) { previewPanel.hidden = true; previewBody.replaceChildren(); return; }
    const task = findTask(previewNum) || previewTask;
    if (!task) return;
    previewTask = task;
    const el = taskNode(task);
    const t = taskEls.get(task.num);
    if (t) setQuiet(t.el, true);
    reconcile(previewBody, [el]);
    previewPanel.hidden = false;
    document.getElementById('preview-title').textContent = 'Preview · #' + task.num;
    const nums = waitingNums();
    const at = nums.indexOf(task.num);
    document.getElementById('preview-count').textContent = !nums.length ? 'No work items wait for you' :
      (at >= 0 ? (at + 1) + ' of ' + nums.length + ' waiting' : 'Not waiting for you · ' + nums.length + ' waiting');
    document.getElementById('preview-meta').textContent = 'Topic: ' + (task.topic_path || task.topic || 'Unassigned') +
      (findTask(task.num) ? '' : ' · This work item is no longer in the worklog.');
    const next = nextWaiting();
    previewNext.disabled = next === null;
    previewNext.title = next !== null ? 'Open #' + next + ', the next work item that waits for you' :
      (nums.length ? 'No other work item waits for you' : 'No work item waits for you');
  }

  // Show a work item in the preview. False when it is not in the worklog.
  // reveal: open "Work items for you" (the preview is in it) when it is closed.
  function showTask(num, scroll = true, reveal = true) {
    const task = findTask(num);
    if (!task && missingAny()) {
      // Its status may not be loaded (#2406): get it alone. True: the preview comes when it is there.
      void fetchTask(num).then(found => {
        if (found) showTask(num, scroll, reveal);
        else if (previewNum === null || previewNum === num) closePreview();
      });
      return true;
    }
    if (!task) return false;
    const old = previewNum;
    if (old !== null && old !== num) releasePreview(old);
    previewNum = num;
    previewTask = task;
    try { localStorage.setItem(PREVIEW_KEY, String(num)); } catch (err) { /* in memory only */ }
    setHash(num);
    renderTasks();  // the old one goes back to the list; the new one leaves a line there
    const t = taskEls.get(num);
    renderPreview();
    if (reveal) document.getElementById('todo').open = true;  // stored, as a user change
    if (old !== num) {
      sectionEls.forEach((el, id) => {
        if (Number(id.split(':')[0]) === num && !id.endsWith(':information')) setQuiet(el, true);
      });
    }
    if (t) {
      t.el.classList.add('flash');
      window.setTimeout(() => t.el.classList.remove('flash'), 2000);
    }
    if (scroll) showPreviewPanel(false);
    return true;
  }

  // Scroll only when the top of the preview is not in the view.
  function showPreviewPanel(always) {
    const top = previewPanel.getBoundingClientRect().top;
    if (always || top < 0 || top > window.innerHeight * 0.6) previewPanel.scrollIntoView({behavior: 'smooth', block: 'start'});
  }

  function closePreview() {
    const num = previewNum;
    previewNum = null;
    previewTask = null;
    try { localStorage.removeItem(PREVIEW_KEY); } catch (err) { /* nothing stored */ }
    setHash(null);
    if (num !== null) releasePreview(num);
    renderTasks();  // the work item goes back to the list
    renderPreview();
    return num;
  }

  // The old link behaviour: open the work item in the topic list and go to it.
  function showInList(num) {
    const task = findTask(num);
    if (!task) return;
    if (STATUSES.includes(task.status) && !shownStatuses.has(task.status)) {
      shownStatuses.add(task.status);
      saveStatuses();
    }
    if (missingStatuses().length) { void refresh().then(() => { if (!missingStatuses().length) showInList(num); }); return; }
    if (!stateTask(num) && !showOlder && isFinished(task)) { loadOlder().then(() => { if (stateTask(num)) showInList(num); }); return; }
    if (search.value && !matches(task, search.value.trim().toLowerCase())) search.value = '';
    // Open (and store as open) the topic list, the topic boxes, the work item and its reply.
    const ids = ['topics', 'task:' + num, 'task:' + num + ':reply'].concat(topicKeys(task).map(key => 'topic:' + key));
    changeOpen(stored => ids.forEach(id => { stored[id] = true; }));
    topicsPanel.open = true;
    renderStats(currentState.tasks);
    renderTasks();
    // The elements are made once: open the existing ones, too.
    topicKeys(task).forEach(key => { const group = topicGroups.get(key); if (group) group.el.open = true; });
    const made = taskEls.get(num);
    if (made) made.el.open = true;
    const reply = sectionEls.get(num + ':reply');
    if (reply) reply.open = true;
    const el = document.getElementById('task-' + num);
    if (!el) return;
    el.scrollIntoView({behavior: 'smooth', block: 'start'});
    el.classList.add('flash');
    window.setTimeout(() => el.classList.remove('flash'), 2000);
  }

  function initPreview() {
    document.getElementById('preview-close').addEventListener('click', () => closePreview());
    document.getElementById('preview-list').addEventListener('click', () => {
      const num = closePreview();
      if (num !== null) window.setTimeout(() => showInList(num), 0);  // after the quiet close
    });
    previewNext.addEventListener('click', () => {
      const next = nextWaiting();
      if (next !== null) keepView(() => showTask(next, false));
    });
    // In the preview the work item stays open: its title row does not close it.
    previewBody.addEventListener('click', event => {
      const summary = event.target.closest('summary');
      if (summary && summary.parentNode && summary.parentNode.classList.contains('task')) event.preventDefault();
    });
  }

  function hashTask() {
    const match = /^#task-(\d+)$/.exec(window.location.hash);
    return match ? Number(match[1]) : null;
  }

  function toggleStatus(key) {
    if (key === 'total') {
      const all = STATUSES.every(s => shownStatuses.has(s));
      shownStatuses.clear();
      (all ? DEFAULT_STATUSES : STATUSES).forEach(s => shownStatuses.add(s));
    } else if (shownStatuses.has(key)) {
      shownStatuses.delete(key);
    } else {
      shownStatuses.add(key);
    }
    saveStatuses();
    if (currentState) renderStats(Array.isArray(currentState.tasks) ? currentState.tasks : []);
    renderTasks();
    if (missingStatuses().length) void refresh();  // get the work items of the new chip
    else if (search.value.trim()) searchServer();  // the hits of the statuses not shown change
  }

  // True when the state has not all work items (some statuses are not loaded).
  function missingAny() {
    return STATUSES.some(s => !loadedStatuses.has(s));
  }

  function statusShown(task) {
    // A status outside the known set is shown only when every known status is shown.
    if (STATUSES.includes(task.status)) return shownStatuses.has(task.status);
    return STATUSES.every(s => shownStatuses.has(s));
  }

  function topicInfo(topic) {
    const topics = (currentState && currentState.topics) || {};
    const info = topics[String(topic || '').trim().toLowerCase()] || {};
    return {links: info.links || {}, notes: Array.isArray(info.notes) ? info.notes : []};
  }

  function safeUrl(url) {
    return /^https?:\/\//i.test(String(url || '')) ? String(url) : null;
  }

  // A link to a topic's web page, shown in the topic's title row.
  function linkChip(label, url) {
    const href = safeUrl(url);
    if (!href) return node('span');
    const link = node('a', 'topic-link', '↗ ' + label);
    link.href = href;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    link.title = href;
    link.addEventListener('click', event => event.stopPropagation());
    return link;
  }

  const topicFeedback = new Map();
  const topicEls = new Map();  // topic -> {el, linkForm, url, label, noteForm, textarea, actions, sig}

  function topicDetails(topic, info) {
    let a = topicEls.get(topic);
    if (!a) {
      const el = node('details', 'section topic-details');
      remember(el, 'topicdetails:' + topic);
      const linkForm = node('form', 'topic-link-form');
      const label = node('input');
      label.placeholder = 'Label (e.g. Dashboard)';
      label.maxLength = 60;
      const url = node('input');
      url.type = 'url';
      url.placeholder = 'https://…';
      url.required = true;
      const addLink = node('button', 'reply-submit', 'Add link');
      addLink.type = 'submit';
      linkForm.append(label, url, addLink);
      linkForm.addEventListener('submit', event => {
        event.preventDefault();
        void topicPost(topic, {link: url.value.trim(), label: label.value.trim()}, () => {
          url.value = '';
          label.value = '';
        });
      });
      const noteForm = node('form', 'reply-form');
      const textarea = node('textarea');
      textarea.maxLength = 4000;
      textarea.placeholder = 'Add a note for the ' + topic + ' topic…';
      const saved = draftBox('topic:' + topic, textarea);
      const actions = node('div', 'reply-actions');
      noteForm.append(textarea, saved, actions);
      noteForm.addEventListener('submit', event => {
        event.preventDefault();
        if (!textarea.value.trim()) return;
        void topicPost(topic, {note: textarea.value.trim()}, () => {
          textarea.value = '';
          clearDraft('topic:' + topic);
        });
      });
      a = {el: el, linkForm: linkForm, noteForm: noteForm, actions: actions, sig: ''};
      topicEls.set(topic, a);
    }
    const sig = JSON.stringify([info, topicFeedback.get(topic) || null]);
    if (a.sig === sig) return a.el;
    a.sig = sig;
    const summary = node('summary', 'section-title');
    summary.append(node('span', 'disclosure', '▶'),
      node('span', '', 'Topic details · ' + Object.keys(info.links).length + ' links · ' + info.notes.length + ' notes'));
    const parts = [summary, node('p', 'section-hint',
      'Web pages and notes for the whole topic, shared with every agent. Agents add links with: wl topic ' +
      topic + ' --link URL --label NAME')];
    if (Object.keys(info.links).length) {
      const links = node('ul', 'topic-links');
      Object.entries(info.links).forEach(([label, url]) => {
        const li = node('li');
        const href = safeUrl(url);
        const link = node('a', '', label);
        if (href) { link.href = href; link.target = '_blank'; link.rel = 'noopener noreferrer'; }
        const remove = node('button', 'link-remove', 'Remove');
        remove.type = 'button';
        remove.addEventListener('click', () => {
          if (window.confirm('Remove the link "' + label + '" from ' + topic + '?')) void topicPost(topic, {unlink: label});
        });
        li.append(link, node('span', 'note-meta', ' ' + url + ' '), remove);
        links.append(li);
      });
      parts.push(links);
    }
    parts.push(a.linkForm, a.noteForm);
    const addNote = node('button', 'reply-submit', 'Add note');
    addNote.type = 'submit';
    const feedback = topicFeedback.get(topic);
    a.actions.replaceChildren(addNote,
      node('p', 'reply-status' + (feedback ? ' ' + feedback.kind : ''), feedback ? feedback.text : ''));
    if (info.notes.length) {
      const list = node('ol', 'notes');
      info.notes.slice().reverse().forEach(note => {
        const item = node('li', 'note');
        const meta = node('div', 'note-meta');
        meta.append(node('span', 'entry-kind log', 'Topic note'),
          document.createTextNode(' ' + (note.by || 'Unknown') + ' · ' + formatTime(note.at)));
        item.append(meta, richText(note.text, 'note-text'));
        list.append(item);
      });
      parts.push(list);
    }
    reconcile(a.el, parts);
    return a.el;
  }

  async function topicPost(topic, fields, onSuccess) {
    try {
      const response = await fetch('topic' + window.location.search, {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(Object.assign({topic: topic}, fields))
      });
      const data = await readJson(response);
      if (!response.ok || !data.ok) throw new Error(data.text || ('Topic request returned HTTP ' + response.status));
      if (onSuccess) onSuccess();
      topicFeedback.set(topic, {kind: 'success', text: 'Saved.'});
    } catch (error) {
      topicFeedback.set(topic, {kind: 'error', text: 'Failed: ' + (error instanceof Error ? error.message : String(error)) +
        ' (your text is kept)'});
    }
    await refresh();
  }

  const topicGroups = new Map();  // topic path key -> {el, list, sig}: a topic's box in the task list

  // A work item's topic as a path, in parts: ['placeframe', 'app'] (topic app, below placeframe).
  function topicParts(task) {
    const path = String(task.topic_path || task.topic || '').trim();
    return path ? path.split('/').map(part => part.trim()).filter(Boolean) : [];
  }

  // The key of each topic box on the path of a work item's topic: ['placeframe', 'placeframe/app'].
  function topicKeys(task) {
    const parts = topicParts(task);
    if (!parts.length) return [''];
    return parts.map((part, i) => parts.slice(0, i + 1).join('/').toLowerCase());
  }

  // The topic tree of the work items: a box per top topic, with a box per subtopic inside it.
  // total: the work items in the topic and in all its subtopics.
  function topicTree(tasks) {
    const root = {children: new Map()};
    tasks.forEach(task => {
      const parts = topicParts(task);
      const keys = topicKeys(task);
      let at = root;
      keys.forEach((key, i) => {
        if (!at.children.has(key)) {
          at.children.set(key, {key: key, name: parts[i] || '', path: parts.slice(0, i + 1).join('/'),
            depth: i, tasks: [], children: new Map(), total: 0});
        }
        at = at.children.get(key);
        at.total += 1;
      });
      at.tasks.push(task);
    });
    return root;
  }

  function sortedTopics(map) {
    return [...map.values()].sort((a, b) => a.name.localeCompare(b.name));
  }

  function countText(n) {
    return n + (n === 1 ? ' work item' : ' work items');
  }

  function topicBox(topic) {
    let g = topicGroups.get(topic.key);
    if (!g) {
      const details = node('details', topic.depth ? 'topic subtopic' : 'topic');
      remember(details, 'topic:' + topic.key);
      g = {el: details, list: node('div', 'topic-tasks'), sig: ''};
      topicGroups.set(topic.key, g);
    }
    const info = topicInfo(topic.name);
    const own = topic.tasks.length;
    const sig = JSON.stringify([info.links, topic.total, own, topic.path]);
    let summary = g.el.firstChild && g.el.firstChild.tagName === 'SUMMARY' ? g.el.firstChild : null;
    if (!summary || g.sig !== sig) {
      summary = node('summary');
      summary.append(node('span', 'disclosure', '▶'), node('span', 'topic-name', topic.path || 'Unassigned'));
      Object.entries(info.links).forEach(([label, url]) => summary.append(linkChip(label, url)));
      const subs = topic.total - own;
      summary.append(node('span', 'topic-total', countText(topic.total) +
        (subs && own ? ' (' + own + ' here, ' + subs + ' in subtopics)' : '')));
      g.sig = sig;
    }
    const children = (topic.name ? [topicDetails(topic.name, info)] : [])
      .concat(topic.tasks.sort((a, b) => Number(a.num) - Number(b.num)).map(listNode))
      .concat(sortedTopics(topic.children).map(child => topicBox(child)));
    reconcile(g.list, children);
    reconcile(g.el, [summary, g.list]);
    return g.el;
  }

  function renderTasks() {
    if (!currentState) return;
    const tasks = Array.isArray(currentState.tasks) ? currentState.tasks : [];
    const query = search.value.trim().toLowerCase();
    // A task whose box holds the focus stays shown, so a status change does not take the box away.
    const active = document.activeElement;
    const holding = num => { const t = taskEls.get(num); return num !== previewNum && !!(t && active && t.el.contains(active)); };
    const visible = tasks.filter(task => holding(task.num) ||
      (statusShown(task) && matches(task, query)));
    const list = document.getElementById('topic-list');
    const noMatches = document.getElementById('no-matches');
    const total = Number(statusCounts(tasks).total) || tasks.length;
    const missing = missingStatuses();
    const others = query && serverHits.q === query ? Object.entries(serverHits.others)
      .filter(([status, n]) => n > 0 && !shownStatuses.has(status)).map(([status, n]) => n + ' ' + status) : [];
    document.getElementById('visible-count').textContent = visible.length + ' of ' + total + ' shown' +
      (missing.length ? ' · loading ' + missing.join(', ') + '…' : '') +
      (others.length ? ' · also ' + others.join(', ') + ' match: select the chip to show them' : '');
    noMatches.hidden = !(tasks.length && !visible.length);
    renderOlder(query);
    if (!tasks.length && !total) {
      list.replaceChildren(empty('No work items in this worklog.'));
      return;
    }
    const tops = sortedTopics(topicTree(visible).children);
    reconcile(list, tops.map(topic => topicBox(topic)));
  }

  // "Show older" (#2697): the number of old finished work items of the shown statuses that the state left
  // out, or with a search, the number of them that match it.
  function renderOlder(query) {
    const older = (currentState && currentState.older) || {};
    const left = Object.entries(older).filter(([status]) => shownStatuses.has(status)).reduce((n, [, k]) => n + (Number(k) || 0), 0);
    const hits = query && serverHits.q === query ? serverHits.older : 0;
    const box = document.getElementById('older-box');
    box.hidden = showOlder || !left || (!!query && !hits);
    document.getElementById('older-text').textContent = query
      ? hits + ' older finished work item' + (hits === 1 ? '' : 's') + ' (more than 48 hours old) also match.'
      : left + ' finished work item' + (left === 1 ? ' is' : 's are') + ' more than 48 hours old and not loaded.';
  }

  // Ask for the state with the old finished work items; done when the page has it (a refresh that runs
  // already asks again when it ends).
  async function loadOlder() {
    showOlder = true;
    document.getElementById('show-older').disabled = true;
    for (let i = 0; i < 50 && !(currentState && currentState.older_loaded); i++) {
      await refresh();
      if (!(currentState && currentState.older_loaded)) await new Promise(resolve => window.setTimeout(resolve, 200));
    }
  }

  // The panels in the page HTML: closed until the user opens them.
  const topicsPanel = document.getElementById('topics');

  function initPanels() {
    remember(document.getElementById('todo'), 'todo', false, () => keepView(packTodo));
    remember(topicsPanel, 'topics');
    remember(document.getElementById('side-agents'), 'side:agents', true);
    ['usage', 'leases', 'history'].forEach(name => remember(document.getElementById('side-' + name), 'side:' + name));
    const bulk = (id, fn) => document.getElementById(id).addEventListener('click', event => {
      event.preventDefault();  // a button in the summary: do not also toggle the list
      event.stopPropagation();
      keepView(fn);
    });
    bulk('collapse-all', collapseAll);
    bulk('expand-all', expandAll);
    document.getElementById('show-older').addEventListener('click', () => void loadOlder());
  }

  // Collapse all: forget the stored state of every topic and work item (closed is the default).
  function collapseAll() {
    changeOpen(stored => {
      Object.keys(stored).forEach(id => {
        if (/^(topic|topicdetails|task):/.test(id)) delete stored[id];
      });
      stored.topics = false;
    });
    topicGroups.forEach(g => { g.el.open = false; });
    topicEls.forEach(a => { a.el.open = false; });
    taskEls.forEach((t, num) => { if (num !== previewNum) t.el.open = false; });
    sectionEls.forEach((el, id) => { if (Number(id.split(':')[0]) !== previewNum) el.open = isOpen('task:' + id, sectionDefault(id)); });
    topicsPanel.open = false;
  }

  // Expand all: open the topic list and every topic and subtopic box (not the work items).
  function expandAll() {
    const keys = new Set();
    ((currentState && currentState.tasks) || []).forEach(task => topicKeys(task).forEach(key => keys.add(key)));
    topicGroups.forEach((g, key) => keys.add(key));
    changeOpen(stored => {
      stored.topics = true;
      keys.forEach(key => { stored['topic:' + key] = true; });
    });
    topicGroups.forEach(g => { g.el.open = true; });
    topicsPanel.open = true;
  }

  // "2h05m" / "35m" / "3d" for a duration in seconds.
  function fmtIn(seconds) {
    if (!Number.isFinite(seconds) || seconds <= 0) return null;
    if (seconds < 3600) return Math.max(1, Math.round(seconds / 60)) + 'm';
    if (seconds < 86400) return Math.floor(seconds / 3600) + 'h' + String(Math.round((seconds % 3600) / 60)).padStart(2, '0') + 'm';
    return Math.round(seconds / 8640) / 10 + 'd';
  }

  function renderUsage(usage) {
    if (!changed('usage', usage)) return;
    const container = document.getElementById('usage');
    container.replaceChildren();
    const line = document.getElementById('usage-line');
    line.textContent = '';
    if (!usage) {
      document.getElementById('usage-count').textContent = '0';
      container.append(empty('No usage data: this machine\'s bot does not report it yet.'));
      return;
    }
    const gate = usage.gate || null;
    const providers = Array.isArray(usage.providers) ? usage.providers : [];
    const instances = Array.isArray(usage.instances) ? usage.instances : [];
    document.getElementById('usage-count').textContent = String(providers.length);
    if (gate && gate.resume_at) {
      line.textContent = '⏸️ Claude limited · runs again ' + formatTime(gate.resume_at);
      const item = node('div', 'worker');
      item.append(node('div', 'worker-name', '⏸️ Claude usage limit'));
      item.append(node('div', 'item-meta', 'Turns run again at ' + formatTime(gate.resume_at) +
        (gate.known ? '' : ' (the reset time is a guess)')));
      container.append(item);
    } else if (providers.length) {
      const main = providers.find(p => p.provider === 'claude') || providers[0];
      const worst = (main.windows || []).reduce((a, b) => (a === null || b.used_pct > a.used_pct ? b : a), null);
      if (worst) {
        let text = main.provider + ' · ' + worst.label + ': ' + worst.used_pct + '% used';
        const eta = worst.limit_at ? worst.limit_at - Date.now() / 1000 : null;
        if (eta && eta > 0 && eta < 1209600) text += ' · est. limit in ' + fmtIn(eta);
        else if (worst.resets) text += ' · resets ' + worst.resets;
        line.textContent = text;
      }
    }
    providers.forEach(provider => {
      const item = node('div', 'worker');
      item.append(node('div', 'worker-name', provider.provider));
      (provider.windows || []).forEach(w => {
        let text = w.label + ': ' + w.used_pct + '% used';
        if (w.resets) text += ' · resets ' + w.resets;
        const eta = w.limit_at ? w.limit_at - Date.now() / 1000 : null;
        if (eta && eta > 0 && eta < 1209600) text += ' · est. limit in ' + fmtIn(eta);
        item.append(node('div', 'item-meta', text));
      });
      if (provider.error) item.append(node('div', 'item-meta', 'Last sample failed: ' + provider.error));
      if (!(provider.windows || []).length && !provider.error && provider.raw)
        item.append(node('div', 'item-meta', provider.raw));
      if (provider.sampled_at) item.append(node('div', 'item-meta', 'Sampled ' + formatTime(provider.sampled_at)));
      container.append(item);
    });
    instances.forEach(inst => {
      const item = node('div', 'worker');
      item.append(node('div', 'worker-name', (inst.fallback ? '🔀 ' : '') + inst.name));
      const parts = [inst.provider + '/' + inst.model];
      if (inst.fallback) parts.push('on secondary ' + inst.secondary + ' until the reset');
      else if (inst.secondary && inst.secondary !== 'off') parts.push('fallback: ' + inst.secondary);
      item.append(node('div', 'item-meta', parts.join(' · ')));
      container.append(item);
    });
    const tokens = Array.isArray(usage.tokens) ? usage.tokens : [];
    if (tokens.length) {
      const kTok = n => n >= 1e6 ? (n / 1e6).toFixed(1) + 'M' : Math.round(n / 1e3) + 'k';
      const item = node('div', 'worker');
      item.append(node('div', 'worker-name', 'Usage (24 h): Claude tokens read'));
      tokens.forEach(t => item.append(node('div', 'item-meta', t.agent + ': ' + kTok(t.context) + ' in ' + t.calls +
        ' calls' + (t.main_calls ? ' · main ' + t.main_calls + ' calls, avg ' + kTok(t.main_context / t.main_calls) : ''))));
      container.append(item);
    }
    if (!providers.length && !instances.length && !gate)
      container.append(empty('No usage samples yet; the first one lands within 10 minutes of a bot restart.'));
  }

  // "4 agents, 11 subagents: 13 working, 2 idle" (now), from the history data's totals.
  function agentTotals(data) {
    const t = data && data.totals;
    if (!t) return '';
    const plural = (n, word) => n + ' ' + word + (n === 1 ? '' : 's');
    return plural(t.agents, 'agent') + ', ' + plural(t.subagents, 'subagent') + ': ' + t.working + ' working, ' + t.idle + ' idle';
  }

  // Charts over time (in place of the old Workers panel). Data: GET history?window=24h|7d
  // (harness/dashboard_history.py). Two stacked area charts in inline SVG; the top of
  // each stack is the total. Hover or arrow keys show all values at one time.
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const CHARTS = [
    {id: 'chart-agents', title: 'Agents and subagents on this machine', key: 'agents', summary: agentTotals,
     note: 'Agent: a harness session. Subagent: a background helper that an agent started (agent/sub-x). ' +
       'Working: real activity (a running turn; for a subagent, a worklog action other than a heartbeat or a "waits" check-in ' +
       'in the last 10 min, or a change of its task output file). Idle: no real activity (an agent that only waits for its ' +
       'subagents is idle). Stopped agents are not counted.',
     series: [{key: 'agents_working', label: 'Agents working', color: 'var(--series-1)'},
              {key: 'subagents_working', label: 'Subagents working', color: 'var(--series-3)'},
              {key: 'idle', label: 'Idle', color: 'var(--series-2)'}]},
    {id: 'chart-items', title: 'Work items', key: 'items',
     note: 'Counts rebuilt from the worklog events.',
     series: [{key: 'open', label: 'Open', color: 'var(--series-1)'}, {key: 'claimed', label: 'Claimed', color: 'var(--series-2)'},
              {key: 'blocked', label: 'Blocked', color: 'var(--series-3)'}]}
  ];
  const WINDOW_KEY = 'worklog-chart-window';
  const trendsPanel = document.getElementById('trends');
  let chartWindow = (() => { try { return localStorage.getItem(WINDOW_KEY) || '24h'; } catch (err) { return '24h'; } })();
  let chartData = null;
  let chartError = '';
  let chartBusy = false;

  function svg(tag, attrs) {
    const element = document.createElementNS(SVG_NS, tag);
    Object.entries(attrs || {}).forEach(([k, v]) => element.setAttribute(k, String(v)));
    return element;
  }

  // A whole-number tick step that gives about 4 grid lines.
  function tickStepFor(value) {
    const rough = Math.max(1, value / 4);
    const base = Math.pow(10, Math.floor(Math.log10(rough)));
    for (const m of [1, 2, 5, 10]) if (m * base >= rough) return m * base;
    return 10 * base;
  }

  function tickLabel(seconds, week) {
    const date = new Date(seconds * 1000);
    if (week) return date.toLocaleDateString(undefined, {weekday: 'short', day: 'numeric'});
    return date.toLocaleTimeString(undefined, {hour: '2-digit', minute: '2-digit'});
  }

  function swatch(color, cls) {
    const span = node('span', 'swatch' + (cls ? ' ' + cls : ''));
    span.style.color = color;
    return span;
  }

  // The stack: for each series, [bottom, top] at each point; null where there is no sample.
  function stackOf(def, data) {
    const block = data[def.key] || {};
    const n = data.times.length;
    const tops = new Array(n).fill(0);
    return def.series.map(s => {
      const values = Array.isArray(block[s.key]) ? block[s.key] : [];
      const band = [];
      for (let i = 0; i < n; i++) {
        const v = values[i];
        if (typeof v !== 'number' || tops[i] === null) { band.push(null); tops[i] = null; continue; }
        band.push([tops[i], tops[i] + v]);
        tops[i] += v;
      }
      return {def: s, values: values, band: band};
    });
  }

  function drawChart(def, data) {
    const fig = document.getElementById(def.id);
    fig.replaceChildren();
    fig.append(node('h3', '', def.title));
    const summary = def.summary && data ? def.summary(data) : '';
    if (summary) fig.append(node('p', 'chart-summary', summary));
    if (!data) {
      fig.append(empty(chartError || 'Loading…'));
      return;
    }
    const times = data.times;
    const n = times.length;
    const stack = stackOf(def, data);
    const totals = times.map((_, i) => stack.every(s => s.band[i]) ? stack[stack.length - 1].band[i][1] : null);
    let last = -1;
    for (let i = n - 1; i >= 0; i--) if (totals[i] !== null) { last = i; break; }
    const legend = node('div', 'chart-legend');
    stack.forEach(s => {
      const key = node('span', 'key');
      key.append(swatch(s.def.color), document.createTextNode(s.def.label + ' '), node('span', 'val', last >= 0 ? s.values[last] : '—'));
      legend.append(key);
    });
    const totalKey = node('span', 'key total');
    totalKey.append(swatch('var(--text)'), document.createTextNode('Total '), node('span', 'val', last >= 0 ? totals[last] : '—'));
    legend.append(totalKey);
    fig.append(legend);
    if (last < 0) {
      fig.append(empty('No data for this time window.'));
      return;
    }

    const W = Math.max(260, fig.clientWidth - 24), H = 190;
    const pad = {l: 30, r: 54, t: 10, b: 22};
    const t0 = times[0], t1 = times[n - 1];
    const yStep = tickStepFor(Math.max(1, ...totals.filter(v => v !== null)));
    const ymax = Math.max(yStep, Math.ceil(Math.max(1, ...totals.filter(v => v !== null)) / yStep) * yStep);
    const x = t => pad.l + (t1 > t0 ? (t - t0) / (t1 - t0) : 1) * (W - pad.l - pad.r);
    const y = v => H - pad.b - v / ymax * (H - pad.t - pad.b);
    const chart = svg('svg', {viewBox: '0 0 ' + W + ' ' + H, width: W, height: H, tabindex: 0, role: 'img'});
    chart.setAttribute('aria-label', def.title + ', last ' + (data.window === '7d' ? '7 days' : '24 hours') + '. Now: ' +
      stack.map(s => s.def.label + ' ' + s.values[last]).join(', ') + ', total ' + totals[last] + '. Arrow keys show each time.');

    // Recessive grid: hairlines, solid.
    for (let v = 0; v <= ymax; v += yStep) {
      chart.append(svg('line', {x1: pad.l, x2: W - pad.r, y1: y(v), y2: y(v), stroke: 'var(--grid)', 'stroke-width': 1}));
      const label = svg('text', {x: pad.l - 6, y: y(v) + 3, 'text-anchor': 'end'});
      label.textContent = String(v);
      chart.append(label);
    }
    const week = data.window === '7d';
    const tickStep = week ? 86400 : 6 * 3600;
    const offset = new Date().getTimezoneOffset() * 60;  // ticks at local midnight / 6 h steps
    for (let t = Math.ceil((t0 - offset) / tickStep) * tickStep + offset; t <= t1; t += tickStep) {
      const label = svg('text', {x: x(t), y: H - 6, 'text-anchor': 'middle'});
      label.textContent = tickLabel(t, week);
      chart.append(label);
      chart.append(svg('line', {x1: x(t), x2: x(t), y1: H - pad.b, y2: H - pad.b + 4, stroke: 'var(--grid)', 'stroke-width': 1}));
    }

    // Runs of points with data (a gap breaks the areas and lines).
    const runs = [];
    let run = null;
    for (let i = 0; i < n; i++) {
      if (totals[i] === null) { run = null; continue; }
      if (!run) { run = []; runs.push(run); }
      run.push(i);
    }
    stack.forEach(s => {
      runs.forEach(r => {
        const top = r.map(i => x(times[i]).toFixed(1) + ',' + y(s.band[i][1]).toFixed(1));
        const bottom = r.slice().reverse().map(i => x(times[i]).toFixed(1) + ',' + y(s.band[i][0]).toFixed(1));
        chart.append(svg('path', {d: 'M' + top.join('L') + 'L' + bottom.join('L') + 'Z', fill: s.def.color, 'fill-opacity': 0.28, stroke: 'none'}));
      });
    });
    stack.forEach(s => {
      runs.forEach(r => {
        const top = r.map(i => x(times[i]).toFixed(1) + ',' + y(s.band[i][1]).toFixed(1));
        chart.append(svg('path', {d: 'M' + top.join('L'), fill: 'none', stroke: s.def.color, 'stroke-width': 2,
          'stroke-linejoin': 'round', 'stroke-linecap': 'round'}));
      });
    });
    // The total: the top of the stack, a dotted line in the text color and a label at the end.
    runs.forEach(r => {
      chart.append(svg('path', {d: 'M' + r.map(i => x(times[i]).toFixed(1) + ',' + y(totals[i]).toFixed(1)).join('L'),
        fill: 'none', stroke: 'var(--text)', 'stroke-width': 1, 'stroke-dasharray': '1 3', 'stroke-linecap': 'round'}));
    });
    chart.append(svg('circle', {cx: x(times[last]), cy: y(totals[last]), r: 4, fill: 'var(--text)', stroke: '#121926', 'stroke-width': 2}));
    const endLabel = svg('text', {x: x(times[last]) + 8, y: y(totals[last]) + 4, class: 'end-label'});
    endLabel.textContent = 'Total ' + totals[last];
    chart.append(endLabel);

    // Hover and keys: a crosshair and one readout with every series at that time.
    const cross = svg('line', {y1: pad.t, y2: H - pad.b, stroke: 'var(--muted)', 'stroke-width': 1, visibility: 'hidden'});
    chart.append(cross);
    const hit = svg('rect', {x: pad.l, y: 0, width: Math.max(1, W - pad.l - pad.r), height: H - pad.b, fill: 'transparent'});
    chart.append(hit);
    const tip = node('div', 'chart-tip');
    tip.hidden = true;
    let index = last;
    function show(i) {
      index = Math.max(0, Math.min(n - 1, i));
      const px = x(times[index]);
      cross.setAttribute('x1', px);
      cross.setAttribute('x2', px);
      cross.setAttribute('visibility', 'visible');
      tip.replaceChildren(node('div', 'tip-time', formatTime(times[index])));
      const row = (color, label, value, cls) => {
        const line = node('div', 'tip-row');
        line.append(swatch(color, cls), node('span', 'val', value === null || value === undefined ? '—' : value), document.createTextNode(label));
        tip.append(line);
      };
      row('var(--text)', 'Total', totals[index]);
      stack.slice().reverse().forEach(s => row(s.def.color, s.def.label, totals[index] === null ? null : s.values[index]));
      tip.hidden = false;
      const scale = chart.getBoundingClientRect().width / W || 1;
      const left = 12 + px * scale;
      tip.style.top = '64px';
      tip.style.left = (left + 140 > fig.clientWidth ? left - 140 : left + 10) + 'px';
    }
    function hide() { cross.setAttribute('visibility', 'hidden'); tip.hidden = true; }
    chart.addEventListener('pointermove', event => {
      const box = chart.getBoundingClientRect();
      const px = (event.clientX - box.left) * W / box.width;
      let best = 0;
      for (let i = 1; i < n; i++) if (Math.abs(x(times[i]) - px) < Math.abs(x(times[best]) - px)) best = i;
      show(best);
    });
    chart.addEventListener('pointerleave', hide);
    chart.addEventListener('blur', hide);
    chart.addEventListener('focus', () => show(index));
    chart.addEventListener('keydown', event => {
      const move = {ArrowLeft: -1, ArrowRight: 1, Home: -n, End: n}[event.key];
      if (move === undefined) return;
      event.preventDefault();
      show(index + move);
    });
    fig.append(chart, tip);

    // The same data as a table (one row each hour, or each 6 h in the 7-day window).
    const table = node('details', 'chart-table');
    table.append(node('summary', '', 'Table'));
    const grid = node('table');
    const head = node('tr');
    ['Time', 'Total', ...def.series.map(s => s.label)].forEach(text => head.append(node('th', '', text)));
    grid.append(head);
    const every = Math.max(1, Math.round((week ? 6 * 3600 : 3600) / (data.step || 300)));
    for (let i = n - 1; i >= 0; i -= every) {
      const tr = node('tr');
      [formatTime(times[i]), totals[i], ...stack.map(s => totals[i] === null ? null : s.values[i])]
        .forEach(v => tr.append(node('td', '', v === null ? '—' : v)));
      grid.append(tr);
    }
    table.append(grid);
    const note = node('p', '', def.note);
    table.append(note);
    fig.append(table);
  }

  function drawCharts() {
    if (!trendsPanel.open) return;
    CHARTS.forEach(def => drawChart(def, chartData));
  }

  async function loadHistory() {
    if (chartBusy || !trendsPanel.open) return;
    chartBusy = true;
    try {
      const query = new URLSearchParams(window.location.search);
      query.set('window', chartWindow);
      const response = await fetch('history?' + query.toString(), {headers: {'Accept': 'application/json'}});
      if (response.status === 404) throw new Error('this server has no history (open the dashboard server page, port 8100)');
      if (!response.ok) throw new Error('history request returned HTTP ' + response.status);
      chartData = await readJson(response);
      chartError = '';
    } catch (error) {
      chartData = null;
      chartError = 'No charts: ' + (error instanceof Error ? error.message : String(error));
    } finally {
      chartBusy = false;
    }
    drawCharts();
  }

  function initCharts() {
    const buttons = Array.from(document.querySelectorAll('#window-toggle button'));
    const mark = () => buttons.forEach(b => b.setAttribute('aria-pressed', b.dataset.window === chartWindow ? 'true' : 'false'));
    if (!buttons.some(b => b.dataset.window === chartWindow)) chartWindow = '24h';
    mark();
    buttons.forEach(b => b.addEventListener('click', event => {
      event.preventDefault();  // a button in the summary: do not also toggle the panel
      event.stopPropagation();
      chartWindow = b.dataset.window;
      try { localStorage.setItem(WINDOW_KEY, chartWindow); } catch (err) { /* private mode */ }
      mark();
      if (!trendsPanel.open) trendsPanel.open = true;
      chartData = null;
      drawCharts();
      void loadHistory();
    }));
    remember(trendsPanel, 'trends', true, open => { if (open) { drawCharts(); void loadHistory(); } });
    let width = 0;
    if (window.ResizeObserver) new ResizeObserver(entries => {
      const w = Math.round(entries[0].contentRect.width);
      if (w !== width) { width = w; drawCharts(); }
    }).observe(trendsPanel);
    void loadHistory();
    window.setInterval(() => { if (!document.hidden) void loadHistory(); }, 60000);
  }

  // Agents (harness sessions) and their subagents on this machine: working or idle by real activity,
  // idle time and the current work item (harness/idlemon.py; `wl agents` shows the same).
  function idleText(seconds) {
    if (typeof seconds !== 'number') return '—';
    const s = Math.max(0, Math.round(seconds));
    if (s < 120) return s + ' s';
    if (s < 7200) return Math.floor(s / 60) + ' min';
    return Math.floor(s / 3600) + ' h ' + String(Math.floor((s % 3600) / 60)).padStart(2, '0') + ' min';
  }

  function agentRow(row, sub) {
    const item = node('div', sub ? 'agent-row agent-sub' : 'agent-row');
    const head = node('div', 'worker-name');
    head.append(node('span', 'agent-state agent-' + row.state, row.state), document.createTextNode(' ' + row.label));
    item.append(head);
    const meta = ['idle ' + idleText(row.idle_s)];
    if (row.item) meta.push('on #' + row.item);
    if (!sub && row.subagents) meta.push(row.subagents_working + ' of ' + row.subagents + ' subagents working');
    if (sub && row.source === 'task file') meta.push('seen by its task file');
    item.append(node('div', 'item-meta', meta.join(' · ')));
    return item;
  }

  function renderAgents(snap) {
    if (!changed('agents', snap)) return;
    const container = document.getElementById('agents');
    container.replaceChildren();
    const t = snap && snap.totals;
    const plural = (n, word) => n + ' ' + word + (n === 1 ? '' : 's');
    document.getElementById('agents-count').textContent = t
      ? plural(t.agents, 'agent') + ', ' + plural(t.subagents, 'subagent') + ': ' + t.working + ' working, ' + t.idle + ' idle'
      : '';
    if (!snap || !Array.isArray(snap.agents) || !snap.agents.length) {
      container.append(empty('No agent data yet: the harness measures it each minute.'));
      return;
    }
    const subs = Array.isArray(snap.subagents) ? snap.subagents : [];
    snap.agents.forEach(agent => {
      container.append(agentRow(Object.assign({label: agent.name}, agent), false));
      subs.filter(s => s.parent === agent.name).forEach(s =>
        container.append(agentRow(Object.assign({label: s.name.slice(agent.name.length)}, s), true)));
    });
  }

  function renderLeases(leases) {
    if (!changed('leases', leases)) return;
    const container = document.getElementById('leases');
    container.replaceChildren();
    document.getElementById('lease-count').textContent = String(leases.length);
    if (!leases.length) {
      container.append(empty('No active or recorded leases.'));
      return;
    }
    leases.forEach(lease => {
      const item = node('div', 'lease');
      item.append(node('div', 'lease-name', lease.resource));
      item.append(node('div', 'item-meta', 'Owner: ' + (lease.owner || '—')));
      if (lease.why) item.append(node('p', 'lease-why', lease.why));
      item.append(node('div', 'item-meta', 'Since ' + formatTime(lease.since) + ' · Until ' + formatTime(lease.expires)));
      container.append(item);
    });
  }

  function renderHistory(history) {
    if (!changed('history', history)) return;
    const container = document.getElementById('history');
    container.replaceChildren();
    document.getElementById('history-count').textContent = String(history.length);
    if (!history.length) {
      container.append(empty('No recent activity.'));
      return;
    }
    history.slice().reverse().forEach(entry => {
      const item = node('div', 'history-item');
      item.append(node('p', 'history-text', entry.text));
      item.append(node('div', 'item-meta', (entry.by || 'Unknown agent') + ' · ' + formatTime(entry.at)));
      container.append(item);
    });
  }

  function render(data) {
    currentState = data;
    loadedStatuses = new Set(Array.isArray(data.statuses) ? data.statuses : STATUSES);
    (Array.isArray(data.tasks) ? data.tasks : []).forEach(task => extraTasks.delete(task.num));
    document.getElementById('machine').textContent = 'Machine: ' + (data.machine || 'unknown');
    document.getElementById('generated').textContent = 'Updated ' + formatTime(data.generated_at)
      + (data.update ? ' · ⏸️ ' + data.update : '');
    keepView(() => {
      renderTodo(Array.isArray(data.todo) ? data.todo : []);
      renderStats(Array.isArray(data.tasks) ? data.tasks : []);
      renderCoord(data.coordinator || null);
      renderTasks();
      renderPreview();
      renderUsage(data.usage || null);
      renderAgents(data.agents_now || null);
      renderLeases(Array.isArray(data.leases) ? data.leases : []);
      renderHistory(Array.isArray(data.history) ? data.history : []);
      renderTopicList(data);
    });
    passkeyConfirm();
    syncTermTarget();
    refreshTermBacklog();
    if (!hashHandled) {
      hashHandled = true;
      // A #task-N link opens "Work items for you"; a stored preview keeps the stored state of the section.
      const num = hashTask() !== null ? hashTask() : storedPreview();
      if (num !== null && !showTask(num, true, hashTask() !== null)) closePreview();  // a stored work item that is gone
    }
  }

  // The "New work item" form. It is in the page HTML, outside the parts that
  // live updates change, so typing in it is never disturbed. Only the list of
  // topic names (the datalist) changes.
  const newToggle = document.getElementById('new-item-toggle');
  const newBox = document.getElementById('new-item');
  const newForm = document.getElementById('new-item-form');
  const newTitle = document.getElementById('new-title');
  const newDesc = document.getElementById('new-desc');
  const newTopic = document.getElementById('new-topic');
  const newPrio = document.getElementById('new-prio');
  const newSubmit = document.getElementById('new-submit');
  const newStatus = document.getElementById('new-status');
  let topicListSig = '';

  function renderTopicList(data) {
    const names = new Set();
    (Array.isArray(data.tasks) ? data.tasks : []).forEach(t => { if (t.topic) names.add(t.topic_path || t.topic); });
    (Array.isArray(data.topic_names) ? data.topic_names : []).forEach(name => { if (typeof name === 'string') names.add(name); });
    Object.values(data.topics || {}).forEach(info => { if (info && info.name) names.add(info.name); });
    Object.values(data.topic_parents || {}).forEach(parent => { if (typeof parent === 'string') names.add(parent); });
    const sorted = Array.from(names).sort((a, b) => a.localeCompare(b));
    const sig = JSON.stringify(sorted);
    if (sig === topicListSig) return;
    topicListSig = sig;
    document.getElementById('new-topic-list').replaceChildren(...sorted.map(name => {
      const option = node('option');
      option.value = name;
      return option;
    }));
  }

  function showNewForm(open, user = true) {
    newBox.hidden = !open;
    newToggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (!user) return;  // shown at load: no focus, nothing stored
    setOpen('new', open);
    if (open) newTitle.focus();
  }

  function setNewStatus(kind, text) {
    newStatus.className = 'reply-status' + (kind ? ' ' + kind : '');
    newStatus.textContent = text;
  }

  function initNewForm() {
    const saved = draftBox('new:item', newDesc);
    draftBox('new:title', newTitle);
    document.getElementById('new-actions').append(saved);
    if (isOpen('new') || newTitle.value || newDesc.value) showNewForm(true, false);  // stored open, or a saved draft
    newToggle.addEventListener('click', () => showNewForm(newBox.hidden));
    document.getElementById('new-cancel').addEventListener('click', () => {
      showNewForm(false);
      setNewStatus('', '');
      newToggle.focus();
    });
    newForm.addEventListener('submit', event => { event.preventDefault(); void createItem(); });
  }

  async function createItem() {
    const title = newTitle.value.trim();
    const topic = newTopic.value.trim();
    const desc = newDesc.value.trim();
    if (!title) { setNewStatus('error', 'Type a title.'); newTitle.focus(); return; }
    if (!topic) { setNewStatus('error', 'Type or pick a topic.'); newTopic.focus(); return; }
    if (title.length > 200 || topic.length > 60 || desc.length > TEXT_MAX) {
      setNewStatus('error', 'Title: at most 200 characters. Topic: at most 60. Description: at most ' + TEXT_MAX + '.');
      return;
    }
    const fields = [newTitle, newDesc, newTopic, newPrio, newSubmit];
    fields.forEach(f => { f.disabled = true; });
    setNewStatus('', 'Creating…');
    let created = null;
    let unconfirmed = false;  // HTTP 504: wl got no answer; the harness can still add it later
    try {
      const response = await fetch('add' + window.location.search, {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({title: title, desc: desc, topic: topic, prio: Number(newPrio.value)})
      });
      const data = await readJson(response);
      unconfirmed = response.status === 504;
      if (!response.ok || !data.ok) throw new Error(data.text || ('Add request returned HTTP ' + response.status));
      created = typeof data.num === 'number' ? data.num : null;
      newTitle.value = '';
      newDesc.value = '';
      newTopic.value = '';
      newPrio.value = '2';
      clearDraft('new:item');
      clearDraft('new:title');
      setNewStatus('success', 'Work item ' + (created !== null ? '#' + created + ' ' : '') + 'created in ' + topic +
        '; an idle ' + topic + ' agent gets it within a few minutes.');
    } catch (error) {
      setNewStatus('error', (unconfirmed ? 'Not confirmed: ' : 'Not created: ') + (error instanceof Error ? error.message : String(error)) + ' (your text is kept)');
    } finally {
      fields.forEach(f => { f.disabled = false; });
    }
    if (created === null) return;
    await refresh();
    showTask(created);
  }

  let again = false;  // a change came in while a refresh was running

  async function refresh() {
    if (inFlight) { again = true; return; }
    inFlight = true;
    try {
      const response = await fetch(stateUrl(), {headers: {'Accept': 'application/json'}});
      if (!response.ok) throw new Error('State request returned HTTP ' + response.status);
      const data = await readJson(response);
      errorBox.hidden = true;
      render(data);
      if (search.value.trim()) searchServer();  // finished work items changed: search their notes again
      // A previewed work item of a status that is not loaded: get it again (it can have changed).
      if (previewNum !== null && extraTasks.has(previewNum) && !stateTask(previewNum)) {
        const num = previewNum;
        void fetchTask(num).then(() => { if (previewNum === num) keepView(renderPreview); });
      }
    } catch (error) {
      errorBox.textContent = 'Refresh failed: ' + (error instanceof Error ? error.message : String(error));
      errorBox.hidden = false;
    } finally {
      loading.hidden = true;
      inFlight = false;
      if (again) { again = false; void refresh(); }
    }
  }

  // Live updates: the server sends one line on the event stream after each
  // worklog change; the page then gets the new state and changes only what changed.
  let live = null;

  function connectLive() {
    if (!window.EventSource) {
      liveStatus.textContent = 'No live updates in this browser: reload the page';
      return;
    }
    live = new EventSource('events' + window.location.search);
    live.onopen = () => {
      liveStatus.textContent = '● Live';
      liveStatus.className = 'auto live-status on';
      void refresh();  // catch up on changes made while the stream was down
    };
    live.onmessage = () => { void refresh(); };
    live.onerror = () => {
      liveStatus.textContent = 'Reconnecting…';
      liveStatus.className = 'auto live-status off';
    };
  }

  // The terminal tool (harness/web_terminal.py). The server shows it only to a login in
  // DASHBOARD_TERMINAL_USERS: terminal-hosts answers 403 to everyone else, and the button stays hidden.
  const termToggle = document.getElementById('terminal-toggle');
  const termBox = document.getElementById('terminal-box');
  const termFrame = document.getElementById('term-frame');
  const termHost = document.getElementById('term-host');
  const termStatus = document.getElementById('term-status');

  // An error shows in full. Other news shows its first sentence; the full text is the tooltip (#2648).
  function setTermStatus(kind, text) {
    termStatus.className = 'reply-status' + (kind ? ' ' + kind : '');
    const short = kind === 'error' ? text : text.replace(/^(.+?[.:…])\s.*$/s, '$1');
    termStatus.textContent = short;
    termStatus.title = short === text ? '' : text;
  }

  // The key bar (#2648): Gboard and other phone keyboards have no Ctrl, Esc, Tab or arrow keys. A button types its
  // bytes with term.input() of xterm.js (ttyd's page sets window.term; the frame has the same origin): xterm.js
  // sends them to ttyd as user input. A button acts on pointerdown with preventDefault, so the focus (and the
  // phone keyboard) stays in the terminal. Ctrl is sticky: it changes the next key that the user types.
  const TERM_KEYS = {esc: '\x1b', tab: '\t', up: '\x1b[A', down: '\x1b[B', right: '\x1b[C', left: '\x1b[D',
    'ctrl-c': '\x03', 'ctrl-x': '\x18', 'ctrl-o': '\x0f'};
  const TERM_CTRL_ARROWS = {up: '\x1b[1;5A', down: '\x1b[1;5B', right: '\x1b[1;5C', left: '\x1b[1;5D'};
  const termCtrl = document.querySelector('#term-keys [data-key="ctrl"]');
  let termCtrlOn = false;
  let termKeyTyping = false;  // true while a key bar button types: Ctrl does not change those bytes

  function setTermCtrl(on) {
    termCtrlOn = on;
    termCtrl.setAttribute('aria-pressed', on ? 'true' : 'false');
  }

  // The control byte of a typed character with Ctrl (Ctrl+A = 0x01 … Ctrl+Z = 0x1a, Ctrl+[ = Esc, Ctrl+? = DEL), or null.
  function ctrlByte(ch) {
    if (ch === ' ' || ch === '@') return '\x00';
    if (ch === '?') return '\x7f';
    if (/^[a-zA-Z\[\\\]^_]$/.test(ch)) return String.fromCharCode(ch.charCodeAt(0) & 0x1f);
    return null;
  }

  // The xterm.js terminal of the frame, or null (not loaded yet, or ttyd changed).
  function termObject() {
    try {
      const term = termFrame.contentWindow.term;
      return term && typeof term.input === 'function' ? term : null;
    } catch (err) { return null; }
  }

  // Sticky Ctrl: every input of xterm.js (keydown, and on Android the input and composition events of Gboard)
  // goes through coreService.triggerDataEvent. The wrapper changes the first typed character to its control byte.
  function hookTermCtrl(term) {
    const core = term._core && term._core.coreService;
    if (!core || typeof core.triggerDataEvent !== 'function' || core.ctrlHooked) return !!(core && core.ctrlHooked);
    const original = core.triggerDataEvent.bind(core);
    core.triggerDataEvent = (data, wasUserInput) => {
      if (termCtrlOn && !termKeyTyping && wasUserInput && typeof data === 'string' && data && data[0] !== '\x1b') {
        const byte = ctrlByte(data[0]);
        setTermCtrl(false);
        if (byte !== null) data = byte + data.slice(1);
      }
      return original(data, wasUserInput);
    };
    core.ctrlHooked = true;
    return true;
  }

  function termKey(key) {
    const term = termObject();
    if (!term) { setTermStatus('error', 'The terminal is not ready. Wait for it to load, then try again.'); return; }
    if (key === 'ctrl') {
      if (!termCtrlOn && !hookTermCtrl(term)) { setTermStatus('error', 'Ctrl does not work with this terminal version.'); return; }
      setTermCtrl(!termCtrlOn);
    } else {
      const data = termCtrlOn && TERM_CTRL_ARROWS[key] ? TERM_CTRL_ARROWS[key] : TERM_KEYS[key];
      setTermCtrl(false);
      termKeyTyping = true;
      try { term.input(data, true); } finally { termKeyTyping = false; }
    }
    term.focus();
  }

  function initTermKeys() {
    document.querySelectorAll('#term-keys button[data-key]').forEach(button => {
      button.addEventListener('pointerdown', event => {
        event.preventDefault();  // keep the focus in the terminal
        termKey(button.dataset.key);
      });
      // A keyboard (Enter or Space on the button) gives a click with no pointerdown.
      button.addEventListener('click', event => { if (event.detail === 0) termKey(button.dataset.key); });
    });
  }

  async function loadTermHosts() {
    termHostsAt = Date.now();
    let response;
    try {
      response = await fetch('terminal-hosts', {headers: {'Accept': 'application/json'}});
    } catch (err) { return false; }
    if (!response.ok) return false;
    const data = await response.json();
    const chosen = termHost.value;
    const sig = JSON.stringify([termHostList, termBacklog]);
    termHostList = (data.hosts || []).map(h => ({name: h.name, label: h.label}));
    termBacklog = Array.isArray(data.backlog) ? data.backlog : [];
    termHost.replaceChildren(...termHostList.map(hostOption));  // each host with its count of work items (#1665)
    if (chosen) termHost.value = chosen;
    termEnabled = true;
    renderTermBacklog();
    if (currentState && sig !== JSON.stringify([termHostList, termBacklog])) render(currentState);  // the Run buttons
    return true;
  }

  // While the terminal is open, a new state gets the backlog again (at most every 15 s): a work item
  // that is done or no longer blocked drops out.
  function refreshTermBacklog() {
    if (!termEnabled || termBox.hidden || Date.now() - termHostsAt < 15000) return;
    void loadTermHosts();
  }

  // The commands that wait to run on the selected host: why (one sentence), the work item, "Copy to terminal"
  // and, after the last command of an item that asks for replies, their buttons ("Reply 'S10 done'", #1665, #1772).
  function renderTermBacklog() {
    const host = termHost.value;
    const label = (termHostList.find(h => h.name === host) || {}).label || host;
    const rows = termBacklog.filter(entry => entry.host === host && !answerIsHidden(entry.num, entry.command));
    const list = node('ul', 'term-backlog-list');
    rows.forEach((entry, i) => {
      const li = node('li', 'term-backlog-item');
      const line = node('div', 'term-backlog-why');
      const title = String(entry.title || '');
      const link = node('a', '', '#' + entry.num + ' ' + (title.length > 80 ? title.slice(0, 79) + '…' : title));
      link.href = '#task-' + entry.num;
      link.title = 'Open the work item';
      link.addEventListener('click', event => { event.preventDefault(); showTask(entry.num); });
      line.append(link, document.createTextNode(' · ' + (entry.why || '')));
      const code = node('div', 'copy-block');
      code.append(node('code', '', entry.command), runButton(entry.num, entry.index, () => termHost.value));
      const sudo = sudoCommandOf(entry.command);
      if (sudo) code.append(...passkeyControls(sudo, entry.num, () => termHost.value, 'term'));
      const lastOfItem = !rows.slice(i + 1).some(other => other.num === entry.num);
      if (lastOfItem) code.append(...replyButtons(entry.num, result => {
        if (result) setTermStatus(result.kind, result.text);
        renderTermBacklog();
      }));
      const failed = failureLine(entry.num, entry.command, 'term');
      if (failed) code.append(failed);
      li.append(line, code);
      list.append(li);
    });
    const parts = [node('div', 'term-backlog-head', rows.length
      ? rows.length + (rows.length === 1 ? ' command waits' : ' commands wait') + ' to run on ' + label + '. Copy to terminal types it; you press Enter.'
      : 'No command of a blocked work item waits to run on ' + label + '.'), list];
    const other = {};
    termBacklog.filter(entry => entry.host !== host).forEach(entry => {
      const name = entry.host || entry.machine + ' (not in the host list)';
      (other[name] = other[name] || new Set()).add(entry.num);
    });
    const names = Object.keys(other);
    if (names.length) parts.push(node('div', 'term-backlog-other', 'Work items for other hosts: ' +
      names.map(n => n + ' ' + other[n].size).join(', ')));
    document.getElementById('term-backlog').replaceChildren(...parts);
    document.getElementById('term-more-count').textContent = rows.length ? ' · ' + rows.length + (rows.length === 1 ? ' command waits' : ' commands wait') : '';
  }

  // Type a command of the backlog on a host (POST terminal-run): the server reads the command from the worklog.
  async function runInTerminal(num, index, host) {
    const fresh = !termFrame.getAttribute('src');
    showTerminal(true);
    if (!host) { setTermStatus('error', 'Pick the host for the command of #' + num + ', then press Copy to terminal again.'); return; }
    termHost.value = host;
    saveTermHost(host);
    commandActed(num);
    const act = termActs;
    renderTermBacklog();
    termBox.scrollIntoView({block: 'start', behavior: 'smooth'});
    setTermStatus('', 'Typing the command of #' + num + ' on ' + host + '…');
    if (fresh) {  // the terminal page starts the tmux session: wait for it
      await new Promise(resolve => {
        termFrame.addEventListener('load', () => window.setTimeout(resolve, 1500), {once: true});
        window.setTimeout(resolve, 8000);
      });
    }
    try {
      const response = await fetch('terminal-run', {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({num: num, index: index, host: host})});
      const data = await response.json();
      if (act !== termActs) return;  // the user acted on another command meanwhile
      if (!data.ok) { setTermStatus('error', data.text || 'failed'); return; }
      setTermStatus('success', 'Typed the command of #' + num + ' on ' + host + '. Check it, then press Enter in the terminal.' +
        (data.watched ? ' Its result goes to #' + num + ' by itself.' : ''));
      showTermAnswer(num, index, host);
      termFrame.focus();
    } catch (err) {
      setTermStatus('error', 'The request failed: ' + err);
    }
  }

  // The terminal bar (#2701): below the terminal, the answers to the command typed last: "Copy error" (the end
  // of the command's output goes to the work item as a reply), "Done" (with the end of the output) and the
  // work item's own buttons (a "buttons: A | B" line in its block, else the replies it asks for). Each takes
  // the request off the To-do queue, tells the agent and hides the bar.
  const termAnswer = document.getElementById('term-answer');
  let termAnswerOf = null;  // {num, index, command} of the bar

  // "Copy to #N reply" is hidden while the bar shows: "Copy error" sends the same text to the same item (#2709).
  function setTermAnswer(show) {
    termAnswer.hidden = !show;
    showTermReplyTarget();
  }

  function hideTermAnswer() {
    termAnswerOf = null;
    setTermAnswer(false);
  }

  function showTermAnswer(num, index, host) {
    termAnswer.replaceChildren();
    const item = todoItem(num);
    const entry = backlogEntry(num, index);
    const command = item && item.commands ? item.commands[index] : (entry ? entry.command : '');
    if (!command) { hideTermAnswer(); return; }
    const mine = termAnswerOf = {num: num, index: index, command: command};
    const what = node('span', 'term-answer-what');
    what.append('#' + num + ' on ' + host + ': ', node('code', '', command));
    termAnswer.append(what);
    const buttons = ((item && item.buttons) || (entry && entry.buttons) || []).slice(0, 6);
    const send = async (button, kind, label) => {
      // At once (#2704): the bar and the To-do row go; a failure brings them back.
      termAnswer.querySelectorAll('button').forEach(b => { b.disabled = true; });
      setTermAnswer(false);
      const hidden = kind === 'done' ? command : null;
      answerHide(num, hidden, true);
      setTermStatus('', 'Sending the answer to #' + num + '…');
      try {
        const response = await fetch('terminal-answer', {method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({num: num, index: index, host: host, kind: kind, label: label || ''})});
        const data = await readJson(response);
        if (!response.ok || !data.ok) throw new Error(data.text || ('HTTP ' + response.status));
        setTermStatus('success', (data.text || 'Sent.') );
        if (termAnswerOf === mine) hideTermAnswer();
        await refresh();
      } catch (error) {
        const why = 'The answer to #' + num + ' failed: ' + (error instanceof Error ? error.message : String(error));
        setTermStatus('error', why);
        showToast('error', why);
        answerHide(num, hidden, false);
        if (termAnswerOf === mine) {  // else the bar is about another command now
          termAnswer.querySelectorAll('button').forEach(b => { b.disabled = false; });
          setTermAnswer(true);
        }
      }
    };
    const add = (label, kind, title, extra) => {
      const button = node('button', 'new-cancel' + (extra ? ' ' + extra : ''), label);
      button.type = 'button';
      button.title = title;
      button.addEventListener('click', event => { event.preventDefault(); void send(button, kind, kind === 'button' ? label : ''); });
      termAnswer.append(button);
    };
    add('Copy error', 'error', 'Send the end of the output of this command to #' + num + ' as a reply. #' + num +
      ' leaves the To-do; its agent gets it.');
    add('Done', 'done', 'The command is done. A note with the end of its output goes on #' + num +
      '; when each command of the block is done, #' + num + ' goes back to its agent.');
    buttons.forEach(label => add(label, 'button', 'Send "' + label + '" and the end of the output to #' + num +
      ' as a reply. #' + num + ' leaves the To-do; its agent gets it.'));
    const close = node('button', 'new-cancel term-answer-close', '✕');
    close.type = 'button';
    close.title = 'Hide this bar (nothing is sent)';
    close.setAttribute('aria-label', 'Hide the answer bar');
    close.addEventListener('click', hideTermAnswer);
    termAnswer.append(close);
    setTermAnswer(true);
  }

  // "Copy to #N reply" (#1590): the terminal text goes into the reply box of the item of the last command that the
  // user acted on (termItem). It adds to the text in the box and never sends it. The button shows only while a
  // command of that item waits (not in item.ran) and the answer bar is hidden (#2714).
  const termReply = document.getElementById('term-reply');

  function termReplyTarget() {
    const item = termItem !== null && termAnswer.hidden ? todoItem(termItem) : null;
    return item && (item.commands || []).some((_, i) => !(item.ran || []).includes(i)) ? termItem : null;
  }

  function showTermReplyTarget() {
    const num = termReplyTarget();
    termReply.textContent = num === null ? '' : 'Copy to #' + num + ' reply';
    termReply.hidden = num === null;
  }

  // After each new state: an item that does not wait for the user any more is no target, and the bar of a command
  // that is done or changed goes away. While an error is on its way, its item can leave the To-do for some
  // seconds (it goes to a live agent, hand_over_steps): keep the target.
  let termFailures = '';

  function syncTermTarget() {
    const failures = JSON.stringify(termBacklog.map(entry => failureOf(entry.num, commandForm(entry.command))));
    if (termEnabled && failures !== termFailures) { termFailures = failures; renderTermBacklog(); }
    if (termItem !== null && !todoItem(termItem) &&
        ![...passkeyRuns.values()].some(run => run.num === termItem && run.sending)) termItem = null;
    if (termAnswerOf && !termAnswer.hidden) {
      const item = todoItem(termAnswerOf.num);
      if (!item || (item.commands || [])[termAnswerOf.index] !== termAnswerOf.command ||
          (item.ran || []).includes(termAnswerOf.index)) hideTermAnswer();
    }
    showTermReplyTarget();
  }

  // The text the user selected in the terminal (ttyd's page sets window.term, the xterm.js terminal), or ''.
  function termSelection() {
    try {
      const win = termFrame.contentWindow;
      const text = (win.term && typeof win.term.getSelection === 'function' ? win.term.getSelection() : '') ||
        String(win.getSelection() || '');
      return text.replace(/[ \t]+$/gm, '').replace(/^\n+|\n+$/g, '');
    } catch (err) { return ''; }
  }

  // Add terminal text to a reply as a ``` block. Over TEXT_MAX: keep the end (the error is usually last).
  function replyWithOutput(old, output) {
    const head = old.replace(/\s+$/, '');
    const before = head ? head + '\n\n' : '';
    const room = TEXT_MAX - before.length - 10;
    let text = output.replace(/```/g, "'''");
    if (text.length > room) text = '…' + text.slice(text.length - Math.max(room - 1, 0));
    return before + '```\n' + text + '\n```\n';
  }

  async function copyTermToReply() {
    const num = termReplyTarget();
    if (num === null) { showTermReplyTarget(); return; }  // the command ran or the item was answered just now
    let output = termSelection();
    let what = 'the selection';
    if (!output) {
      setTermStatus('', 'Reading the terminal…');
      try {
        const response = await fetch('terminal-capture', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
        const data = await response.json();
        if (!data.ok) { setTermStatus('error', data.text || 'failed'); return; }
        output = data.output || '';
        what = 'the terminal text' + (data.window ? ' of ' + data.window : '');
      } catch (err) {
        setTermStatus('error', 'The request failed: ' + err);
        return;
      }
    }
    if (!output.trim()) { setTermStatus('error', 'The terminal shows no text.'); return; }
    showTask(num, false, true);
    const f = replyForms.get(num);
    if (!f) { setTermStatus('error', 'Work item #' + num + ' has no reply box.'); return; }
    f.textarea.value = replyWithOutput(f.textarea.value, output);
    const box = f.form.closest('details');
    if (box) box.open = true;
    f.textarea.dispatchEvent(new Event('input'));  // the draft and the length check
    f.textarea.scrollIntoView({block: 'center', behavior: 'smooth'});
    f.textarea.focus();
    const lines = output.split('\n').length;
    setTermStatus('success', 'Added ' + what + ' (' + lines + (lines === 1 ? ' line' : ' lines') + ') to the reply of #' + num +
      '. It is not sent: check it, then send it.');
  }

  // The host drop-down (#2697): the terminal always shows the selected machine. A select opens its tmux window
  // (terminal-open: the server selects the host's window, starts an ended one again, or makes a new one). The
  // last host is kept in this browser; the first open of the panel shows it (else this machine, "local").
  const TERM_HOST_KEY = 'worklog-term-host';
  let termHostShown = false;  // the first open of the panel selected the last host

  function saveTermHost(host) {
    try { localStorage.setItem(TERM_HOST_KEY, host); } catch (err) { /* not kept */ }
  }

  function storedTermHost() {
    let host = null;
    try { host = localStorage.getItem(TERM_HOST_KEY); } catch (err) { /* none */ }
    return termHostList.some(h => h.name === host) ? host : 'local';
  }

  // Open the host's window. While ttyd's page loads, the tmux session does not run yet: try again.
  async function openTermHost(host) {
    if (!host) return;
    saveTermHost(host);
    setTermStatus('', 'Opening ' + host + '…');
    for (let i = 0; i < 8; i++) {
      if (termHost.value !== host) return;  // the user picked another host
      try {
        const response = await fetch('terminal-open', {method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({host: host})});
        const data = await response.json();
        if (data.ok) { setTermStatus('', ''); termFrame.focus(); return; }
        if (!(response.status === 409 && /does not run/.test(data.text || ''))) { setTermStatus('error', data.text || 'failed'); return; }
      } catch (err) {
        setTermStatus('error', 'The request failed: ' + err);
        return;
      }
      await new Promise(resolve => window.setTimeout(resolve, 1500));
    }
    setTermStatus('error', 'The terminal did not start. Close it and open it again.');
  }

  // ttyd's page (#2657). disableResizeOverlay: ttyd shows a light grey "colsxrows" box for 0.3 s after each resize;
  // on a phone each keyboard open or close, and each show or hide of the address bar, resizes the terminal, so the
  // box flashed white. fontSize: the saved font size from the first paint (ttyd reads its options from the query).
  function termSrc() {
    const size = termFontSize();
    return 'terminal/?disableResizeOverlay=true' + (size === TERM_FONT_BASE ? '' : '&fontSize=' + size);
  }

  // Font size (#2657): from the normal size (ttyd: 13 px) up to 2 times it. The dashboard page keeps it (localStorage).
  const TERM_FONT_BASE = 13;
  const TERM_FONT_SIZES = [1, 1.25, 1.5, 1.75, 2].map(f => Math.round(TERM_FONT_BASE * f));
  const TERM_FONT_KEY = 'worklog-dashboard-term-font';

  function termFontSize() {
    let size = TERM_FONT_BASE;
    try { size = parseInt(localStorage.getItem(TERM_FONT_KEY) || '', 10) || TERM_FONT_BASE; } catch (err) { /* no storage */ }
    return TERM_FONT_SIZES.includes(size) ? size : TERM_FONT_BASE;
  }

  function showTermFontSize() {
    const size = termFontSize();
    const i = TERM_FONT_SIZES.indexOf(size);
    document.getElementById('term-font-size').textContent = Math.round(100 * size / TERM_FONT_BASE) + '%';
    document.getElementById('term-font-down').disabled = i <= 0;
    document.getElementById('term-font-up').disabled = i >= TERM_FONT_SIZES.length - 1;
  }

  // step: -1 smaller, +1 larger, 0 normal. The terminal gets the size, then fits its rows and columns again: ttyd
  // fits on a resize event of its window and tells tmux the new size. The last line stays in view.
  function setTermFont(step) {
    const i = TERM_FONT_SIZES.indexOf(termFontSize());
    const size = step === 0 ? TERM_FONT_BASE : TERM_FONT_SIZES[Math.max(0, Math.min(TERM_FONT_SIZES.length - 1, i + step))];
    try { localStorage.setItem(TERM_FONT_KEY, String(size)); } catch (err) { /* no storage: this page only */ }
    showTermFontSize();
    const term = termObject();
    if (!term) return;
    if (term.options.fontSize !== size) {
      term.options.fontSize = size;
      try {
        // ttyd reads the query again at each reconnect: it must name the new size. No reload.
        termFrame.contentWindow.history.replaceState(null, '', new URL(termSrc(), location.href).href);
        termFrame.contentWindow.dispatchEvent(new Event('resize'));
      } catch (err) { /* not loaded */ }
    }
    termToBottom();
    term.focus();
  }

  function termToBottom() {
    window.setTimeout(() => { const term = termObject(); if (term && typeof term.scrollToBottom === 'function') term.scrollToBottom(); }, 60);
  }

  // The terminal height (#2657). On a phone (or in full screen) the terminal and the key bar fit in the visible
  // viewport (window.visualViewport: the part above the phone keyboard), so the prompt line stays in view. Only the
  // viewport size and the bars above and below the frame set the height, never the frame itself: no resize loop.
  //
  // No refit on a page scroll (#2663). On a phone, a page scroll shows or hides the address bar (about 56 px). Each
  // show or hide changed the viewport height, so the terminal got a new height: xterm fitted again, ttyd told tmux
  // the new size and tmux drew the screen again (the flicker). The fit also scrolled the page back to the terminal
  // while the user scrolled. Now:
  // - The height is the smaller of the visible viewport and the small viewport (100svh: the address bar shown).
  //   The address bar does not change it; the phone keyboard does.
  // - A viewport resize fits once, TERM_FIT_DELAY ms after the last resize event (the address bar and the keyboard
  //   move in steps). A change smaller than TERM_FIT_STEP (more than the address bar, less than a keyboard) does
  //   not fit. visualViewport 'scroll' events do not fit.
  // - The page scrolls to the terminal only when the keyboard opens or closes while the terminal has the focus.
  // - xterm (ttyd's fit) changes its rows and columns only when they change; after a fit the last line is in view.
  const termPhone = window.matchMedia('(max-width: 560px), (pointer: coarse)');
  const TERM_FIT_DELAY = 200;  // ms
  const TERM_FIT_STEP = 100;  // px: the address bar is about 56 px; a phone keyboard is 250 px or more
  let termFull = false;
  let termFitQueued = false;
  let termFitTimer = 0;
  let termView = null;  // {width, height} of the viewport at the last fit

  function viewportHeight() {
    const visible = window.visualViewport ? window.visualViewport.height : window.innerHeight;
    const small = document.getElementById('term-svh').getBoundingClientRect().height;
    return Math.floor(small > 0 ? Math.min(visible, small) : visible);
  }

  function viewportWidth() {
    return Math.round(window.visualViewport ? window.visualViewport.width : window.innerWidth);
  }

  // force: the layout of the box changed (open, full screen, font bar, bars that wrap); else a viewport resize.
  function fitTermBox(force = true) {
    if (termBox.hidden) return;
    const view = {width: viewportWidth(), height: viewportHeight()};
    const last = termView;
    // A small change on a phone or tablet is the address bar: no fit. A desktop window has no address bar that moves.
    if (!force && last && last.width === view.width && termPhone.matches
        && Math.abs(view.height - last.height) < TERM_FIT_STEP) return;
    termView = view;
    if (termFull) {
      termBox.style.top = (window.visualViewport ? window.visualViewport.offsetTop : 0) + 'px';
      termBox.style.height = view.height + 'px';
      termFrame.style.height = '';
      return;
    }
    termBox.style.top = termBox.style.height = '';
    if (!termPhone.matches) { termFrame.style.height = ''; return; }
    const box = termBox.getBoundingClientRect();
    const frame = termFrame.getBoundingClientRect();
    const keys = document.getElementById('term-keys').getBoundingClientRect();
    const around = (frame.top - box.top) + (keys.bottom - frame.bottom) + 8;
    const height = Math.max(160, Math.floor(view.height - around));
    if (Math.abs(height - frame.height) >= 2) termFrame.style.height = height + 'px';
    // The phone keyboard opened or closed while the user types: show the whole box (the prompt and the key bar).
    // Not on other fits: the page stays where the user scrolled it (#2663).
    if (!force && last && document.activeElement === termFrame) {
      const top = termBox.getBoundingClientRect().top;
      if (Math.abs(top) >= 2) window.scrollBy(0, top);
    }
  }

  // The layout of the box changed: fit on the next frame.
  function queueFitTermBox() {
    if (termFitQueued) return;
    termFitQueued = true;
    window.requestAnimationFrame(() => { termFitQueued = false; fitTermBox(true); });
  }

  // The viewport changed size (address bar, keyboard, rotation): one fit when the changes stop.
  function onViewportResize() {
    window.clearTimeout(termFitTimer);
    termFitTimer = window.setTimeout(() => fitTermBox(false), TERM_FIT_DELAY);
  }

  // Full screen (#2657): the box fills the screen with the key bar at the bottom (not ttyd on its own page, which has
  // no key bar). The browser's full screen also hides the address bar where it can; leaving it leaves this mode.
  function setTermFull(on) {
    termFull = on;
    termBox.classList.toggle('term-full', on);
    document.documentElement.classList.toggle('term-full-on', on);
    const button = document.getElementById('term-full');
    button.setAttribute('aria-pressed', on ? 'true' : 'false');
    button.title = on ? 'Leave full screen' : 'Full screen (the key bar stays)';
    button.setAttribute('aria-label', on ? 'Leave full screen' : 'Full screen');
    if (on && termBox.requestFullscreen && !document.fullscreenElement) {
      termBox.requestFullscreen({navigationUI: 'hide'}).catch(() => {});  // not allowed: the box still fills the page
    } else if (!on && document.fullscreenElement && document.exitFullscreen) {
      document.exitFullscreen().catch(() => {});
    }
    fitTermBox();
    termToBottom();
    const term = termObject();
    if (term) term.focus();
  }

  // Each load of ttyd's page: after each resize of the terminal, the last line in view.
  function onTermFrameLoad() {
    try { termFrame.contentWindow.addEventListener('resize', termToBottom); } catch (err) { /* not ttyd's page */ }
  }

  // pick: show the last host (the toggle and a reload with the panel open; not when a command picks the host).
  function showTerminal(open, user = true, pick = false) {
    termBox.hidden = !open;
    termToggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (open && !termFrame.getAttribute('src')) termFrame.setAttribute('src', termSrc());
    if (open) {
      const hosts = loadTermHosts();
      if (pick && !termHostShown) {
        termHostShown = true;
        void hosts.then(() => { termHost.value = storedTermHost(); renderTermBacklog(); void openTermHost(termHost.value); });
      }
      showTermReplyTarget();
      queueFitTermBox();
    }
    if (!open && termFull) setTermFull(false);
    if (user) setOpen('terminal', open);
  }

  function initTermLayout() {
    termFrame.addEventListener('load', onTermFrameLoad);
    (window.visualViewport || window).addEventListener('resize', onViewportResize);  // not 'scroll' (#2663)
    window.addEventListener('orientationchange', onViewportResize);
    termPhone.addEventListener('change', queueFitTermBox);
    // The bars above the frame can change height (the session buttons wrap): fit again.
    if (window.ResizeObserver) new ResizeObserver(queueFitTermBox).observe(termBox.querySelector('.term-bar'));
    // Full screen and font size act on click (the browser's full screen needs one); pointerdown keeps the focus in the terminal.
    document.querySelectorAll('#term-full, #term-font button, #term-font-toggle').forEach(button =>
      button.addEventListener('pointerdown', event => event.preventDefault()));
    document.getElementById('term-full').addEventListener('click', () => setTermFull(!termFull));
    document.addEventListener('fullscreenchange', () => { if (!document.fullscreenElement && termFull) setTermFull(false); });
    const fontToggle = document.getElementById('term-font-toggle');
    const fontBox = document.getElementById('term-font');
    fontToggle.addEventListener('click', () => {
      fontBox.hidden = !fontBox.hidden;
      fontToggle.setAttribute('aria-expanded', fontBox.hidden ? 'false' : 'true');
      showTermFontSize();
      queueFitTermBox();
    });
    document.getElementById('term-font-down').addEventListener('click', () => setTermFont(-1));
    document.getElementById('term-font-up').addEventListener('click', () => setTermFont(1));
    document.getElementById('term-font-reset').addEventListener('click', () => setTermFont(0));
    showTermFontSize();
  }

  async function initTerminal() {
    if (!(await loadTermHosts())) return;  // off, or not for this login
    termToggle.hidden = false;
    termToggle.addEventListener('click', () => showTerminal(termBox.hidden, true, true));
    document.getElementById('term-close').addEventListener('click', () => { showTerminal(false); termToggle.focus(); });  // also leaves full screen
    termHost.addEventListener('change', () => { renderTermBacklog(); void openTermHost(termHost.value); });
    termReply.addEventListener('click', () => void copyTermToReply());
    initTermKeys();
    initTermLayout();
    initPasskey();
    if (isOpen('terminal')) showTerminal(true, false, true);
    else prefetchTerm();
  }

  // #2697: get ttyd's page (191 KB gzipped) into the browser cache a few seconds after the dashboard loads, so
  // the terminal opens at once. The server sends it with an ETag: later loads ask only if it changed (304).
  function prefetchTerm() {
    const go = () => { if (!termFrame.getAttribute('src')) fetch(termSrc()).catch(() => {}); };
    window.setTimeout(() => (window.requestIdleCallback ? window.requestIdleCallback(go, {timeout: 5000}) : go()), 3000);
  }

  loadDrafts();
  initPanels();
  initNewForm();
  void initTerminal();
  initCharts();
  window.setInterval(saveDrafts, DRAFT_EVERY);
  window.addEventListener('beforeunload', saveDrafts);
  search.addEventListener('input', () => { keepView(renderTasks); searchServer(); });
  window.addEventListener('hashchange', () => { const num = hashTask(); if (num !== null) showTask(num); });
  initPreview();
  // Only while the live stream is down: get the state each minute.
  window.setInterval(() => { if (!live || live.readyState !== 1) void refresh(); }, 60000);
  connectLive();
  refresh();
})();
</script>
</body>
</html>
"""
