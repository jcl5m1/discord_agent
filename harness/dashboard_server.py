"""Standalone worklog dashboard server (the unit worklog-dashboard-preview.service).

Serves harness.worklog_dashboard on DASHBOARD_HOST:DASHBOARD_PORT (default
127.0.0.1:8100) under a secret token path. Tailscale Serve maps the tailnet
port to it and adds the Tailscale-User-Login header, which names the sender of
a reply, drop, topic note or new work item. It reads data/worklog.db directly
and makes changes with `bin/wl`, so it runs without the bot.

    python -m harness.dashboard_server
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path

from aiohttp import web

from . import config
from .worklog import TEXT_MAX, Worklog
from .worklog_dashboard import file_response, page, snapshot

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


def load_state() -> Worklog:
    state = Worklog()
    with sqlite3.connect(WORKLOG_DB) as db:
        for event_id, payload in db.execute("select id, json from events order by id"):
            state.apply(event_id, json.loads(payload))
    return state


def current_state() -> dict:
    return snapshot(load_state(), MACHINE)


def last_event_id() -> int:
    with sqlite3.connect(WORKLOG_DB) as db:
        return db.execute("select max(id) from events").fetchone()[0] or 0


def _wl(request, argv: list[str]):
    """Run `wl` as the request's sender in a thread; returns the CompletedProcess."""
    cmd = [sys.executable, WL, "--as", sender(request), *argv]
    return asyncio.to_thread(subprocess.run, cmd, capture_output=True, text=True, timeout=60,
                             cwd=config.BASE_DIR)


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
    status, headers, body = file_response(load_state(), MACHINE, request.query)
    if isinstance(body, Path):
        return web.FileResponse(body, headers=headers)
    return web.Response(status=status, headers=headers, text=body if status != 302 else None)


async def dashboard(request):
    return web.Response(text=page(), content_type="text/html", headers=NO_STORE)


async def state(request):
    return web.json_response(current_state(), headers=NO_STORE)


async def reply(request):
    body = await _body(request)
    num = body.get("task")
    text = body.get("text", "")
    text = text.strip() if isinstance(text, str) else ""
    if type(num) is not int or not 1 <= len(text) <= TEXT_MAX:
        return web.json_response({"ok": False, "text": f"task and 1-{TEXT_MAX} characters of text required"},
                                 status=400)
    task = next((item for item in current_state()["tasks"] if item["num"] == num), None)
    if task is None:
        return web.json_response({"ok": False, "text": f"no task #{num}"}, status=400)
    who = sender(request)
    if task["status"] in ("done", "dropped"):
        # A reply on a finished work item reopens it (as WorklogService._dashboard_reopen).
        agent = task["owner"]
        result = await _wl(request, ["reopen", str(num)])
        if result.returncode != 0:
            return web.json_response({"ok": False, "text": result.stdout.strip() or result.stderr.strip()}, status=409)
        await _wl(request, ["note", str(num), f"[reopened] {text}"])
        if agent and agent != who:
            await _wl(request, ["send", agent, f"#{num} '{task['title']}' was {task['status']}; {who} reopened it "
                                f"from the dashboard. It is open and unclaimed again; the harness dispatches it, or "
                                f"claim it (`wl claim {num}`) if you continue it. The reply: {text}", "--task", str(num)])
        return web.json_response({"ok": True, "text": f"#{num} reopened", "reopened": True, "status": "open",
                                  "agent": agent or None, "thread": None}, headers=NO_STORE)
    if not task["owner"]:
        result = await _wl(request, ["note", str(num), f"[comment] {text}"])
    else:
        if body.get("focus") is True and task.get("focus_agent"):
            await _wl(request, ["focus", task["focus_agent"], str(num)])
        result = await _wl(request, ["send", task["owner"], text, "--task", str(num)])
    return _result(result)


async def focus(request):
    """Start or end a focus ({"agent" or "task", "off"}), or interrupt an agent ({"interrupt"})."""
    body = await _body(request)
    agent = body.get("agent") if isinstance(body.get("agent"), str) else ""
    num = body.get("task") if type(body.get("task")) is int else 0
    if not agent and num:
        task = next((item for item in current_state()["tasks"] if item["num"] == num), None)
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
    task = next((item for item in current_state()["tasks"] if item["num"] == num), None)
    if type(num) is not int or task is None:
        return web.json_response({"ok": False, "text": f"no task #{num}"}, status=400)
    if task["status"] in ("done", "dropped"):
        return web.json_response({"ok": False, "text": f"task #{num} is already {task['status']}"}, status=409)
    result = await _wl(request, ["drop", str(num), reason or "Dropped from the dashboard", "--force"])
    if result.returncode == 0 and task["owner"]:
        text = f"The user dropped #{num} from the dashboard. Stop work on it." + (f" Reason: {reason}" if reason else "")
        await _wl(request, ["send", task["owner"], text, "--task", str(num)])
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
    last, quiet = last_event_id(), 0
    try:
        await response.write(b"retry: 3000\n\n")
        while True:
            await asyncio.sleep(1)
            now = last_event_id()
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


def make_app(token: str) -> web.Application:
    async def to_current(request):
        # "/" and a link with an old token (from before a restart) go to the current page.
        raise web.HTTPFound(f"/{token}/")

    app = web.Application()
    app.router.add_get("/", to_current)
    for prefix in (token, "{old}"):
        if prefix == token:
            app.router.add_get(f"/{prefix}/", dashboard)
        else:
            app.router.add_get(f"/{prefix}/", to_current)
        app.router.add_get(f"/{prefix}/state", state)
        app.router.add_get(f"/{prefix}/events", events)
        app.router.add_get(f"/{prefix}/file", file)
        for name, handler in (("reply", reply), ("focus", focus), ("drop", drop), ("topic", topic), ("area", topic), ("add", add)):
            app.router.add_post(f"/{prefix}/{name}", handler)
    return app


def main() -> None:
    web.run_app(make_app(load_token()), host=config.DASHBOARD_HOST, port=config.DASHBOARD_PORT)


if __name__ == "__main__":
    main()
