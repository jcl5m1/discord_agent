"""Web terminal in the worklog dashboard (#1574).

ttyd (unit web-terminal.service, tools/systemd/) listens on a UNIX socket in DASHBOARD_TERMINAL_DIR
(mode 700), not on a TCP port, so other local users cannot open it. It runs
`tmux -S <dir>/tmux.sock new-session -A -s web`: the session and its windows stay when the page
reloads. The dashboard server proxies <token>/terminal/ (HTTP and WebSocket) to ttyd, so the token
check applies. Each request must also come from a Tailscale login in DASHBOARD_TERMINAL_USERS
(the Tailscale-User-Login header that Tailscale Serve adds); empty = the terminal is off (403).

The host picker: <token>/terminal-hosts lists this machine, the online Tailscale peers and the Host
names of ~/.ssh/config. <token>/terminal-open {"host"} opens (or selects) a tmux window for a host
of that list: `ssh -- <host>` as an argv, never through a shell. The page has no list of windows: the host
drop-down opens the host's window at once (an ended window starts again, #2697).

Command backlog (#1576): terminal-hosts also gives the commands that blocked work items ask the user to
run (worklog_dashboard.command_backlog: one parser, block_commands), each with the host of the list it
is for (host_for). <token>/terminal-run {"num", "index", "host"} types one of them at the prompt of that
host's window and does not press Enter. The browser names a command only by work item and index: the
server reads the command from the worklog, so a page cannot make it type other text. tmux gets it as
one literal argument (`send-keys -l -- <command>`), never through a shell.

Copy to #N reply (#1590): <token>/terminal-capture gives the text of the active window (the screen and up to
CAPTURE_LINES lines of its scrollback). The page puts it into the reply box of a work item; the user
checks it and sends it. Nothing is sent from here.

Dark page (#2657): ttyd's page has no background and no color-scheme. In the dashboard (color-scheme: dark) the
browser paints such a frame white until the terminal draws, and around it. The proxy adds a dark color-scheme and
the terminal background to the head of ttyd's page.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import logging
import re
import secrets
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from . import config, worklog_dashboard

log = logging.getLogger("discord_agent.web_terminal")
SESSION = "web"
LOCAL = "local"
AUTH_HEADER = "X-Web-Terminal-User"  # ttyd --auth-header: ttyd refuses a request without it
HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")  # no wildcard, space, option or shell character
SKIP_OS = {"android", "ios", "tvos"}  # Tailscale peers without an SSH server
HEADERS = {"Cache-Control": "no-store", "X-Frame-Options": "SAMEORIGIN", "Referrer-Policy": "no-referrer"}
SSH_CONFIG = Path.home() / ".ssh" / "config"
# ttyd's theme background (#2b2b2b): the page is dark before the terminal draws (#2657).
DARK_HEAD = b'<meta name="color-scheme" content="dark"><style>html,body{background:#2b2b2b}</style>'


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


def host_for(machine: str, hosts: list[dict], local_machine: str) -> str:
    """The host of the list for a machine name of the worklog, or "" when it is not in the list.

    The same rule as worklog_dashboard.machine_named: equal names, or one is the first part of the other
    before a "-" (worker acerhelios300 = Tailscale acerhelios300-linux; 28palomas = 28palomas-rtx3090)."""
    if not machine:
        return ""
    if worklog_dashboard.machine_named(machine, [local_machine]):
        return LOCAL
    names = [h["name"] for h in hosts if h["name"] != LOCAL]
    exact = [n for n in names if n.lower() == machine.lower()]
    return (exact or [n for n in names if worklog_dashboard.machine_named(n, [machine])
                      or worklog_dashboard.machine_named(machine, [n])] or [""])[0]


def backlog(state, local_machine: str, hosts: list[dict]) -> list[dict]:
    """command_backlog() of the worklog, each command with "host": its host of the list ("" if none)."""
    names = [h["name"] for h in hosts if h["name"] != LOCAL]
    entries = worklog_dashboard.command_backlog(state, names, local_machine)
    for entry in entries:
        entry["host"] = host_for(entry["machine"], hosts, local_machine)
    return entries


def find_command(state, num, index) -> str | None:
    """The command `index` of work item `num` if it is in the backlog (blocked, waits for the user), else None."""
    if type(num) is not int or type(index) is not int:
        return None
    task = state.tasks.get(num)
    if task is None or num not in {t.num for t in worklog_dashboard.waits_for_user(state)}:
        return None
    commands = worklog_dashboard.block_commands(worklog_dashboard.block_reason(task))
    return commands[index] if 0 <= index < len(commands) else None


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


# A shell prompt at the end of the pane: "$", "#", ">" (PowerShell, cmd) or "%" (zsh), not a question.
PROMPT_RE = re.compile(r"[$#>%]$")
QUESTION_RE = re.compile(r"password|passphrase|\(yes/no|continue connecting|verification code", re.I)
PROMPT_WAIT = 8.0  # seconds: a new ssh window needs time to log in


def at_prompt(target: str) -> bool:
    lines = [line.rstrip() for line in tmux("capture-pane", "-p", "-t", target).splitlines() if line.strip()]
    return bool(lines) and bool(PROMPT_RE.search(lines[-1])) and not QUESTION_RE.search(lines[-1])


def type_command(host: str, command: str, enter: bool = False) -> None:
    """Open (or select) the window of `host` and type `command` at its prompt, without Enter (enter: with
    Enter, only for a command that the server made, as the passkey enroll command).

    `host` must come from valid_host() and `command` from find_command(). The keys go only to an empty
    shell prompt: a password or host key question, a running program or typed text gets TmuxError.
    `send-keys -l` types the text as it is (no key names); "--" ends the options, so a command that starts
    with "-" is text too. find_command() gives no command with a newline (it would run the command)."""
    if worklog_dashboard.CONTROL_RE.search(command):
        raise TmuxError("the command has a control character")
    open_window(host)
    found = [w for w in windows() if w["name"] == host]
    if not found:
        raise TmuxError(f"no window for {host}")
    target = f"={SESSION}:{found[0]['index']}"
    deadline = time.monotonic() + PROMPT_WAIT
    while not at_prompt(target):
        if time.monotonic() >= deadline:
            raise TmuxError(f"the {host} window shows no empty shell prompt (a password or host key question, "
                            "a running program, or typed text). Answer or clear it in the terminal, then try again.")
        time.sleep(0.25)
    tmux("send-keys", "-t", target, "-l", "--", command)
    if enter:
        tmux("send-keys", "-t", target, "Enter")


CAPTURE_LINES = 200  # scrollback lines that terminal-capture gives, above the screen


def capture_text(lines: int = CAPTURE_LINES) -> str:
    """The text of the active window of the session: its screen and up to `lines` lines of scrollback.
    Wrapped lines are joined (-J); trailing spaces and blank lines at the end are removed."""
    out = tmux("capture-pane", "-p", "-J", "-S", f"-{lines}", "-t", f"={SESSION}:")
    return "\n".join(line.rstrip() for line in out.splitlines()).strip("\n")


# ---- the result of a typed command (#2701) ---------------------------------------------------------
# terminal-run types the command with a mark after it: `<command>; echo "[wlrun #N k] exit $?"` (k: a random
# word for this run). The user still presses Enter. A watcher reads the host's window (capture-pane) every
# WATCH_EVERY seconds for up to WATCH_FOR seconds. When the output line "[wlrun #N k] exit <code>" comes:
# exit 0 counts as "Done" (dashboard_server.command_done); another code writes a "[terminal failed]" note
# with the end of the output and tells the agent. Nothing runs on the host but the user's shell (no install
# there); a command with a "#" comment, or that ends with "&" or "\", gets no mark. The output end leaves out
# password and passphrase questions (QUESTION_RE) and hides secrets (worklog_dashboard.safe_tail).
# The terminal bar (#2701) answers the same way from the page: terminal-answer {"num", "index", "host",
# "kind": "error" | "done" | "button", "label"} with the end of the window's text.

WATCH_EVERY = 2.0
WATCH_FOR = 3600.0
OUTPUT_LINES = 40  # lines of output in the note
CAPTURE_FOR_ANSWER = 60  # scrollback lines that the terminal bar reads
WATCHERS: set = set()
MARK_RE = re.compile(r"\[wlrun #\d+ \w+\] exit ")


def mark_of(num: int, key: str) -> str:
    return f"[wlrun #{num} {key}]"


def wrap(command: str, num: int, key: str) -> str:
    """The command as typed, with the mark that gives its exit code (or the command as it is)."""
    c = command.rstrip().rstrip(";").rstrip()
    if not c or re.search(r"(^|\s)#", c) or c.endswith(("&", "\\")):
        return command
    return f'{c}; echo "{mark_of(num, key)} exit $?"'


def window_text(host: str, lines: int) -> str:
    found = [w for w in windows() if w["name"] == host]
    if not found:
        raise TmuxError(f"no window for {host}")
    out = tmux("capture-pane", "-p", "-J", "-S", f"-{lines}", "-t", f"={SESSION}:{found[0]['index']}")
    return "\n".join(line.rstrip() for line in out.splitlines()).strip("\n")


def output_of(text: str, command: str, mark: str = "") -> tuple[str, str | None]:
    """(output, exit code) of the latest run of `command` in a window's text: the lines after the last line
    that holds the command (or the mark's echo), up to the mark's line "<mark> exit <code>" (code: None when
    it is not there yet; then up to the end, less the prompt line). Password questions are left out."""
    lines = text.split("\n")
    code = None
    end = len(lines)
    if mark:
        found = [i for i, line in enumerate(lines) if line.strip().startswith(mark + " exit ")]
        if found:
            end = found[-1]
            code = lines[end].strip()[len(mark) + 6:].strip()
    key = mark + " exit $?" if mark else command.strip()[:60]
    start = max((i + 1 for i, line in enumerate(lines[:end]) if key and key in line), default=0)
    body = lines[start:end]
    if code is None and body and PROMPT_RE.search(body[-1].rstrip()):
        body = body[:-1]  # the prompt after the output
    body = [line for line in body if not QUESTION_RE.search(line) and not MARK_RE.match(line.strip())]
    return worklog_dashboard.safe_tail("\n".join(body), OUTPUT_LINES), code


def exit_ok(code: str) -> bool:
    return code in ("0", "True")


async def watch_run(host: str, num: int, command: str, key: str, who: str) -> str:
    """Wait for the mark of a typed command; then note the result on the work item. Returns what it did."""
    from .dashboard_server import command_done
    mark = mark_of(num, key)
    deadline = time.monotonic() + WATCH_FOR
    while time.monotonic() < deadline:
        await asyncio.sleep(WATCH_EVERY)
        try:
            text = await asyncio.to_thread(window_text, host, 400)
        except TmuxError:
            continue
        tail, code = output_of(text, command, mark)
        if code is None:
            continue
        ok = exit_ok(code)
        out = await asyncio.to_thread(command_done, num, who, command,
                                      f"Ran in the dashboard terminal on {host}: exit {code}", "", ok, tail)
        log.info("terminal-run: #%s on %s: exit %s: %s", num, host, code, out.get("text"))
        return out.get("did") or out.get("text", "")
    return "no result"


def start_watch(host: str, num: int, command: str, key: str, who: str) -> None:
    task = asyncio.get_running_loop().create_task(watch_run(host, num, command, key, who))
    WATCHERS.add(task)
    task.add_done_callback(WATCHERS.discard)


# ---- routes --------------------------------------------------------------------------------------

def _json(data: dict, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, headers=HEADERS)


async def hosts_route(request):
    """GET <token>/terminal-hosts: the host list and the open windows."""
    if not allowed(request):
        return _forbidden()
    from .dashboard_server import MACHINE, read_state
    hosts = await asyncio.to_thread(current_hosts, MACHINE)
    # #2697: the dashboard's state store, not a replay of all events (0.6 s per request).
    entries = await asyncio.to_thread(read_state, lambda state: backlog(state, MACHINE, hosts))
    return _json({"ok": True, "hosts": hosts, "windows": await asyncio.to_thread(windows), "backlog": entries})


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


async def run_route(request):
    """POST <token>/terminal-run {"num": <work item>, "index": <its command>, "host": <a name of the host list>}:
    type that command of the worklog in the host's window (no Enter). No command text comes from the page."""
    if not allowed(request):
        return _forbidden()
    from .dashboard_server import MACHINE, load_state
    body = await _body(request)
    state = await asyncio.to_thread(load_state)
    command = find_command(state, body.get("num"), body.get("index"))
    if command is None:
        return _json({"ok": False, "text": "no such command: the work item is not blocked, or it changed"}, 404)
    hosts = await asyncio.to_thread(current_hosts, MACHINE)
    host = valid_host(body.get("host"), hosts)
    if host is None:
        return _json({"ok": False, "text": "pick a host of the list"}, 400)
    key = secrets.token_hex(3)
    typed = wrap(command, body["num"], key)
    try:
        await asyncio.to_thread(type_command, host, typed)
    except TmuxError as e:
        return _json({"ok": False, "text": str(e)}, 409)
    log.info("terminal-run: %s typed #%s command %s on %s", login(request), body.get("num"), body.get("index"), host)
    if typed != command:
        start_watch(host, body["num"], command, key, login(request))
    return _json({"ok": True, "host": host, "watched": typed != command, "windows": await asyncio.to_thread(windows)})


async def answer_route(request):
    """POST <token>/terminal-answer {"num", "index", "host", "kind", "label"} (#2701): the terminal bar.
    kind "error": the end of the command's output goes to the work item as a reply; "done": the command is
    done, with the end of its output; "button": the label of an answer button and the end of the output, as
    a reply. Each takes the request off the queue (dashboard_server.user_reply / command_done)."""
    if not allowed(request):
        return _forbidden()
    from .dashboard_server import MACHINE, command_done, in_background, read_state, user_reply
    body = await _body(request)
    num, kind = body.get("num"), body.get("kind")
    found = await asyncio.to_thread(read_state, lambda state: (
        find_command(state, num, body.get("index")),
        worklog_dashboard.block_buttons(worklog_dashboard.block_reason(state.tasks[num]))
        if type(num) is int and num in state.tasks else []))
    command, buttons = found
    if command is None:
        return _json({"ok": False, "text": "no such command: the work item is not blocked, or it changed"}, 404)
    label = body.get("label") if isinstance(body.get("label"), str) else ""
    if kind not in ("error", "done", "button") or (kind == "button" and label not in buttons):
        return _json({"ok": False, "text": "kind must be error, done or a button of the work item"}, 400)
    hosts = await asyncio.to_thread(current_hosts, MACHINE)
    host = valid_host(body.get("host"), hosts)
    if host is None:
        return _json({"ok": False, "text": "pick a host of the list"}, 400)
    try:
        text = await asyncio.to_thread(window_text, host, CAPTURE_FOR_ANSWER)
    except TmuxError:
        text = ""
    tail, _ = output_of(text, command)
    who = login(request)
    block = f"\n```\n{tail}\n```" if tail else " (no output)"
    later = []  # the hand back runs after the answer (#2704)
    if kind == "done":
        out = await asyncio.to_thread(command_done, num, who, command,
                                      f"Done in the dashboard terminal on {host}", "", True, tail, later)
    elif kind == "error":
        out = await asyncio.to_thread(user_reply, num, who, f"Error output of `{command}` on {host}:{block}", later)
    else:
        out = await asyncio.to_thread(user_reply, num, who, f"{label}\nOutput end of `{command}` on {host}:{block}",
                                      later)
    in_background(later)
    return _json(out, 200 if out["ok"] else 409)


async def capture_route(request):
    """POST <token>/terminal-capture: the text of the active window (capture_text), for a work item reply."""
    if not allowed(request):
        return _forbidden()
    try:
        text = await asyncio.to_thread(capture_text)
    except TmuxError as e:
        return _json({"ok": False, "text": str(e)}, 409)
    active = [w for w in await asyncio.to_thread(windows) if w["active"]]
    return _json({"ok": True, "output": text, "window": active[0]["name"] if active else ""})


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
    if tail == "" and status == 200 and ctype.startswith("text/html"):
        body = dark_page(body)
    if status == 200:
        return cached_body(request, body, ctype)
    return web.Response(status=status, body=body, headers={**HEADERS, "Content-Type": ctype})


_gzip_cache: dict[str, bytes] = {}  # ETag -> gzipped body (ttyd's page and files: a few)
GZIP_TYPES = ("text/", "application/javascript", "application/json", "image/svg")


def cached_body(request, body: bytes, ctype: str) -> web.Response:
    """A file of ttyd, with an ETag and "no-cache" (the browser keeps it and asks with If-None-Match: 304 when
    it did not change), gzipped when it is text and the browser takes gzip. #2697: ttyd's page is 730 KB,
    191 KB gzipped; aiohttp gets it from ttyd not gzipped."""
    etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
    headers = {**HEADERS, "Cache-Control": "no-cache", "ETag": etag, "Vary": "Accept-Encoding"}
    if etag in [t.strip() for t in request.headers.get("If-None-Match", "").split(",")]:
        return web.Response(status=304, headers=headers)
    headers["Content-Type"] = ctype
    if ctype.startswith(GZIP_TYPES) and len(body) > 1024 and "gzip" in request.headers.get("Accept-Encoding", "").lower():
        gz = _gzip_cache.get(etag)
        if gz is None:
            if len(_gzip_cache) >= 16:
                _gzip_cache.clear()
            gz = _gzip_cache[etag] = gzip.compress(body, compresslevel=6)
        return web.Response(body=gz, headers={**headers, "Content-Encoding": "gzip"})
    return web.Response(body=body, headers=headers)


def dark_page(body: bytes) -> bytes:
    """ttyd's page with DARK_HEAD at the start of its head (#2657); a page without <head> stays as it is."""
    return body.replace(b"<head>", b"<head>" + DARK_HEAD, 1)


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
    app.router.add_post(f"/{token}/terminal-run", run_route)
    app.router.add_post(f"/{token}/terminal-capture", capture_route)
    app.router.add_post(f"/{token}/terminal-answer", answer_route)
    app.router.add_get(f"/{token}/terminal", redirect_route)
    app.router.add_get(f"/{token}/terminal/{{tail:.*}}", proxy_route)
