"""Standalone worklog dashboard server (the unit worklog-dashboard-preview.service).

Serves harness.worklog_dashboard on DASHBOARD_HOST:DASHBOARD_PORT (default
127.0.0.1:8100) under a secret token path. Tailscale Serve maps the tailnet
port to it and adds the Tailscale-User-Login header, which names the sender of
a reply, drop, topic note or new work item. It reads data/worklog.db directly
and makes changes with `bin/wl`, so it runs without the bot.

<token>/state gives the state as a small answer (#2403): finished work items come without their notes and
messages and with a short description and result ("partial"); <token>/task?num=N gives one work item with all of them, and <token>/search?q=TEXT
searches them. The state is kept in memory (EventStore reads only new events) and made in a thread.
<token>/state?statuses=open,blocked gives only the work items of the status chips that the user selected, with
the counts of all statuses (#2406); each filter has its own cache entry and ETag.

<token>/history?window=24h|7d gives the data of the "Over time" charts (harness/dashboard_history.py):
work items from the worklog events; agents from the idle checker's samples in data/idle/; subagents
from the worklog events and the Claude task output files (their times only).

Access (#1422, audit S2): each request must name the token as the first path part, compared in
constant time. A wrong or missing token gets 404 with no data, on every route (page, state, events,
file, history and the POST routes). "/" does not give the token: it goes to the token page only when
the caller shows the token (old link form /?token=...) or the dashboard cookie, which a page under the
token path sets, or when DASHBOARD_ALLOWED_LOGINS names logins and the sender is one of them (#1670).
The access log does not write the token. `python -m harness.dashboard_server --link` prints the link;
`--rotate` writes a new token (then restart the dashboard unit; old links and cookies stop working).

Tailnet only (#1574): every request needs the Tailscale-User-Login header (Tailscale Serve adds it),
no Tailscale-Funnel-Request header, and a login in DASHBOARD_ALLOWED_LOGINS when that is set; else 403
(tailnet_refusal). The server does not start on a DASHBOARD_HOST that is not loopback. The web terminal
(<token>/terminal/, harness/web_terminal.py) and passkey approval (<token>/passkey-*, harness/passkey_web.py,
#2649) also need a login in DASHBOARD_TERMINAL_USERS.

Shared files (#2408): /f/<files token>/<channel>/<path> serves DATA_DIR/files/ read-only as real pages, so a
host without PUBLIC_BASE_URL has a stable tailnet link for HTML reports (harness/files.py: link_base). The files
token (config.DASHBOARD_FILES_TOKEN_FILE) is not the dashboard token, so a report page can not learn the dashboard
token from its own URL, and these answers never set the dashboard cookie. The tailnet checks apply. No path outside
the folder (also through a symlink) and no dotfile is served. Each answer has the header
"Content-Security-Policy: sandbox allow-scripts allow-popups": the page runs in an opaque origin, so it can not
read cookies or localStorage or make same-origin requests to the dashboard. A folder gives a simple index.

It also serves the read-only topic feed (harness/feed.py, GET /api/feed with a key from
`wl feed-key add`) on its own port, FEED_HOST:FEED_PORT (default 127.0.0.1:8092), and at
/api/feed on the dashboard port (the feed key is the access check there). The feed port serves
nothing else. Publish it only on the tailnet (Tailscale Serve), not with Tailscale Funnel (audit S1).

    python -m harness.dashboard_server
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import hashlib
import hmac
import html
import ipaddress
import logging
import json
import mimetypes
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
from contextlib import closing
from pathlib import Path

from aiohttp import web

from . import config, dashboard_history, feed as feed_mod, files, idlemon, passkey_web, web_terminal
from . import worklog_dashboard as wd
from .access_log import RedactingAccessLogger
from .worklog import TEXT_MAX, Worklog
from .worklog_dashboard import file_response, page, snapshot

log = logging.getLogger("discord_agent.dashboard")
MACHINE = socket.gethostname().split(".")[0]
WORKLOG_DB = config.DATA_DIR / "worklog.db"
WL = str(config.BASE_DIR / "bin" / "wl")
NO_STORE = {"Cache-Control": "no-store"}


def load_token(path: Path = config.DASHBOARD_TOKEN_FILE, legacy: Path = config.DASHBOARD_LEGACY_TOKEN_FILE) -> str:
    """The token stays the same across restarts, so links and open pages keep working.

    On first run the token of the old preview server is copied, so its link still works.
    """
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        if legacy.exists() and legacy.read_text().strip():
            shutil.copyfile(legacy, path)
        else:
            path.write_text(secrets.token_urlsafe(24))
        path.chmod(0o600)
    return path.read_text().strip()


def sender(request) -> str:
    """Who replies: the Tailscale login that Tailscale Serve adds, else a fixed name."""
    login = request.headers.get("Tailscale-User-Login", "").strip()
    return login if login and " " not in login and len(login) <= 100 else "human:dashboard"


def load_events() -> list[tuple[int, dict]]:
    with closing(sqlite3.connect(WORKLOG_DB, timeout=DB_TIMEOUT)) as db:
        return [(event_id, json.loads(payload))
                for event_id, payload in db.execute("select id, json from events order by id")]


def load_state() -> Worklog:
    """A new state from all events (a full replay). The routes use STORE, which reads only new events."""
    state = Worklog()
    for event_id, ev in load_events():
        state.apply(event_id, ev)
    return state


DB_TIMEOUT = 10  # seconds a read waits for a writer's lock (the worklog database is in rollback-journal mode)


class EventStore:
    """The worklog events and state in memory (#2403).

    A full replay of all events took about 0.5 s per request (55,000 events, 2026-12); with a busy disk it
    took much longer. refresh() reads only the events added since the last refresh. An event with a smaller
    id than the newest one (it came in out of order) or a removed event makes it read all events again,
    as WorklogService does. When the database cannot be read (locked by a writer on a stalled disk), the
    last state stays. Requests run in threads: read() holds the lock while fn uses the state."""

    def __init__(self):
        self.lock = threading.Lock()
        self._reset(None)

    def _reset(self, path) -> None:
        self.path, self.events, self.state, self.version = path, [], Worklog(), 0

    def _refresh(self) -> None:
        if self.path != WORKLOG_DB:  # tests change WORKLOG_DB
            self._reset(WORKLOG_DB)
        try:
            with closing(sqlite3.connect(WORKLOG_DB, timeout=DB_TIMEOUT)) as db:
                db.execute("begin")  # one read snapshot for the count and the rows
                count, top = db.execute("select count(*), max(id) from events").fetchone()
                last = self.events[-1][0] if self.events else None
                if count == len(self.events) and top == last:
                    return
                rows = [] if last is None else db.execute(
                    "select id, json from events where id > ? order by id", (last,)).fetchall()
                full = last is None or len(self.events) + len(rows) != count
                if full:
                    rows = db.execute("select id, json from events order by id").fetchall()
        except sqlite3.Error as e:
            if not self.version:
                raise
            log.warning("dashboard: worklog database not read (%s); the last state stays", e)
            return
        if full:
            self.events, self.state = [], Worklog()
        for event_id, payload in rows:
            ev = json.loads(payload)
            self.events.append((event_id, ev))
            self.state.apply(event_id, ev)
        self.version += 1

    def read(self, fn):
        """fn(state, events) with the newest state, under the lock (the state is changed in place)."""
        with self.lock:
            self._refresh()
            return fn(self.state, self.events)


STORE = EventStore()
STATE_TTL = 5  # seconds: the state answer is made again after a worklog change, else at most this often
# Finished work items: the state answer sends all their text only on request (route "task"), so the first
# load is small (#2403: 15 MB with it, 2026-12; see light()).
LIGHT_STATUSES = ("done", "dropped")
# #2697: the state answer sends only the finished work items changed in the last RECENT seconds (and those of
# the To-do); the page asks for the older ones with older=1 ("Show older"). 2026-12: 2,550 finished items made
# 2.7 MB of the 4.4 MB answer, 1.1 MB gzipped, about 10 s on a phone over a slow link.
RECENT = 48 * 3600


# The statuses of the page's filter chips. GET state?statuses=open,blocked sends only the work items with these
# statuses (#2406: the page asks for the chips the user selected), and the counts of all statuses.
STATUSES = ("open", "claimed", "blocked", "done", "dropped")


def status_filter(query) -> tuple[str, ...] | None:
    """The statuses of a "statuses" parameter (known ones, sorted), or None for all work items (no parameter,
    or all statuses). An empty parameter gives (): no work items, only the counts."""
    raw = query.get("statuses")
    if raw is None:
        return None
    names = tuple(sorted({name.strip().lower() for name in raw.split(",")} & set(STATUSES)))
    return None if names == tuple(sorted(STATUSES)) else names


def status_counts(tasks) -> dict:
    """The number of work items per status, "other" (an unknown status), "total", and "waiting" (open items
    that are not ready work, see worklog_dashboard.waiting()): the chips show them for all work items."""
    counts = {status: 0 for status in STATUSES} | {"other": 0, "total": len(tasks), "waiting": 0}
    for task in tasks:
        counts[task["status"] if task["status"] in STATUSES else "other"] += 1
        counts["waiting"] += task["status"] == "open" and bool(task.get("waiting"))
    return counts


def _search_text(task) -> str:
    """The text the page searches in a work item (searchText() in the page), with all notes and messages."""
    parts = [task["num"], task["title"], task["desc"], task["topic"], task["topic_path"], *(task.get("files") or []),
             task["status"], task["owner"], task["created_by"], task["progress"], task["result"], *task["after"]]
    parts += [f"{n.get('by') or ''} {n.get('text') or ''}" for n in task["notes"]]
    parts += [f"{m.get('sender') or ''} {m.get('to') or ''} {m.get('text') or ''}" for m in task["thread"]]
    return " ".join("" if part is None else str(part) for part in parts).lower()


class Body:
    """One JSON answer: the bytes, gzipped, and its ETag."""

    def __init__(self, data: dict):
        self.body = json.dumps(data, separators=(",", ":")).encode()
        self.gzip = gzip.compress(self.body, compresslevel=5)
        self.etag = '"' + hashlib.sha256(self.body).hexdigest()[:32] + '"'


class StateAnswer:
    """One state answer: the full data (for the server), the light JSON for the page per status filter (also
    gzipped, with an ETag; made when first asked), and the search text of each work item (route "search")."""

    def __init__(self, key: tuple, data: dict):
        self.key, self.data = key, data
        self.tasks = {task["num"]: task for task in data["tasks"]}
        self._light = {k: v for k, v in light(data).items() if k not in PAGE_UNUSED}
        self._light["counts"] = status_counts(data["tasks"])
        self._light["statuses"] = list(STATUSES)
        todo = {item["num"] for group in data["todo"] for item in group.get("items", [])}
        since = (data.get("generated_at") or time.time()) - RECENT
        # The old finished work items: not in the answer without older=1 (see RECENT).
        self.old = {t["num"] for t in data["tasks"]
                    if t["status"] in LIGHT_STATUSES and (t["updated"] or 0) < since and t["num"] not in todo}
        self._bodies: dict[tuple | None, Body] = {}
        self._body_lock = threading.Lock()
        self._search: dict[int, str] | None = None

    def answer(self, statuses: tuple[str, ...] | None, older: bool = False) -> Body:
        """The light state with the work items of these statuses (None: all). Also in it: the work items of
        the To-do (the page opens them in the preview), "counts" (all work items), "statuses" (the statuses
        sent) and "topic_names" (the topics of all work items, for the topic box of the new work item form).
        Without older, the old finished work items are not in it (see RECENT): "older" gives their number per
        status (of the statuses sent)."""
        with self._body_lock:
            body = self._bodies.get((statuses, older))
            if body is None:
                data = self._light
                if statuses is not None:
                    todo = {item["num"] for group in data["todo"] for item in group.get("items", [])}
                    data = {**data, "statuses": list(statuses),
                            "tasks": [t for t in data["tasks"] if t["status"] in statuses or t["num"] in todo],
                            "topic_names": sorted({t["topic_path"] or t["topic"] for t in data["tasks"] if t["topic"]})}
                left = {}
                if not older:
                    kept = []
                    for t in data["tasks"]:
                        if t["num"] in self.old:
                            left[t["status"]] = left.get(t["status"], 0) + 1
                        else:
                            kept.append(t)
                    data = {**data, "tasks": kept}
                data = {**data, "older": left, "older_loaded": older}
                body = self._bodies[(statuses, older)] = Body(data)
            return body

    def search(self, query: str, statuses: tuple[str, ...] | None = None) -> tuple[list[int], dict]:
        """The work items whose text holds the query (any case), as the page's search but also in the notes and
        messages that the light state leaves out: (the nums with these statuses (None: all), {status: count}
        of the hits with other statuses, which the page does not show). The nums include old finished work
        items (see RECENT): the page tells the user to show them."""
        if self._search is None:
            self._search = {task["num"]: _search_text(task) for task in self.data["tasks"]}
        query = query.strip().lower()
        nums, others = [], {}
        for num, text in self._search.items():
            if query and query in text:
                status = self.tasks[num]["status"]
                if statuses is None or status in statuses:
                    nums.append(num)
                else:
                    others[status] = others.get(status, 0) + 1
        return nums, others


LIGHT_TEXT = 300  # characters of a finished work item's description and result in the light state
# Keys of the snapshot that the page does not use (#2697: "workers", all agents ever seen, was 267 KB).
PAGE_UNUSED = ("workers",)


def _cut(text):
    return text[:LIGHT_TEXT - 1] + "…" if isinstance(text, str) and len(text) > LIGHT_TEXT else text


def light(data: dict) -> dict:
    """The state for the page. A work item has no messages and only its last note, cut to LIGHT_TEXT characters
    (the summary line shows it); with the counts notes_n and thread_n and "partial": true. A finished work item
    also has its description and result cut to LIGHT_TEXT characters, and no note when it has a result (the
    summary line shows the result). The page gets all of it with the route "task" when the user opens the work
    item. #2697: the notes and messages of the 150 open, claimed and blocked items were 1.1 MB."""
    tasks = []
    for task in data["tasks"]:
        finished = task["status"] in LIGHT_STATUSES
        notes = [] if finished and task["result"] else [{**n, "text": _cut(n["text"])} for n in task["notes"][-1:]]
        cut = {**task, "notes": notes, "thread": []}
        if finished:
            cut.update(desc=_cut(task["desc"]), result=_cut(task["result"]))
        if cut != task:
            task = {**cut, "notes_n": len(task["notes"]), "thread_n": len(task["thread"]), "partial": True}
        tasks.append(task)
    return {**data, "tasks": tasks}


_state_cache: list = [None]
_state_lock = threading.Lock()


def state_answer(now: float | None = None) -> StateAnswer:
    """The state answer, made again after a worklog change or after STATE_TTL seconds. Blocking: call it in
    a thread (asyncio.to_thread), never on the event loop."""
    now = time.time() if now is None else now
    with _state_lock:
        def make(state, events):
            key = (STORE.path, STORE.version, int(now // STATE_TTL))
            cached = _state_cache[0]
            if cached is not None and cached.key == key:
                return cached
            data = snapshot(state, MACHINE, now)
            data["agents_now"] = idlemon.view(state)
            return StateAnswer(key, data)
        answer = STORE.read(make)
        _state_cache[0] = answer
        return answer


def read_state(fn):
    """fn(state) with the newest worklog state of STORE (it reads only new events; load_state() replays all
    events, about 0.5 s). Blocking: call it in a thread. fn must not keep or change the state."""
    return STORE.read(lambda state, _events: fn(state))


def current_state() -> dict:
    return state_answer().data


async def find_task(num) -> dict | None:
    """The work item (full data) from the state answer, or None."""
    if type(num) is not int:
        return None
    return (await asyncio.to_thread(state_answer)).tasks.get(num)


def last_event_id() -> int:
    with closing(sqlite3.connect(WORKLOG_DB, timeout=DB_TIMEOUT)) as db:
        return db.execute("select max(id) from events").fetchone()[0] or 0


WL_TIMEOUT = 60  # seconds


class WlError(Exception):
    """`wl` did not run to the end (a timeout, or it could not start): the dashboard gets JSON with this text."""

    def __init__(self, text: str, status: int = 504):
        super().__init__(text)
        self.text, self.status = text, status


def _harness_hint() -> str:
    from . import service  # here: only on an error
    state = service.freezer_state(service.BOT_UNIT)
    if state in ("frozen", "freezing"):
        return (f" The harness unit {service.BOT_UNIT} is {state}: run `systemctl --user thaw {service.BOT_UNIT}` "
                "(the watchdog also thaws it within a minute or two).")
    return " The harness is busy or hung; try again in a minute, or check `journalctl --user -u discord-agent`."


async def _wl(request, argv: list[str]):
    """Run `wl` as the request's sender in a thread; returns the CompletedProcess.

    Raises WlError when wl does not finish in WL_TIMEOUT seconds or does not start."""
    cmd = [sys.executable, WL, "--as", sender(request), *argv]
    try:
        return await asyncio.to_thread(subprocess.run, cmd, capture_output=True, text=True, timeout=WL_TIMEOUT,
                                       cwd=config.BASE_DIR)
    except subprocess.TimeoutExpired:
        hint = await asyncio.to_thread(_harness_hint)
        raise WlError(f"`wl {argv[0]}` got no answer from the harness in {WL_TIMEOUT} s. The change is not "
                      f"confirmed: the harness can still apply it when it answers again, so check the list "
                      f"before you try again.{hint}", 504) from None
    except OSError as e:
        raise WlError(f"`wl {argv[0]}` could not start: {e}", 502) from None


async def _wl_more(request, argv: list[str]) -> None:
    """A follow-up wl call after the main change (a note, a message): its failure is logged, not returned."""
    try:
        await _wl(request, argv)
    except WlError as e:
        log.warning("dashboard: follow-up wl %s failed: %s", argv[0], e.text)


@web.middleware
async def _json_errors(request, handler):
    """A POST always gets JSON {"ok": false, "text": ...}, never aiohttp's plain 500 page."""
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except WlError as e:
        return web.json_response({"ok": False, "text": e.text}, status=e.status, headers=NO_STORE)
    except Exception as e:
        if request.method != "POST":
            raise
        log.exception("dashboard: %s %s failed", request.method, request.path)
        return web.json_response({"ok": False, "text": f"the dashboard server failed: {type(e).__name__}: {e}"},
                                 status=500, headers=NO_STORE)


def _result(result, fail_status: int = 409, **extra) -> web.Response:
    return web.json_response(
        {"ok": result.returncode == 0, "text": result.stdout.strip() or result.stderr.strip(), **extra},
        status=200 if result.returncode == 0 else fail_status, headers=NO_STORE)


async def _body(request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        body = {}
    return body if isinstance(body, dict) else {}


async def file(request):
    query = request.query
    status, headers, body = await asyncio.to_thread(STORE.read, lambda state, _: file_response(state, MACHINE, query))
    if isinstance(body, Path):
        return await files.gated_response(request, "", body, headers) or web.FileResponse(body, headers=headers)
    return web.Response(status=status, headers=headers, text=body if status != 302 else None)


_page_cache: list = [None]  # (text, gzipped bytes, ETag)


def cached_response(request, body: bytes, gz: bytes, etag: str, content_type: str, charset=None) -> web.Response:
    """The body, gzipped when the browser takes it, or 304 when the browser has it (If-None-Match).
    "no-cache": the browser keeps it but asks each time (one small request when nothing changed)."""
    headers = {"Cache-Control": "no-cache", "ETag": etag, "Vary": "Accept-Encoding"}
    if etag in [t.strip() for t in request.headers.get("If-None-Match", "").split(",")]:
        return web.Response(status=304, headers=headers)
    if "gzip" in request.headers.get("Accept-Encoding", "").lower():
        return web.Response(body=gz, content_type=content_type, charset=charset,
                            headers={**headers, "Content-Encoding": "gzip"})
    return web.Response(body=body, content_type=content_type, charset=charset, headers=headers)


async def dashboard(request):
    """The page (#2697: 209 KB, 56 KB gzipped; 304 when the browser has it)."""
    text = page()
    cached = _page_cache[0]
    if cached is None or cached[0] != text:
        body = text.encode()
        cached = _page_cache[0] = (text, body, gzip.compress(body, compresslevel=6),
                                   '"' + hashlib.sha256(body).hexdigest()[:32] + '"')
    return cached_response(request, cached[1], cached[2], cached[3], "text/html", "utf-8")


async def state(request):
    """The light state (see light()): made in a thread and kept STATE_TTL seconds, gzipped when the browser
    takes it, and 304 when the page has it already (ETag: the page asks at load and after each change).
    statuses=open,blocked: only the work items with these statuses (see StateAnswer.answer), cached per filter."""
    statuses = status_filter(request.query)
    older = request.query.get("older") == "1"
    answer = await asyncio.to_thread(lambda: state_answer().answer(statuses, older))
    return cached_response(request, answer.body, answer.gzip, answer.etag, "application/json")


async def task_detail(request):
    """GET task?num=N: all data of one work item (also the notes and messages that the light state leaves out)."""
    try:
        num = int(request.query.get("num", ""))
    except ValueError:
        num = None
    task = await find_task(num)
    if task is None:
        return web.json_response({"ok": False, "text": f"no task #{request.query.get('num', '')}"[:80]},
                                 status=404, headers=NO_STORE)
    response = web.json_response(task, headers=NO_STORE)
    response.enable_compression()
    return response


async def search(request):
    """GET search?q=TEXT[&statuses=open,blocked]: {"q", "nums": [...], "others": {status: count}}: the work items
    whose text holds TEXT, also in the notes and messages that the light state leaves out. nums: those with the
    statuses (all when none are given); others: the number of hits with the other statuses (not loaded); older: the
    number of nums that are old finished work items (see RECENT)."""
    query = request.query.get("q", "")[:200]
    statuses = status_filter(request.query)
    answer = await asyncio.to_thread(state_answer)
    nums, others = await asyncio.to_thread(answer.search, query, statuses)
    older = sum(num in answer.old for num in nums)  # hits that the state without older=1 leaves out
    return web.json_response({"q": query, "nums": nums, "others": others, "older": older}, headers=NO_STORE)


SAMPLES = dashboard_history.SampleReader(config.DATA_DIR / "idle")
_history_cache: dict[str, tuple[tuple, dict]] = {}  # window -> (key, data)
_history_lock = threading.Lock()  # requests run in threads; SAMPLES is not thread-safe


def history_data(window: str, now: float | None = None) -> dict:
    """The chart data; made again after a worklog change or once a minute (the samples are per minute)."""
    now = time.time() if now is None else now
    with _history_lock:
        version, events = STORE.read(lambda _, evs: (STORE.version, list(evs)))
        key = (STORE.path, version, int(now // 60))
        cached = _history_cache.get(window)
        if cached and cached[0] == key:
            return cached[1]
        data = dashboard_history.build(events, SAMPLES, window, now, sessions=dashboard_history.sessions_of(events))
        _history_cache[window] = (key, data)
        return data


async def history(request):
    """GET history?window=24h|7d: agents and subagents (working, idle) and work items (open, claimed,
    blocked) over time."""
    window = request.query.get("window", dashboard_history.DEFAULT_WINDOW)
    if window not in dashboard_history.WINDOWS:
        return web.json_response({"ok": False, "text": "window must be one of: " + ", ".join(dashboard_history.WINDOWS)},
                                 status=400, headers=NO_STORE)
    return web.json_response(await asyncio.to_thread(history_data, window), headers=NO_STORE)


async def reply(request):
    body = await _body(request)
    num = body.get("task")
    text = body.get("text", "")
    text = text.strip() if isinstance(text, str) else ""
    if type(num) is not int or not 1 <= len(text) <= TEXT_MAX:
        return web.json_response({"ok": False, "text": f"task and 1-{TEXT_MAX} characters of text required"},
                                 status=400)
    task = await find_task(num)
    if task is None:
        return web.json_response({"ok": False, "text": f"no task #{num}"}, status=400)
    who = sender(request)
    if task["status"] in ("done", "dropped"):
        # A reply on a finished work item reopens it (as WorklogService._dashboard_reopen).
        agent = task["owner"]
        result = await _wl(request, ["reopen", str(num)])
        if result.returncode != 0:
            return web.json_response({"ok": False, "text": result.stdout.strip() or result.stderr.strip()}, status=409)
        await _wl_more(request, ["note", str(num), f"[reopened] {text}"])
        if agent and agent != who:
            await _wl_more(request, ["send", agent, f"#{num} '{task['title']}' was {task['status']}; {who} reopened it "
                                f"from the dashboard. It is open and unclaimed again; the harness dispatches it, or "
                                f"claim it (`wl claim {num}`) if you continue it. The reply: {text}", "--task", str(num)])
        return web.json_response({"ok": True, "text": f"#{num} reopened", "reopened": True, "status": "open",
                                  "agent": agent or None, "thread": None}, headers=NO_STORE)
    if task["status"] == "blocked":
        # A reply to a block takes the work item off the To-do queue (#2701): a "[user reply]" note, then the
        # item goes back to its agent (claimed again, or open when no agent is live) with the reply.
        command = body.get("command") if isinstance(body.get("command"), str) else ""
        command = wd.passkey_form(command)[:wd.COMMAND_MAX] if command else ""
        about = f"About `{command}`: " if command else ""
        result = await _wl(request, ["note", str(num), f"{wd.USER_REPLY} {about}{text}"])
        if result.returncode != 0:
            return _result(result)
        if body.get("focus") is True and task.get("focus_agent"):
            await _wl_more(request, ["focus", task["focus_agent"], str(num)])
        later = []
        did = await asyncio.to_thread(
            hand_back, num, who, f"{who} replied to your block on #{num} '{task['title']}': {about}{text}",
            "the user replied to the block", later)
        in_background(later)
        return web.json_response({"ok": True, "text": f"#{num}: reply noted; {did}", "unblocked": did,
                                  "thread": None}, headers=NO_STORE)
    if not task["owner"]:
        result = await _wl(request, ["note", str(num), f"[comment] {text}"])
    else:
        if body.get("focus") is True and task.get("focus_agent"):
            await _wl_more(request, ["focus", task["focus_agent"], str(num)])
        result = await _wl(request, ["send", task["owner"], text, "--task", str(num)])
    return _result(result)


# The answers of the user (Reply, Done, the terminal bar) answer as soon as their note is written (#2704): a wl
# write takes about 3 s (the harness posts it to Discord), and the hand back (claim or release, then a message)
# is two more. With `later` (a list), the slow steps go into it as calls without arguments; the route runs them
# in a background task after its answer (in_background). The answer then tells what the steps will do.
BACKGROUND: set = set()


def in_background(calls: list) -> None:
    """Run the blocking calls of `calls` one after the other in a thread, after the answer of the route."""
    if not calls:
        return

    def run_all():
        for call in calls:
            try:
                call()
            except Exception:  # noqa: BLE001 - a background step must not stop the others
                log.exception("dashboard: a background step failed")

    task = asyncio.get_running_loop().create_task(asyncio.to_thread(run_all))
    BACKGROUND.add(task)
    task.add_done_callback(BACKGROUND.discard)


async def settle() -> None:
    """Wait for the background steps (the tests)."""
    while BACKGROUND:
        await asyncio.gather(*list(BACKGROUND), return_exceptions=True)


def hand_back(num: int, who: str, message: str, why: str, later: list | None = None) -> str:
    """Take blocked work item `num` off the To-do queue and tell its agent (worklog_dashboard.hand_back_steps):
    "claimed by <agent>", "open", or "not blocked". Blocking: call it in a thread. With `later`, the wl calls go
    into it and the result is the plan (claimed by the live agent, else open)."""
    steps = read_state(lambda state: wd.hand_back_steps(state, num, who, message, why)
                       if num in state.tasks and state.tasks[num].status == "blocked" else None)
    if steps is None:
        return "not blocked"
    if later is not None:
        later.append(lambda: wd.run_hand_back(passkey_web.WL_RUNNER, num, *steps))
        return f"claimed by {steps[0]}" if steps[1] else "open"
    return wd.run_hand_back(passkey_web.WL_RUNNER, num, *steps)


def user_reply(num: int, who: str, text: str, later: list | None = None) -> dict:
    """A reply on blocked work item `num` from the terminal bar (#2701): a "[user reply]" note, then the item
    goes back to its agent with the text (as reply). Blocking. Returns {"ok", "text", "did"}."""
    title = read_state(lambda state: state.tasks[num].title
                       if num in state.tasks and state.tasks[num].status == "blocked" else None)
    if title is None:
        return {"ok": False, "text": f"#{num} is not blocked any more", "did": ""}
    if not passkey_web.WL_RUNNER(who, ["note", str(num), f"{wd.USER_REPLY} {text}"]):
        return {"ok": False, "text": f"wl note on #{num} failed", "did": ""}
    did = hand_back(num, who, f"{who} replied to your block on #{num} '{title}': {text}",
                    "the user replied to the block", later)
    return {"ok": True, "text": f"#{num}: reply noted; {did}", "did": did}


def command_done(num: int, who: str, command: str, how: str, reply: str = "", ok: bool = True,
                 tail: str = "", later: list | None = None) -> dict:
    """The user did a command of the block of work item `num` (#2701): "Done" on the dashboard, or a run in
    the dashboard terminal (how: where it ran). ok: a "[user done]" note; when no command of the block is
    left, the item goes back to its agent (hand_back). Not ok (a terminal run with an exit code other than 0):
    a "[terminal failed]" note with the end of the output; the block stays and the agent gets the note.
    Blocking. Returns {"ok", "text", "did"}."""
    found = read_state(lambda state: (lambda task: None if task is None or task.status != "blocked" else
                                      (wd.block_command(task, command), task.title, wd.passkey_left(task, command)[1]))
                       (state.tasks.get(num)))
    if found is None or found[0] is None:
        return {"ok": False, "text": f"#{num} is not blocked, or the command is not in its block (it changed)",
                "did": ""}
    cmd, title, left = found
    end = f"\nReply: {reply}" if reply else ""
    out = f"\nOutput end:\n```\n{tail}\n```" if tail else ""
    if not ok:
        note = f"{wd.TERMINAL_FAILED} {how}. Command: `{cmd}`.{out}{end}"
        passkey_web.WL_RUNNER(who, ["note", str(num), note])
        told = _tell(num, who, f"A command of your block on #{num} '{title}' failed in the dashboard terminal. "
                               f"#{num} stays blocked. {note}", later)
        return {"ok": True, "text": f"#{num}: failure noted; " + (f"{told} was told" if told else "no agent"),
                "did": "failed"}
    note = f"{wd.USER_DONE} {how}. Command: `{cmd}`.{out}{end}"
    if not passkey_web.WL_RUNNER(who, ["note", str(num), note]):
        return {"ok": False, "text": f"wl note on #{num} failed", "did": ""}
    if left:
        if reply:
            _tell(num, who, f"{who} did `{cmd}` of your block on #{num} ({len(left)} command(s) left): {reply}", later)
        return {"ok": True, "text": f"#{num}: done noted; {len(left)} command(s) left", "did": "left"}
    did = hand_back(num, who, f"{who} did the command(s) of your block on #{num} '{title}': `{cmd}` "
                              f"({how}).{' Reply: ' + reply if reply else ''}", "the user did the blocked command", later)
    return {"ok": True, "text": f"#{num}: done noted; {did}", "did": did}


def _tell(num: int, who: str, message: str, later: list | None = None) -> str:
    """Tell the agent of work item `num` (worklog_dashboard.tell_owner); the item stays blocked. Returns the agent.
    With `later`, the wl calls go into it and the result is the agent that will get the message."""
    if later is None:
        state = load_state()
        return wd.tell_owner(passkey_web.WL_RUNNER, state, num, who, message) if num in state.tasks else ""
    target = read_state(lambda state: wd.hand_back_target(state, state.tasks[num].owner, None, state.tasks[num])[0]
                        if num in state.tasks else "")
    if target:
        later.append(lambda: _tell(num, who, message))
    return target


async def done(request):
    """POST <token>/command-done {"task", "command", "text" (optional)}: the user ran a command of the
    item's block themselves (#2701)."""
    body = await _body(request)
    num = body.get("task")
    command = body.get("command")
    text = body.get("text", "")
    text = text.strip() if isinstance(text, str) else ""
    if type(num) is not int or not isinstance(command, str) or not command.strip() or len(text) > TEXT_MAX \
            or len(command) > wd.COMMAND_MAX:
        return web.json_response({"ok": False, "text": f"task, command and 0-{TEXT_MAX} characters of text required"},
                                 status=400)
    later = []
    out = await asyncio.to_thread(command_done, num, sender(request), command,
                                  "Done on the dashboard: the user ran it", text, True, "", later)
    in_background(later)
    return web.json_response(out, status=200 if out["ok"] else 409, headers=NO_STORE)


async def focus(request):
    """Start or end a focus ({"agent" or "task", "off"}), or interrupt an agent ({"interrupt"})."""
    body = await _body(request)
    agent = body.get("agent") if isinstance(body.get("agent"), str) else ""
    num = body.get("task") if type(body.get("task")) is int else 0
    if not agent and num:
        task = await find_task(num)
        agent = (task or {}).get("focus_agent", "")
    if not agent or not re.fullmatch(r"\w[\w.@:/-]{0,99}", agent):
        return web.json_response({"ok": False, "text": "an agent or a work item with an agent is required"},
                                 status=400)
    if body.get("interrupt") is True:
        argv = ["interrupt", agent]
    elif body.get("off") is True or not num:
        argv = ["focus", agent, "off"]
    else:
        argv = ["focus", agent, str(num)]
    return _result(await _wl(request, argv))


async def drop(request):
    body = await _body(request)
    num = body.get("task")
    reason = body.get("reason", "")
    reason = reason.strip() if isinstance(reason, str) else ""
    task = await find_task(num)
    if type(num) is not int or task is None:
        return web.json_response({"ok": False, "text": f"no task #{num}"}, status=400)
    if task["status"] in ("done", "dropped"):
        return web.json_response({"ok": False, "text": f"task #{num} is already {task['status']}"}, status=409)
    result = await _wl(request, ["drop", str(num), reason or "Dropped from the dashboard", "--force"])
    if result.returncode == 0 and task["owner"]:
        text = f"The user dropped #{num} from the dashboard. Stop work on it." + (f" Reason: {reason}" if reason else "")
        await _wl_more(request, ["send", task["owner"], text, "--task", str(num)])
    return _result(result)


async def topic(request):
    """A note or a web link on a topic's details (as WorklogService._dashboard_topic)."""
    body = await _body(request)
    fields = {k: body.get(k, "") for k in ("note", "link", "label", "unlink")}
    # "area": the old field name (and the old endpoint, routed to this handler).
    fields["topic"] = body.get("topic") if "topic" in body else body.get("area", "")
    if not all(isinstance(v, str) for v in fields.values()) or not fields["topic"].strip() \
            or not any(fields[k].strip() for k in ("note", "link", "unlink")) or len(fields["note"]) > 4000:
        return web.json_response(
            {"ok": False, "text": "topic, and a note (at most 4000 characters), link or unlink required"}, status=400)
    argv = ["topic", fields["topic"].strip()]
    for key in ("note", "link", "label", "unlink"):
        if fields[key].strip():
            argv += [f"--{key}", fields[key].strip()]
    return _result(await _wl(request, argv), fail_status=400)


async def add(request):
    """A new work item from the dashboard; the harness offers it to an idle agent of its topic."""
    body = await _body(request)
    title, desc, prio = (body.get(k) for k in ("title", "desc", "prio"))
    topic_name = body.get("topic") if "topic" in body else body.get("area")  # "area": the old field name
    desc = "" if desc is None else desc
    prio = 2 if prio is None else prio
    if not (isinstance(title, str) and isinstance(desc, str) and isinstance(topic_name, str)
            and type(prio) is int and 1 <= prio <= 3 and 1 <= len(title.strip()) <= 200
            and len(desc.strip()) <= TEXT_MAX and 1 <= len(topic_name.strip()) <= 60):
        return web.json_response({"ok": False, "text": "title (1-200 characters), topic (1-60 characters), "
                                                       f"description (at most {TEXT_MAX} characters) and priority 1-3 required"},
                                 status=400)
    result = await _wl(request, ["add", f"--desc={desc.strip()}", f"--topic={topic_name.strip()}", f"--prio={prio}",
                                 "--", title.strip()])
    m = re.search(r"added #(\d+)", result.stdout.strip() or result.stderr.strip()) if result.returncode == 0 else None
    return _result(result, num=int(m.group(1)) if m else None)


async def events(request):
    """Server-sent events: one line after each worklog change (checked each second)."""
    response = web.StreamResponse(headers={"Content-Type": "text/event-stream", **NO_STORE})
    await response.prepare(request)
    last, quiet = await asyncio.to_thread(last_event_id), 0
    try:
        await response.write(b"retry: 3000\n\n")
        while True:
            await asyncio.sleep(1)
            try:
                now = await asyncio.to_thread(last_event_id)
            except sqlite3.Error:  # a writer holds the lock (a stalled disk): try again in a second
                continue
            if now != last:
                last, quiet = now, 0
                await response.write(f"data: {now}\n\n".encode())
            else:
                quiet += 1
                if quiet >= 25:
                    quiet = 0
                    await response.write(b": ping\n\n")
    except (ConnectionResetError, ConnectionError):
        pass
    return response


async def feed(request):
    """GET /api/feed: the work items and agents of the key's topic (read-only, harness/feed.py).

    Authorization: Bearer <key>. ?days=N keeps finished work items N days (default 7).
    Send If-None-Match with the last ETag to get 304 when nothing changed."""
    auth = request.headers.get("Authorization", "")
    key = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
    headers = {**NO_STORE, "WWW-Authenticate": 'Bearer realm="worklog-feed"'}
    if not key:
        return web.json_response({"error": "Authorization: Bearer <feed key> required"}, status=401, headers=headers)
    found = feed_mod.lookup(key)
    if found is None:
        return web.json_response({"error": "unknown or revoked feed key"}, status=401, headers=headers)
    scope = found[1]["topic"]
    asked = request.query.get("topic", "").strip()
    if asked and feed_mod.norm_topic(feed_mod.topic_leaf(asked)) != scope:
        return web.json_response({"error": f"this key reads only topic {scope}"}, status=403, headers=NO_STORE)
    try:
        days = float(request.query.get("days", feed_mod.FINISHED_DAYS))
    except ValueError:
        days = -1.0
    if not 0 <= days <= feed_mod.FINISHED_MAX_DAYS:  # also NaN
        return web.json_response({"error": f"days must be 0-{feed_mod.FINISHED_MAX_DAYS}"}, status=400, headers=NO_STORE)
    data = await asyncio.to_thread(STORE.read, lambda state, _: feed_mod.build(state, scope, days=days, machine=MACHINE))
    tag = feed_mod.etag(data)
    cache = {"Cache-Control": "no-cache", "ETag": tag}
    if tag in [t.strip() for t in request.headers.get("If-None-Match", "").split(",")]:
        return web.Response(status=304, headers=cache)
    return web.json_response(data, headers=cache)


# Shared files (#2408). The sandbox gives the page an opaque origin: no cookies, no localStorage, no same-origin
# requests to the dashboard. Scripts and popups (links with target=_blank) work. no-referrer: a link to another
# site does not send the files token.
FILE_HEADERS = {"Content-Security-Policy": "sandbox allow-scripts allow-popups", "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer", "Cache-Control": "no-cache"}
# Text files that browsers would download with their registered type: show them as text.
PLAIN_TEXT = {".md", ".log", ".txt", ".csv", ".tsv", ".jsonl", ".py", ".sh", ".yaml", ".yml", ".toml", ".ini"}


def shared_file_type(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in (".html", ".htm"):
        return "text/html; charset=utf-8"
    if suffix in PLAIN_TEXT:
        return "text/plain; charset=utf-8"
    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def shared_target(rel: str) -> Path | None:
    """The file or folder under DATA_DIR/files/ for a request path, or None: a dotfile part (also ".." and the
    old token file .preview_token), a path outside the folder after all symlinks are followed, or none there."""
    parts = [part for part in rel.split("/") if part]
    if any(part.startswith(".") or "\\" in part or "\0" in part for part in parts):
        return None
    root = files.FILES_DIR.resolve()
    try:
        target = root.joinpath(*parts).resolve(strict=True)
    except (OSError, RuntimeError):  # missing, or a symlink loop
        return None
    if target != root and (not target.is_relative_to(root)
                           or any(part.startswith(".") for part in target.relative_to(root).parts)):
        return None
    return target if target.is_file() or target.is_dir() else None


def shared_index(folder: Path, rel: str) -> str:
    """A simple index of a folder: subfolders first, then files, newest first; no dotfiles."""
    channel = next((part for part in rel.split("/") if part), "")
    entries = []
    for entry in folder.iterdir():
        if entry.name.startswith("."):
            continue
        try:
            st = entry.stat()
        except OSError:
            continue
        entries.append((not entry.is_dir(), -st.st_mtime, entry.name, entry.is_dir(), st))
    rows = "".join(
        f'<tr><td><a href="{urllib.parse.quote(name)}{"/" if is_dir else ""}">{html.escape(name)}{"/" if is_dir else ""}</a></td>'
        f'<td>{"" if is_dir else files.human_size(st.st_size)}</td>'
        f'<td>{time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))}</td>'
        f'{"<td>no source record</td>" if not is_dir and files.unrecorded(channel, folder / name) else ""}</tr>'
        for _, _, name, is_dir, st in sorted(entries)) or '<tr><td colspan="3">(empty)</td></tr>'
    title = html.escape("files / " + rel.strip("/") if rel.strip("/") else "files")
    up = '<p><a href="../">../</a></p>' if rel.strip("/") else ""
    return (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'><title>{title}</title>"
            "<style>body{font:14px system-ui;margin:2em}td{padding:2px 12px 2px 0}a{text-decoration:none}</style>"
            f"<h2>{title}</h2>{up}<table><tr><th align=left>name</th><th align=left>size</th>"
            f"<th align=left>modified</th></tr>{rows}</table>")


async def shared_files(request):
    """GET /f/<files token>/<channel>/<path>: a file of DATA_DIR/files/ with its type, or a folder index."""
    rel = request.match_info["path"]
    target = await asyncio.to_thread(shared_target, rel)
    if target is None:
        return _not_found()
    if target.is_dir():
        if rel and not rel.endswith("/"):
            raise web.HTTPFound(request.rel_url.raw_path + "/", headers=NO_STORE)
        text = await asyncio.to_thread(shared_index, target, rel)
        return web.Response(body=text.encode(), headers={**FILE_HEADERS, "Content-Type": "text/html; charset=utf-8"})
    channel = next(part for part in rel.split("/") if part)
    headers = {**FILE_HEADERS, "Content-Type": shared_file_type(target)}
    gated = await files.gated_response(request, channel, target, headers)  # the source gate (#2890)
    if gated is not None:
        return gated
    # The file itself, not web.FileResponse: that also serves a sibling "<name>.gz", which could be a symlink out
    # of the folder.
    try:
        handle = await asyncio.to_thread(open, target, "rb")
    except OSError:
        return _not_found()
    with handle:
        response = web.StreamResponse(headers=headers)
        response.content_length = os.fstat(handle.fileno()).st_size
        await response.prepare(request)
        if request.method != "HEAD":
            while chunk := await asyncio.to_thread(handle.read, 256 * 1024):
                await response.write(chunk)
        await response.write_eof()
    return response


async def shared_files_root(request):
    raise web.HTTPFound(request.rel_url.raw_path + "/", headers=NO_STORE)


def make_feed_app() -> web.Application:
    """The feed port: GET /api/feed only (everything else is 404)."""
    app = web.Application()
    app.router.add_get("/api/feed", feed)
    return app


COOKIE = "worklog_dashboard"
COOKIE_MAX_AGE = 400 * 86400  # the longest age browsers keep


def cookie_value(token: str) -> str:
    """The dashboard cookie: derived from the token, not the token itself."""
    return hmac.new(token.encode(), b"worklog-dashboard-cookie", hashlib.sha256).hexdigest()


def _same(given: str, secret: str) -> bool:
    """Constant-time compare; any text (also non-ASCII) is a safe input."""
    return hmac.compare_digest(given.encode("utf-8", "surrogateescape"), secret.encode())


def _not_found() -> web.Response:
    return web.Response(status=404, text="Not found", headers=NO_STORE)


def _forbidden(text: str) -> web.Response:
    return web.Response(status=403, text=text, headers=NO_STORE)


def tailnet_refusal(request) -> str | None:
    """Why a request did not come through Tailscale Serve from an allowed tailnet user; None: it did.

    Tailscale Serve adds Tailscale-User-Login for a user's device; Tailscale Funnel adds
    Tailscale-Funnel-Request (the public internet). DASHBOARD_ALLOWED_LOGINS (empty: any login)."""
    if "Tailscale-Funnel-Request" in request.headers:
        return "The dashboard is not served through Tailscale Funnel."
    login = request.headers.get("Tailscale-User-Login", "").strip().lower()
    if not login or " " in login or len(login) > 100:
        return "The dashboard is only for tailnet users through Tailscale Serve."
    if config.DASHBOARD_ALLOWED_LOGINS and login not in config.DASHBOARD_ALLOWED_LOGINS:
        return "Your Tailscale login may not use this dashboard."
    return None


def named_login(request) -> bool:
    """True when DASHBOARD_ALLOWED_LOGINS names logins (not empty) and the sender is one of them.

    Use it only after tailnet_refusal passed. An empty list (any tailnet user) never gives the token."""
    login = request.headers.get("Tailscale-User-Login", "").strip().lower()
    return bool(config.DASHBOARD_ALLOWED_LOGINS) and login in config.DASHBOARD_ALLOWED_LOGINS


def rotate_token(path: Path = config.DASHBOARD_TOKEN_FILE) -> None:
    """Write a new token (mode 600, atomic). Old links and cookies stop working at the next start of the
    dashboard server; logins of DASHBOARD_ALLOWED_LOGINS open "/" without the link (#1670, audit S2)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".new")
    tmp.write_text(secrets.token_urlsafe(24))
    tmp.chmod(0o600)
    os.replace(tmp, path)


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def make_app(token: str, files_token: str | None = None) -> web.Application:
    """The dashboard: every request must come through Tailscale Serve (tailnet_refusal: 403), and every
    route is under /<token>/ (else 404); both are checked in the middleware for every request.
    files_token: also serve the shared files under /f/<files_token>/ (#2408); it must not be the token."""
    if not token:
        raise ValueError("the dashboard needs a token")
    if files_token is not None and (not files_token or _same(files_token, token)):
        raise ValueError("the files token must be set and differ from the dashboard token")
    cookie = cookie_value(token)

    @web.middleware
    async def check_token(request, handler):
        refusal = tailnet_refusal(request)
        if refusal:
            return _forbidden(refusal)
        path = request.path
        if path == "/api/feed":  # the feed checks its own key
            return await handler(request)
        if files_token and path.startswith("/f/"):
            # Shared files: only the files token, and never the dashboard cookie (#2408).
            if not _same(path[3:].split("/", 1)[0], files_token):
                return _not_found()
            return await handler(request)
        if path == "/":
            # The old link form (/?token=...), a browser that opened the token page before (cookie), or a
            # login of the named allow-list (#1670, audit S2: after a token rotation no bookmark breaks).
            if (_same(request.query.get("token", ""), token) or _same(request.cookies.get(COOKIE, ""), cookie)
                    or named_login(request)):
                raise web.HTTPFound(f"/{token}/", headers=NO_STORE)
            return _not_found()
        if not _same(path[1:].split("/", 1)[0], token):
            return _not_found()
        response = await handler(request)
        if isinstance(response, web.StreamResponse) and not response.prepared:
            response.set_cookie(COOKIE, cookie, max_age=COOKIE_MAX_AGE, path="/", secure=True, httponly=True,
                                samesite="Lax")
        return response

    app = web.Application(middlewares=[check_token, _json_errors])
    app.router.add_get("/api/feed", feed)
    app.router.add_get(f"/{token}/", dashboard)
    app.router.add_get(f"/{token}/state", state)
    app.router.add_get(f"/{token}/events", events)
    app.router.add_get(f"/{token}/file", file)
    app.router.add_get(f"/{token}/history", history)
    app.router.add_get(f"/{token}/task", task_detail)
    app.router.add_get(f"/{token}/search", search)
    for name, handler in (("reply", reply), ("command-done", done), ("focus", focus), ("drop", drop), ("topic", topic), ("area", topic), ("add", add)):
        app.router.add_post(f"/{token}/{name}", handler)
    web_terminal.add_routes(app, token)
    passkey_web.add_routes(app, token)
    if files_token:
        app.router.add_get(f"/f/{files_token}", shared_files_root)
        app.router.add_get(f"/f/{files_token}/{{path:.*}}", shared_files)
    return app


def dashboard_links(token: str) -> list[str]:
    """The local link and, if Tailscale runs, the tailnet link (Tailscale Serve on the same port)."""
    links = [f"http://127.0.0.1:{config.DASHBOARD_PORT}/{token}/"]
    try:
        out = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=10).stdout
        name = json.loads(out)["Self"]["DNSName"].rstrip(".")
        if name:
            links.append(f"https://{name}:{config.DASHBOARD_PORT}/{token}/")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        pass
    return links


async def serve() -> None:
    if not is_loopback(config.DASHBOARD_HOST):
        raise SystemExit(f"DASHBOARD_HOST={config.DASHBOARD_HOST!r} is not a loopback address: the dashboard "
                         "listens on 127.0.0.1 only and is published with Tailscale Serve (tailnet only).")
    sites = [(make_app(load_token(), files.load_files_token()), config.DASHBOARD_HOST, config.DASHBOARD_PORT)]
    if config.FEED_PORT:
        sites.append((make_feed_app(), config.FEED_HOST, config.FEED_PORT))
    for app, host, port in sites:
        runner = web.AppRunner(app, access_log_class=RedactingAccessLogger)
        await runner.setup()
        await web.TCPSite(runner, host, port).start()
        print(f"serving on http://{host}:{port}", flush=True)
    await asyncio.Event().wait()


def main() -> None:
    parser = argparse.ArgumentParser(description="Worklog dashboard server")
    parser.add_argument("--link", action="store_true", help="print the dashboard link (it holds the secret token) and stop")
    parser.add_argument("--rotate", action="store_true",
                        help="write a new secret token (prints no token); then restart the dashboard unit")
    args = parser.parse_args()
    if args.rotate:
        rotate_token()
        print(f"new token in {config.DASHBOARD_TOKEN_FILE}; restart worklog-dashboard-preview.service")
        return
    if args.link:
        print("\n".join(dashboard_links(load_token())))
        return
    asyncio.run(serve())


if __name__ == "__main__":
    main()
