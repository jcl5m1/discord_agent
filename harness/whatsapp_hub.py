"""WhatsApp hub: one group to reach the agents on every machine (#1588).

The per-channel groups (harness/whatsapp.py) each talk to one agent of this
machine. The hub group talks to the shared worklog instead, so it reaches the
agents on all machines:

- `@agent text` sends `wl send <agent> "text"` as the worker HUB_WORKER;
- an agent's `wl send whatsapp-hub "..."` comes back into the hub group
  (WorklogService calls on_hub_message for messages to HUB_WORKER);
- `add:`, `agents`, `items`, `todo`, `status N`, `#N text` and `help` work the
  worklog from the phone.

No neonize import here: the bridge and the bot wire it up, and the tests run it
with a fake worklog.
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Awaitable, Callable

from .worklog import GONE_AFTER, PERSON_RE, STALE_AFTER

log = logging.getLogger(__name__)

HUB_WORKER = "whatsapp-hub"  # the worklog name of the hub: agents reply to it
HUB_NAME = "Agents hub"
LIST_MAX = 10  # lines in a list reply (a phone screen)
TITLE_MAX = 60

HELP_TEXT = f"""\
*{HUB_NAME}* commands:
@agent text: message an agent
  e.g. @placeframe is the build green?
add: title #topic: new work item
  e.g. add: fix the login page #placeframe
agents: active agents
items: open work items
todo: items waiting for you
status N: one item, e.g. status 1588
#N text: answer the agent on item N
  e.g. #1588 yes, go ahead
help: this list
Agent replies come here."""

_HELP_WORDS = {"help", "?", "/help", "help?"}

# (argv, worker) -> (ok, text): WorklogService.run
RunWl = Callable[[list[str], str], Awaitable[tuple[bool, str]]]


def is_help(text: str) -> bool:
    return text.strip().lower() in _HELP_WORDS


def group_help(inst_name: str, worker: str) -> str:
    """The help text of a per-channel group."""
    return (f"*{inst_name}-bot* talks to one agent: {worker}.\n"
            "Any text here goes to it; its replies come here.\n"
            "stop: interrupt its turn\n"
            "! text: interrupt and send new text\n"
            "help: this list\n"
            f"For agents on all machines, use the *{HUB_NAME}* group (send help there).")


# ------------------------------------------------------------------ state

def _path(data_dir: Path) -> Path:
    return data_dir / "whatsapp_hub.json"


def load_jid(data_dir: Path) -> str | None:
    try:
        return json.loads(_path(data_dir).read_text()).get("jid") or None
    except (OSError, ValueError, AttributeError):
        return None


def save_jid(data_dir: Path, jid: str) -> None:
    path = _path(data_dir)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"jid": jid, "created": time.time()}))
    tmp.replace(path)


# ------------------------------------------------------------------ parsing

def parse(text: str) -> tuple[str, tuple]:
    """A hub message as (command, args). Commands: help, send, add, agents, items, todo,
    status, reply, unknown."""
    text = text.strip()
    low = text.lower()
    if is_help(text):
        return "help", ()
    if m := re.match(r"@(\S+)\s+(.+)$", text, re.DOTALL):
        return "send", (m.group(1).rstrip(":,"), m.group(2).strip())
    if m := re.match(r"add\s*:\s*(.+)$", text, re.DOTALL | re.IGNORECASE):
        body = m.group(1).strip()
        topic = ""
        if t := re.search(r"\s#([A-Za-z][\w./-]*)\s*$", " " + body):
            topic = t.group(1)
            body = (" " + body)[: t.start()].strip()
        return ("add", (body, topic)) if body else ("unknown", ())
    if low in ("agents", "who"):
        return "agents", ()
    if low in ("items", "list"):
        return "items", ()
    if low in ("todo", "to-do", "to do"):
        return "todo", ()
    if m := re.match(r"status\s+#?(\d+)$", low):
        return "status", (int(m.group(1)),)
    if m := re.match(r"#(\d+)\s+(.+)$", text, re.DOTALL):
        return "reply", (int(m.group(1)), m.group(2).strip())
    return "unknown", ()


# ------------------------------------------------------------------ agents

def agent_names(state, now: float | None = None) -> list[str]:
    """The agents a hub message can go to: top-level agents seen in the last GONE_AFTER, newest first."""
    now = time.time() if now is None else now
    names = [(w.seen, name) for name, w in state.workers.items()
             if "@" in name and "/" not in name and not PERSON_RE.match(name)
             and not name.startswith(("coordinator@", "human:")) and now - w.seen < GONE_AFTER]
    return [name for _, name in sorted(names, reverse=True)]


def match_agent(query: str, names: list[str]) -> tuple[str | None, list[str]]:
    """The agent a short name means: (name, []) or (None, candidates; empty if none).

    Order: the full name, then the name before "@", then a prefix of the full name,
    then a prefix of the name before "@". The first rule with one match wins."""
    q = query.strip().lstrip("@").lower()
    if not q:
        return None, []
    rules = (
        lambda n: n.lower() == q,
        lambda n: n.split("@")[0].lower() == q,
        lambda n: n.lower().startswith(q),
        lambda n: n.split("@")[0].lower().startswith(q),
    )
    for rule in rules:
        hits = [n for n in names if rule(n)]
        if len(hits) == 1:
            return hits[0], []
        if hits:
            return None, hits
    return None, []


def short(text: str, n: int = TITLE_MAX) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


def agent_message(text: str) -> str:
    """The text an agent gets for a hub message: it says how to reply."""
    return (f"[WhatsApp hub, from the user's phone] {text}\n"
            f'Reply with: wl send {HUB_WORKER} "..." (short: it goes to a phone).')


def forward_text(sender: str, text: str, task: int | None = None) -> str:
    """An agent's message to HUB_WORKER, as posted in the hub group."""
    re_ = f" (re #{task})" if task else ""
    return f"*{sender}*{re_}:\n{text}"


