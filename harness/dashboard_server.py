"""Standalone worklog dashboard server (the unit worklog-dashboard-preview.service).

Serves harness.worklog_dashboard on DASHBOARD_HOST:DASHBOARD_PORT (default
127.0.0.1:8100) under a secret token path. Tailscale Serve maps the tailnet
port to it and adds the Tailscale-User-Login header, which names the sender of
a reply, drop, topic note or new work item. It reads data/worklog.db directly
and makes changes with `bin/wl`, so it runs without the bot.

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
(<token>/terminal/, harness/web_terminal.py) also needs a login in DASHBOARD_TERMINAL_USERS.

It also serves the read-only topic feed (harness/feed.py, GET /api/feed with a key from
`wl feed-key add`) on its own port, FEED_HOST:FEED_PORT (default 127.0.0.1:8092), and at
/api/feed on the dashboard port (the feed key is the access check there). The feed port serves
nothing else. Publish it only on the tailnet (Tailscale Serve), not with Tailscale Funnel (audit S1).

    python -m harness.dashboard_server
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import ipaddress
import logging
import json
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
from pathlib import Path

from aiohttp import web

from . import config, dashboard_history, feed as feed_mod, idlemon, web_terminal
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
    with sqlite3.connect(WORKLOG_DB) as db:
        return [(event_id, json.loads(payload))
                for event_id, payload in db.execute("select id, json from events order by id")]


def load_state() -> Worklog:
    state = Worklog()
    for event_id, ev in load_events():
        state.apply(event_id, ev)
    return state


def current_state() -> dict:
    state = load_state()
    data = snapshot(state, MACHINE)
    data["agents_now"] = idlemon.view(state)
    return data


def last_event_id() -> int:
    with sqlite3.connect(WORKLOG_DB) as db:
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
    status, headers, body = file_response(load_state(), MACHINE, request.query)
    if isinstance(body, Path):
        return web.FileResponse(body, headers=headers)
    return web.Response(status=status, headers=headers, text=body if status != 302 else None)


async def dashboard(request):
    return web.Response(text=page(), content_type="text/html", headers=NO_STORE)


async def state(request):
    return web.json_response(current_state(), headers=NO_STORE)


SAMPLES = dashboard_history.SampleReader(config.DATA_DIR / "idle")
_history_cache: dict[str, tuple[tuple, dict]] = {}  # window -> (key, data)
_history_lock = threading.Lock()  # requests run in threads; SAMPLES is not thread-safe


def history_data(window: str, now: float | None = None) -> dict:
    """The chart data; made again after a worklog change or once a minute (the samples are per minute)."""
    now = time.time() if now is None else now
    with _history_lock:
        key = (last_event_id(), int(now // 60))
        cached = _history_cache.get(window)
        if cached and cached[0] == key:
            return cached[1]
        events = load_events()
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
        await _wl_more(request, ["note", str(num), f"[reopened] {text}"])
        if agent and agent != who:
            await _wl_more(request, ["send", agent, f"#{num} '{task['title']}' was {task['status']}; {who} reopened it "
                                f"from the dashboard. It is open and unclaimed again; the harness dispatches it, or "
                                f"claim it (`wl claim {num}`) if you continue it. The reply: {text}", "--task", str(num)])
        return web.json_response({"ok": True, "text": f"#{num} reopened", "reopened": True, "status": "open",
                                  "agent": agent or None, "thread": None}, headers=NO_STORE)
    if not task["owner"]:
        result = await _wl(request, ["note", str(num), f"[comment] {text}"])
    else:
        if body.get("focus") is True and task.get("focus_agent"):
            await _wl_more(request, ["focus", task["focus_agent"], str(num)])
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
    data = await asyncio.to_thread(lambda: feed_mod.build(load_state(), scope, days=days, machine=MACHINE))
    tag = feed_mod.etag(data)
    cache = {"Cache-Control": "no-cache", "ETag": tag}
    if tag in [t.strip() for t in request.headers.get("If-None-Match", "").split(",")]:
        return web.Response(status=304, headers=cache)
    return web.json_response(data, headers=cache)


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


def make_app(token: str) -> web.Application:
    """The dashboard: every request must come through Tailscale Serve (tailnet_refusal: 403), and every
    route is under /<token>/ (else 404); both are checked in the middleware for every request."""
    if not token:
        raise ValueError("the dashboard needs a token")
    cookie = cookie_value(token)

    @web.middleware
    async def check_token(request, handler):
        refusal = tailnet_refusal(request)
        if refusal:
            return _forbidden(refusal)
        path = request.path
        if path == "/api/feed":  # the feed checks its own key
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
    for name, handler in (("reply", reply), ("focus", focus), ("drop", drop), ("topic", topic), ("area", topic), ("add", add)):
        app.router.add_post(f"/{token}/{name}", handler)
    web_terminal.add_routes(app, token)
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
    sites = [(make_app(load_token()), config.DASHBOARD_HOST, config.DASHBOARD_PORT)]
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
