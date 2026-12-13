"""Web terminal in the worklog dashboard (#1574).

ttyd (unit web-terminal.service, tools/systemd/) listens on a UNIX socket in DASHBOARD_TERMINAL_DIR
(mode 700), not on a TCP port, so other local users cannot open it. It runs
`tmux -S <dir>/tmux.sock new-session -A -s web`: the session and its windows stay when the page
reloads. The dashboard server proxies <token>/terminal/ (HTTP and WebSocket) to ttyd, so the token
check applies. Each request must also come from a Tailscale login in DASHBOARD_TERMINAL_USERS
(the Tailscale-User-Login header that Tailscale Serve adds); empty = the terminal is off (403).

The host picker: <token>/terminal-hosts lists this machine, the online Tailscale peers and the Host
names of ~/.ssh/config. <token>/terminal-open {"host"} opens (or selects) a tmux window for a host
of that list: `ssh -- <host>` as an argv, never through a shell. <token>/terminal-select {"window"}
selects an open window.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from . import config

log = logging.getLogger("discord_agent.web_terminal")
SESSION = "web"
LOCAL = "local"
AUTH_HEADER = "X-Web-Terminal-User"  # ttyd --auth-header: ttyd refuses a request without it
HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")  # no wildcard, space, option or shell character
SKIP_OS = {"android", "ios", "tvos"}  # Tailscale peers without an SSH server
HEADERS = {"Cache-Control": "no-store", "X-Frame-Options": "SAMEORIGIN", "Referrer-Policy": "no-referrer"}
SSH_CONFIG = Path.home() / ".ssh" / "config"


def login(request) -> str:
    return request.headers.get("Tailscale-User-Login", "").strip().lower()


def allowed(request) -> bool:
    """True only for a login in DASHBOARD_TERMINAL_USERS (empty: nobody)."""
    who = login(request)
    return bool(who) and who in config.DASHBOARD_TERMINAL_USERS


def _forbidden() -> web.Response:
    return web.Response(status=403, text="The web terminal is off, or your login may not use it.", headers=HEADERS)


def ttyd_socket() -> Path:
    return config.DASHBOARD_TERMINAL_DIR / "ttyd.sock"


def tmux_socket() -> Path:
    return config.DASHBOARD_TERMINAL_DIR / "tmux.sock"


# ---- the host list -------------------------------------------------------------------------------

def ssh_config_hosts(text: str) -> list[str]:
    """The fixed names of the Host lines (no pattern such as *, ? or !)."""
    names = []
    for line in text.splitlines():
        m = re.match(r"\s*host(?:\s*=\s*|\s+)(.*)", line, re.IGNORECASE)
        if m:
            names += [p for p in m.group(1).split() if HOST_RE.fullmatch(p)]
    return names


def tailscale_hosts(status: dict) -> list[str]:
    """The online peers (MagicDNS short name), without phones and TVs."""
    names = []
    for peer in (status.get("Peer") or {}).values():
        if not isinstance(peer, dict) or not peer.get("Online") or str(peer.get("OS", "")).lower() in SKIP_OS:
            continue
        name = str(peer.get("DNSName") or "").split(".")[0] or str(peer.get("HostName") or "")
        if HOST_RE.fullmatch(name):
            names.append(name)
    return names


def host_list(machine: str, tailscale: list[str], ssh: list[str]) -> list[dict]:
    """This machine first, then Tailscale and ~/.ssh/config hosts; duplicates (any case) merged."""
    hosts = [{"name": LOCAL, "label": f"{machine} (local)"}]
    seen = {LOCAL, "localhost", machine.lower()}
    for name in [*tailscale, *ssh]:
        if name.lower() not in seen:
            seen.add(name.lower())
            hosts.append({"name": name, "label": name})
    return hosts


def current_hosts(machine: str) -> list[dict]:
    try:
        out = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=10).stdout
        status = json.loads(out)
    except (OSError, subprocess.SubprocessError, ValueError):
        status = {}
    try:
        ssh = ssh_config_hosts(SSH_CONFIG.read_text(errors="replace"))
    except OSError:
        ssh = []
    return host_list(machine, tailscale_hosts(status if isinstance(status, dict) else {}), ssh)


def valid_host(name, hosts: list[dict]) -> str | None:
    """The name if it is exactly a name of the list (and a plain host name), else None."""
    if not isinstance(name, str) or not HOST_RE.fullmatch(name):
        return None
    return name if any(h["name"] == name for h in hosts) else None


# ---- tmux ----------------------------------------------------------------------------------------

class TmuxError(Exception):
    pass


def tmux(*args: str) -> str:
    try:
        result = subprocess.run(["tmux", "-S", str(tmux_socket()), *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        raise TmuxError(f"tmux failed: {e}") from None
    if result.returncode != 0:
        raise TmuxError(result.stderr.strip() or f"tmux {args[0]} failed")
    return result.stdout


def windows() -> list[dict]:
    """The windows of the terminal session; [] when it does not run."""
    try:
        out = tmux("list-windows", "-t", f"={SESSION}", "-F",
                   "#{window_index}\t#{window_name}\t#{window_active}\t#{pane_dead}")
    except TmuxError:
        return []
    rows = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 4 and parts[0].isdigit():
            rows.append({"index": int(parts[0]), "name": parts[1], "active": parts[2] == "1", "dead": parts[3] == "1"})
    return rows


def open_window(host: str) -> None:
    """Select the window of a host, or open it (a login shell for LOCAL, else `ssh -- <host>`).

    `host` must come from valid_host(). tmux runs a command of more than one argument without a shell."""
    found = [w for w in windows() if w["name"] == host]
    if not found and not windows():
        raise TmuxError("the terminal session does not run: open (or reload) the terminal, then try again")
    if found:
        target = f"={SESSION}:{found[0]['index']}"
        if found[0]["dead"]:
            tmux("respawn-window", "-k", "-t", target)
        tmux("select-window", "-t", target)
        return
    command = [] if host == LOCAL else ["ssh", "--", host]
    index = tmux("new-window", "-P", "-F", "#{window_index}", "-t", f"={SESSION}:", "-n", host, *command).strip()
    if command and index.isdigit():
        # A failed ssh (no route, refused) keeps its window and its message; open it again to retry.
        tmux("set-option", "-w", "-t", f"={SESSION}:{index}", "remain-on-exit", "failed")


def select_window(index: int) -> None:
    tmux("select-window", "-t", f"={SESSION}:{index}")


# ---- routes --------------------------------------------------------------------------------------

def _json(data: dict, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, headers=HEADERS)


async def hosts_route(request):
    """GET <token>/terminal-hosts: the host list and the open windows."""
    if not allowed(request):
        return _forbidden()
    from .dashboard_server import MACHINE
    hosts = await asyncio.to_thread(current_hosts, MACHINE)
    return _json({"ok": True, "hosts": hosts, "windows": await asyncio.to_thread(windows)})


async def _body(request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


async def open_route(request):
    """POST <token>/terminal-open {"host": <a name of the host list>}."""
    if not allowed(request):
        return _forbidden()
    from .dashboard_server import MACHINE
    hosts = await asyncio.to_thread(current_hosts, MACHINE)
    host = valid_host((await _body(request)).get("host"), hosts)
    if host is None:
        return _json({"ok": False, "text": "pick a host of the list"}, 400)
    try:
        await asyncio.to_thread(open_window, host)
    except TmuxError as e:
        return _json({"ok": False, "text": str(e)}, 409)
    return _json({"ok": True, "windows": await asyncio.to_thread(windows)})


async def select_route(request):
    """POST <token>/terminal-select {"window": <index>}."""
    if not allowed(request):
        return _forbidden()
    index = (await _body(request)).get("window")
    if type(index) is not int or not 0 <= index < 10000:
        return _json({"ok": False, "text": "window index required"}, 400)
    try:
        await asyncio.to_thread(select_window, index)
    except TmuxError as e:
        return _json({"ok": False, "text": str(e)}, 409)
    return _json({"ok": True, "windows": await asyncio.to_thread(windows)})


async def redirect_route(request):
    """<token>/terminal -> <token>/terminal/ (ttyd's page finds ws and token relative to its path)."""
    if not allowed(request):
        return _forbidden()
    raise web.HTTPFound(request.path + "/", headers=HEADERS)


def _connector() -> aiohttp.UnixConnector:
    return aiohttp.UnixConnector(path=str(ttyd_socket()))


def _not_running() -> web.Response:
    return web.Response(status=502, text="The web terminal (ttyd) does not run: systemctl --user restart web-terminal",
                        headers=HEADERS)


def _same_origin(request) -> bool:
    origin = request.headers.get("Origin")
    if origin is None:
        return True  # not a browser page
    netloc = urlsplit(origin).netloc
    return bool(netloc) and netloc in {request.host, request.headers.get("X-Forwarded-Host", "")}


async def proxy_route(request):
    """GET <token>/terminal/<path>: ttyd's page and files, and its WebSocket (terminal/ws)."""
    if not allowed(request):
        return _forbidden()
    tail = request.match_info.get("tail", "")
    if request.headers.get("Upgrade", "").lower() == "websocket":
        if tail != "ws":
            return web.Response(status=404, text="Not found", headers=HEADERS)
        if not _same_origin(request):
            return web.Response(status=403, text="cross-origin WebSocket refused", headers=HEADERS)
        return await _proxy_ws(request)
    try:
        async with aiohttp.ClientSession(connector=_connector()) as session:
            async with session.get(f"http://localhost/{tail}", headers={AUTH_HEADER: login(request)},
                                   allow_redirects=False) as upstream:
                body = await upstream.read()
                status, ctype = upstream.status, upstream.headers.get("Content-Type", "application/octet-stream")
    except (aiohttp.ClientError, OSError):
        return _not_running()
    return web.Response(status=status, body=body, headers={**HEADERS, "Content-Type": ctype})


async def _pump(src, dst) -> None:
    async for msg in src:
        if msg.type == aiohttp.WSMsgType.BINARY:
            await dst.send_bytes(msg.data)
        elif msg.type == aiohttp.WSMsgType.TEXT:
            await dst.send_str(msg.data)
        else:
            break


async def _proxy_ws(request):
    session = aiohttp.ClientSession(connector=_connector())
    try:
        upstream = await session.ws_connect("http://localhost/ws", protocols=("tty",), max_msg_size=0,
                                            headers={AUTH_HEADER: login(request)})
    except (aiohttp.ClientError, OSError):
        await session.close()
        return _not_running()
    ws = web.WebSocketResponse(protocols=("tty",), max_msg_size=0, heartbeat=30)
    try:
        await ws.prepare(request)
        tasks = [asyncio.create_task(_pump(ws, upstream)), asyncio.create_task(_pump(upstream, ws))]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        await upstream.close()
        await ws.close()
        await session.close()
    return ws


def add_routes(app: web.Application, token: str) -> None:
    app.router.add_get(f"/{token}/terminal-hosts", hosts_route)
    app.router.add_post(f"/{token}/terminal-open", open_route)
    app.router.add_post(f"/{token}/terminal-select", select_route)
    app.router.add_get(f"/{token}/terminal", redirect_route)
    app.router.add_get(f"/{token}/terminal/{{tail:.*}}", proxy_route)