# ------------------------------------------------------------------ commands

async def handle(text: str, state, run_wl: RunWl, now: float | None = None) -> str:
    """The hub's reply to one owner message. state: the Worklog; run_wl: WorklogService.run."""
    now = time.time() if now is None else now
    cmd, args = parse(text)
    if cmd == "help":
        return HELP_TEXT
    if cmd == "send":
        query, body = args
        name, candidates = match_agent(query, agent_names(state, now))
        if name is None:
            if candidates:
                return f"'{query}' matches {len(candidates)} agents. Use one:\n" + "\n".join(
                    f"@{c}" for c in candidates[:LIST_MAX])
            return f"No agent '{query}'. Send *agents* for the list."
        ok, out = await run_wl(["send", name, agent_message(body)], HUB_WORKER)
        return f"✉️ sent to {name}" if ok else f"❌ {out}"
    if cmd == "add":
        title, topic = args
        argv = ["add", title] + (["--topic", topic] if topic else [])
        ok, out = await run_wl(argv, HUB_WORKER)
        if not ok:
            return f"❌ {out}"
        m = re.search(r"#(\d+)", out)
        return f"➕ added #{m.group(1)}" + (f" [{topic}]" if topic else "") if m else out
    if cmd == "agents":
        return agents_text(state, now)
    if cmd == "items":
        return items_text(state)
    if cmd == "todo":
        return todo_text(state)
    if cmd == "status":
        return status_text(state, args[0])
    if cmd == "reply":
        num, body = args
        task = state.tasks.get(num)
        if task is None:
            return f"No item #{num}."
        if not task.owner:
            ok, out = await run_wl(["note", str(num), f"[comment] {body}"], HUB_WORKER)
            return f"📝 noted on #{num} (no owner now)" if ok else f"❌ {out}"
        ok, out = await run_wl(["send", task.owner, agent_message(body), "--task", str(num)], HUB_WORKER)
        return f"✉️ sent to {task.owner} (re #{num})" if ok else f"❌ {out}"
    return "Unknown command. Send *help* for the list."


def agents_text(state, now: float) -> str:
    names = agent_names(state, now)
    if not names:
        return "No agents seen in the last 3 days."
    lines = []
    for name in names[:LIST_MAX * 2]:
        w = state.workers[name]
        mark = "🟢" if now - w.seen < STALE_AFTER else "⚪"
        held = [t.num for t in state.tasks.values() if t.status == "claimed"
                and t.owner.split("/")[0] == name]
        lines.append(f"{mark} {name}" + (" " + " ".join(f"#{n}" for n in sorted(held)[:3]) if held else ""))
    return "*Agents* (🟢 active, ⚪ stale):\n" + "\n".join(lines)


def items_text(state) -> str:
    open_ = sorted((t for t in state.tasks.values() if t.status in ("open", "claimed")),
                   key=lambda t: (t.prio, -t.num))
    if not open_:
        return "No open items."
    lines = [f"#{t.num} p{t.prio} {'🛠️' if t.status == 'claimed' else '·'} {short(t.title, 50)}"
             for t in open_[:LIST_MAX]]
    more = f"\n…and {len(open_) - LIST_MAX} more" if len(open_) > LIST_MAX else ""
    return f"*Open items* ({len(open_)}, 🛠️ claimed):\n" + "\n".join(lines) + more


def todo_text(state) -> str:
    from .worklog_dashboard import block_reason, waits_for_user

    tasks = sorted(waits_for_user(state), key=lambda t: (t.prio, -t.num))
    if not tasks:
        return "Nothing waits for you."
    lines = [f"#{t.num} {short(t.title, 40)}\n   ↳ {short(block_reason(t), 80)}" for t in tasks[:LIST_MAX]]
    more = f"\n…and {len(tasks) - LIST_MAX} more" if len(tasks) > LIST_MAX else ""
    return (f"*Waiting for you* ({len(tasks)}):\n" + "\n".join(lines) + more
            + "\nAnswer with: #N text")


def status_text(state, num: int) -> str:
    t = state.tasks.get(num)
    if t is None:
        return f"No item #{num}."
    head = f"#{t.num} {t.status}" + (f" by {t.owner}" if t.owner else "") + f" (p{t.prio})"
    last = ""
    if t.status in ("done", "blocked", "dropped") and t.result:
        last = t.result
    elif t.notes:
        last = t.notes[-1][2]
    elif t.progress:
        last = t.progress
    return f"{head}\n{short(t.title, 120)}" + (f"\nLast: {short(last, 300)}" if last else "")
