"""Approve a sudo command with a passkey, from the dashboard (#2649).

The root helper (harness/passkey_sudo.py, unit passkey-sudo.service) runs on each target machine. It issues
the challenge, checks the passkey assertion and runs the command; this module only carries messages and
trusts none of them. Only a login in DASHBOARD_TERMINAL_USERS may use these routes (as the web terminal).

Transport: this machine (host "local") uses the helper's UNIX socket. Another host of the terminal host list
gets `ssh -o BatchMode=yes -- <host> /usr/local/bin/passkey-sudo-client` with the JSON message on stdin.
No new network port is open.

Routes (under <token>/):
- GET passkey-info: rpId, origin, the passkeys of the key file, the helper of this machine, install commands.
- POST passkey-enroll {id, spki, client_data_json, authenticator_data, label}: saves a new passkey (public
  key and registration data, base64url) in the key file KEYS_FILE. The key is not trusted by that: root
  enrolls it with `sudo bash scripts/passkey-sudo/install.sh` (this machine) or deploy.sh (another machine),
  which shows the fingerprint and asks y/N.
- POST passkey-request {num, index, host}: the command `index` of blocked work item `num` (as "Copy to
  terminal": no command text from the page) goes to the helper of `host`. The answer has the request id,
  the challenge, the hash, the script text and the helper's host name.
- POST passkey-approve {id, host, hash, credential}: only for a request that this server sent to that same
  host. After the helper starts the command, a task waits for its result and writes a `wl note`.
- POST passkey-result {id}: the result (state "running" or "done", exit code, end of the output).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from aiohttp import web

from . import config, passkey_sudo, web_terminal

log = logging.getLogger("discord_agent.passkey_web")
LOCAL = web_terminal.LOCAL
KEYS_FILE = Path(os.path.expanduser(os.environ.get("PASSKEY_SUDO_KEYS", "") or "~/.local/state/passkey-sudo/keys.json"))
CLIENT = "/usr/local/bin/passkey-sudo-client"
SCRIPTS = config.BASE_DIR / "scripts" / "passkey-sudo"
SSH_TIMEOUT = 40
ISSUED_TTL = passkey_sudo.REQUEST_TTL + 120
WATCH_LIMIT = passkey_sudo.RUN_TIMEOUT + 300
WATCH_EVERY = 3.0
NOTE_OUTPUT = 1500  # characters of output in the wl note
FP_RE = re.compile(r"[0-9a-f]{4}(?:-[0-9a-f]{4}){3}")
HEADERS = web_terminal.HEADERS

# Requests that this server sent: id -> {"host", "helper_host", "num", "command", "login", "at"}.
ISSUED: dict[str, dict] = {}
WATCHERS: set = set()  # the running watch() tasks (a reference keeps them alive)


def install_command(fp: str = "") -> str:
    return f"sudo bash {SCRIPTS / 'install.sh'}" + (f" --enroll {fp}" if fp else "")


def deploy_command(host: str, fp: str = "") -> str:
    return f"bash {SCRIPTS / 'deploy.sh'} {host}" + (f" {fp}" if fp else "")


# ---- transport -----------------------------------------------------------------------------------

def transport(host: str, msg: dict) -> dict:
    """Send one message to the helper of `host` (LOCAL or a name that valid_host() accepted)."""
    if host == LOCAL:
        try:
            return passkey_sudo.call_socket(msg, passkey_sudo.SOCKET_PATH)
        except (OSError, ValueError) as e:
            return {"ok": False, "missing": True,
                    "text": f"passkey-sudo does not run on this machine ({type(e).__name__}). Install it: "
                            f"{install_command()}"}
    if not web_terminal.HOST_RE.fullmatch(host):
        return {"ok": False, "text": "bad host name"}
    try:
        result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", host, CLIENT],
                                input=json.dumps(msg), capture_output=True, text=True, timeout=SSH_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as e:
        return {"ok": False, "text": f"ssh {host} failed: {e}"}
    try:
        reply = json.loads(result.stdout.strip().splitlines()[-1])
        if isinstance(reply, dict):
            return reply
    except (ValueError, IndexError):
        pass
    if result.returncode == 127 or "not found" in result.stderr or "No such file" in result.stderr:
        return {"ok": False, "missing": True,
                "text": f"passkey-sudo is not installed on {host}. Install it from this machine: {deploy_command(host)}"}
    return {"ok": False, "text": f"ssh {host} failed (exit {result.returncode}): {result.stderr.strip()[-300:]}"}


TRANSPORT = transport  # tests replace it


def call(host: str, msg: dict) -> dict:
    return TRANSPORT(host, msg)


# ---- key file (public keys of passkeys that the user made in the dashboard) ----------------------

def read_key_file(path: Path | None = None) -> list[dict]:
    try:
        data = json.loads((path or KEYS_FILE).read_text())
    except (OSError, ValueError):
        return []
    return [e for e in data if isinstance(e, dict)] if isinstance(data, list) else []


def key_summary(entry: dict) -> dict:
    try:
        fp = passkey_sudo.fingerprint(passkey_sudo.unb64u(entry.get("spki"), "spki", 8192))
    except passkey_sudo.Refused:
        fp = "?"
    return {"fingerprint": fp, "label": entry.get("label", ""), "created": entry.get("created", ""),
            "login": entry.get("login", "")}


def registration_entry(body: dict, who: str) -> dict:
    """Check the form of a registration from the page (root checks it again at enrollment)."""
    entry = {}
    for name, limit in (("id", 2048), ("spki", 8192), ("client_data_json", 8192), ("authenticator_data", 8192)):
        passkey_sudo.unb64u(body.get(name), name, limit)  # raises Refused
        entry[name] = body[name]
    client = json.loads(passkey_sudo.unb64u(entry["client_data_json"]))
    if not isinstance(client, dict) or client.get("type") != "webauthn.create":
        raise passkey_sudo.Refused("clientDataJSON is not a registration")
    label = body.get("label") if isinstance(body.get("label"), str) else ""
    entry["label"] = passkey_sudo.CONTROL_RE.sub(" ", label)[:80] or "passkey"
    entry["created"] = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    entry["login"] = who
    return entry


def save_key(entry: dict, path: Path | None = None) -> None:
    path = path or KEYS_FILE
    entries = [e for e in read_key_file(path) if e.get("id") != entry["id"]] + [entry]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(entries, indent=1))
    os.replace(tmp, path)


# ---- the wl note ---------------------------------------------------------------------------------

def note_text(issued: dict, result: dict) -> str:
    code = result.get("exit_code")
    status = "timed out" if result.get("timed_out") else f"exit code {code}"
    tail = str(result.get("output_tail") or "")[-NOTE_OUTPUT:].replace("```", "'''")
    return (f"Passkey sudo on {issued['helper_host']}: {status}. Approved by {issued['login']}. "
            f"Command: `{issued['command']}`. Output end:\n```\n{tail.rstrip()}\n```")


def write_note(who: str, num: int, text: str) -> None:
    from .dashboard_server import WL
    try:
        subprocess.run([sys.executable, WL, "--as", who, "note", str(num), text], capture_output=True, text=True,
                       timeout=60, cwd=config.BASE_DIR)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("passkey: wl note on #%s failed: %s", num, e)


NOTE_WRITER = write_note  # tests replace it


async def watch(rid: str) -> None:
    """Wait for the result of an approved request; then write one wl note on its work item."""
    issued = ISSUED.get(rid)
    deadline = time.monotonic() + WATCH_LIMIT
    while issued and time.monotonic() < deadline:
        await asyncio.sleep(WATCH_EVERY)
        result = await asyncio.to_thread(call, issued["host"], {"op": "result", "id": rid})
        if result.get("state") == "done" and not issued.get("noted"):
            issued["noted"] = True
            issued["result"] = result
            await asyncio.to_thread(NOTE_WRITER, issued["login"], issued["num"], note_text(issued, result))
            return
    log.warning("passkey: no result for request %s", rid)


def prune(now: float | None = None) -> None:
    now = time.time() if now is None else now
    for rid in [r for r, v in ISSUED.items() if v["at"] < now - max(ISSUED_TTL, WATCH_LIMIT + 60)]:
        del ISSUED[rid]


# ---- routes --------------------------------------------------------------------------------------

def _json(data: dict, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, headers=HEADERS)


def _guard(request) -> web.Response | None:
    if not web_terminal.allowed(request):
        return web.Response(status=403, text="Passkey approval is off, or your login may not use it.", headers=HEADERS)
    if request.method == "POST" and request.headers.get("Origin") is not None and not web_terminal._same_origin(request):
        return _json({"ok": False, "text": "cross-origin request refused"}, 403)
    return None


async def info_route(request):
    refused = _guard(request)
    if refused:
        return refused
    local = await asyncio.to_thread(call, LOCAL, {"op": "info"})
    return _json({"ok": True, "rp_id": passkey_sudo.DEFAULT_RP_ID, "origin": passkey_sudo.DEFAULT_ORIGIN,
                  "keys": [key_summary(e) for e in read_key_file()], "local": local,
                  "install": install_command(), "deploy": deploy_command("<host>"), "login": web_terminal.login(request)})


async def enroll_route(request):
    refused = _guard(request)
    if refused:
        return refused
    try:
        entry = registration_entry(await web_terminal._body(request), web_terminal.login(request))
    except (passkey_sudo.Refused, ValueError) as e:
        return _json({"ok": False, "text": f"not a passkey registration: {e}"}, 400)
    await asyncio.to_thread(save_key, entry)
    fp = key_summary(entry)["fingerprint"]
    log.info("passkey: %s saved key %s", web_terminal.login(request), fp)
    return _json({"ok": True, "fingerprint": fp, "install": install_command(fp),
                  "deploy": deploy_command("<host>", fp)})


async def request_route(request):
    refused = _guard(request)
    if refused:
        return refused
    from .dashboard_server import MACHINE, load_state
    body = await web_terminal._body(request)
    state = await asyncio.to_thread(load_state)
    command = web_terminal.find_command(state, body.get("num"), body.get("index"))
    if command is None:
        return _json({"ok": False, "text": "no such command: the work item is not blocked, or it changed"}, 404)
    if not command.strip().startswith("sudo "):
        return _json({"ok": False, "text": "only a command that starts with sudo can be approved"}, 400)
    hosts = await asyncio.to_thread(web_terminal.current_hosts, MACHINE)
    host = web_terminal.valid_host(body.get("host"), hosts)
    if host is None:
        return _json({"ok": False, "text": "pick a host of the list"}, 400)
    reply = await asyncio.to_thread(call, host, {"op": "request", "num": body["num"], "command": command})
    if not reply.get("ok") or not isinstance(reply.get("id"), str):
        return _json({**reply, "ok": False, "host": host}, 409)
    prune()
    ISSUED[reply["id"]] = {"host": host, "helper_host": str(reply.get("host", "")), "num": body["num"],
                           "command": command, "login": web_terminal.login(request), "at": time.time()}
    log.info("passkey: %s asked to run #%s command %s on %s", web_terminal.login(request), body["num"],
             body.get("index"), host)
    return _json({**reply, "host": host, "helper_host": reply.get("host", "")})


async def approve_route(request):
    refused = _guard(request)
    if refused:
        return refused
    body = await web_terminal._body(request)
    rid = body.get("id")
    issued = ISSUED.get(rid) if isinstance(rid, str) else None
    if issued is None:
        return _json({"ok": False, "text": "unknown request: ask again"}, 404)
    if body.get("host") != issued["host"]:
        return _json({"ok": False, "text": f"this request is for {issued['host']}, not {str(body.get('host'))[:64]}"}, 409)
    msg = {"op": "approve", "id": rid, "host": issued["helper_host"], "hash": body.get("hash"),
           "credential": body.get("credential")}
    reply = await asyncio.to_thread(call, issued["host"], msg)
    if not reply.get("ok"):
        return _json({**reply, "ok": False}, 409)
    issued["approved"] = True
    log.info("passkey: %s approved #%s on %s", web_terminal.login(request), issued["num"], issued["host"])
    task = asyncio.get_running_loop().create_task(watch(rid))
    WATCHERS.add(task)
    task.add_done_callback(WATCHERS.discard)
    return _json(reply)


async def result_route(request):
    refused = _guard(request)
    if refused:
        return refused
    rid = (await web_terminal._body(request)).get("id")
    issued = ISSUED.get(rid) if isinstance(rid, str) else None
    if issued is None:
        return _json({"ok": False, "text": "unknown request"}, 404)
    if issued.get("result"):
        return _json(issued["result"])
    return _json(await asyncio.to_thread(call, issued["host"], {"op": "result", "id": rid}))


def add_routes(app: web.Application, token: str) -> None:
    app.router.add_get(f"/{token}/passkey-info", info_route)
    app.router.add_post(f"/{token}/passkey-enroll", enroll_route)
    app.router.add_post(f"/{token}/passkey-request", request_route)
    app.router.add_post(f"/{token}/passkey-approve", approve_route)
    app.router.add_post(f"/{token}/passkey-result", result_route)
