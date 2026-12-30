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
- POST passkey-enroll-terminal {fingerprint} (#2696): types the enroll command of that key of the key file
  (install.sh --enroll FP, made here: no command text from the page) in the local window of the web
  terminal, with Enter. sudo asks for the password there. The page uses it for the first passkey of this
  machine; with a passkey enrolled, the page approves the same command with that passkey.
- POST passkey-request {num, index, host}: the command `index` of blocked work item `num` (as "Copy to
  terminal": no command text from the page) goes to the helper of `host`. The answer has the request id,
  the challenge, the hash, the script text and the helper's host name.
- POST passkey-approve {id, host, hash, credential}: only for a request that this server sent to that same
  host. After the helper starts the command, a task waits for its result and writes a `wl note`.
- POST passkey-result {id}: the result (state "running" or "done", exit code, end of the output).
- POST passkey-multi-request {command, hosts, num, cwd} (#2674): the same command (text from the "Run as
  root" form) goes to the helper of each chosen host. Each helper answers its own request (id, challenge,
  hash). The answer adds a group id, the batch (host, id, challenge, hash of each request) and the challenge
  for one assertion: passkey_sudo.batch_challenge(batch). A relative script path needs a working folder:
  the server tries the repo of the work item (topic, owner); else the answer lists folders to pick from.
- POST passkey-multi-approve {group, credential}: one assertion goes to each helper of the group, with the
  batch. Each helper checks that its own request is in the batch and that the batch is what the passkey
  signed, then does all its other checks. The answer has one result for each host.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from aiohttp import web

from . import config, passkey_sudo, web_terminal, worklog_dashboard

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
# Groups of requests for one assertion (#2674): group id -> {"ids", "batch", "login", "at"}.
GROUPS: dict[str, dict] = {}
HOME = Path.home()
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


def run_wl(who: str, argv: list[str]) -> bool:
    from .dashboard_server import WL
    try:
        out = subprocess.run([sys.executable, WL, "--as", who, *argv], capture_output=True, text=True,
                             timeout=60, cwd=config.BASE_DIR)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("passkey: wl %s failed: %s", argv[:2], e)
        return False
    if out.returncode != 0:
        log.warning("passkey: wl %s failed: %s", argv[:2], (out.stdout + out.stderr).strip()[:300])
    return out.returncode == 0


def write_note(who: str, num: int, text: str) -> None:
    run_wl(who, ["note", str(num), text])


NOTE_WRITER = write_note  # tests replace them
WL_RUNNER = run_wl


# ---- a run of a work item's command (#2696) ------------------------------------------------------
# multi-approve makes one run for the approved requests of a group with a work item. When the last host has
# its result, one note goes on the work item: "[passkey ok]" (exit 0 on each host, no refused host) or
# "[passkey failed]". After an OK run, the work item stops waiting for the user when each command of its
# block ran OK with passkey (worklog_dashboard.passkey_left): it goes back to its owner (claimed, with one
# wl message), or to open when the owner is gone. A failed run keeps the block.

def _status(result: dict) -> str:
    if result.get("lost"):
        return "no result"
    return "timed out" if result.get("timed_out") else f"exit code {result.get('exit_code')}"


def _ok(result: dict) -> bool:
    return result.get("exit_code") == 0 and not result.get("timed_out") and not result.get("lost")


def run_note(run: dict, when: str) -> tuple[bool, str]:
    """(ok, the note text) of a finished run."""
    rows = [(run["hosts"][rid], run["results"][rid]) for rid in run["ids"]]
    ok = not run["refused"] and all(_ok(r) for _, r in rows)
    shown = next(((h, r) for h, r in rows if not _ok(r)), rows[0] if rows else None)
    tail = worklog_dashboard.safe_tail((shown[1] if shown else {}).get("output_tail") or "")
    end = f"\nOutput end ({shown[0]}):\n```\n{tail}\n```" if shown else ""
    hosts = ", ".join(h for h, _ in rows)
    if ok:
        return True, (f"{worklog_dashboard.PASSKEY_OK} Ran with passkey on {hosts} at {when}: exit 0. "
                      f"Approved by {run['login']}. Command: `{run['command']}`.{end}")
    parts = [f"{h}: {_status(r)}" for h, r in rows] + [f"{h}: refused ({text})" for h, text in run["refused"]]
    return False, (f"{worklog_dashboard.PASSKEY_FAILED} Passkey sudo at {when}: {'; '.join(parts)}. The block stays. "
                   f"Approved by {run['login']}. Command: `{run['command']}`.{end}")


def after_ok_run(num: int, command: str, login: str, hosts: str, when: str) -> str:
    """After an OK run of a command of work item `num`: unblock it when no command of its block is left.
    Returns what it did (for the log and the tests)."""
    from .dashboard_server import load_state
    state = load_state()
    task = state.tasks.get(num)
    if task is None or task.status != "blocked":
        return "not blocked"
    commands, left = worklog_dashboard.passkey_left(task, command)
    if command not in commands:
        return "not a command of the block"
    if left:
        return f"{len(left)} command(s) left"
    return worklog_dashboard.hand_back(
        WL_RUNNER, state, num, login,
        f"The command of your block on #{num} ran with passkey on {hosts} at {when}: exit 0 (`{command}`).",
        "passkey ran the blocked command")


def after_failed_run(num: int, login: str, note: str) -> str:
    """After a failed run: the block stays; the owner agent (the parent of an ended subagent) gets the note
    (#2701). Returns the agent told, or ""."""
    from .dashboard_server import load_state
    state = load_state()
    if num not in state.tasks:
        return ""
    return worklog_dashboard.tell_owner(WL_RUNNER, state, num, login,
                                        f"A command of your block on #{num} failed when the user ran it with "
                                        f"passkey. #{num} stays blocked. {note}")


async def finish_run(run: dict) -> None:
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    ok, text = run_note(run, when)
    await asyncio.to_thread(NOTE_WRITER, run["login"], run["num"], text)
    if ok:
        hosts = ", ".join(run["hosts"][rid] for rid in run["ids"])
        did = await asyncio.to_thread(after_ok_run, run["num"], run["command"], run["login"], hosts, when)
        log.info("passkey: #%s ran OK on %s: %s", run["num"], hosts, did)
        run["did"] = did
    else:
        did = await asyncio.to_thread(after_failed_run, run["num"], run["login"], text)
        log.info("passkey: #%s failed: told %s", run["num"], did or "nobody")
        run["did"] = did


# A failure before a run (#2704): a request that no host gave (helper not reachable, refused), an unknown
# group, or an error in the browser (no passkey, the prompt refused after a retry, a network error: the page
# posts passkey-report). Each attempt gets one "[passkey failed]" note, and the owner agent gets it (#2701).
# A run of the helper (finish_run) writes its own note; request-time refusals of a batch go into that note.

def failure_note(login: str, command: str, parts: list[tuple[str, str]], when: str) -> str:
    return (f"{worklog_dashboard.PASSKEY_FAILED} Passkey sudo at {when}: "
            f"{'; '.join(f'{h}: {r}' for h, r in parts)}. Nothing ran. The block stays. Asked by {login}. "
            f"Command: `{command}`.")


async def report_failure(num: int, login: str, command: str, parts: list[tuple[str, str]]) -> None:
    text = failure_note(login, command, parts, time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()))
    await asyncio.to_thread(NOTE_WRITER, login, num, text)
    did = await asyncio.to_thread(after_failed_run, num, login, text)
    log.info("passkey: #%s failed before a run: told %s", num, did or "nobody")


def spawn_failure(num: int, login: str, command: str, parts: list[tuple[str, str]]) -> None:
    task = asyncio.get_running_loop().create_task(report_failure(num, login, command, parts))
    WATCHERS.add(task)
    task.add_done_callback(WATCHERS.discard)


async def _run_result(issued: dict, rid: str, result: dict) -> None:
    run = issued["run"]
    run["results"][rid] = result
    if len(run["results"]) == len(run["ids"]) and not run.get("finished"):
        run["finished"] = True
        await finish_run(run)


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
            if issued.get("run") is not None:
                await _run_result(issued, rid, result)
            elif issued.get("num") is not None:
                await asyncio.to_thread(NOTE_WRITER, issued["login"], issued["num"], note_text(issued, result))
            return
    log.warning("passkey: no result for request %s", rid)
    if issued and issued.get("run") is not None and not issued.get("noted"):
        issued["noted"] = True
        await _run_result(issued, rid, {"lost": True})


def prune(now: float | None = None) -> None:
    now = time.time() if now is None else now
    for rid in [r for r, v in ISSUED.items() if v["at"] < now - max(ISSUED_TTL, WATCH_LIMIT + 60)]:
        del ISSUED[rid]
    for gid in [g for g, v in GROUPS.items() if v["at"] < now - ISSUED_TTL]:
        del GROUPS[gid]


# ---- working folder of a relative script path (#2674) --------------------------------------------

def repo_dirs(home: Path | None = None) -> list[Path]:
    """The git checkouts under ~/github/ and ~/github/*/ (sorted)."""
    root = (home or HOME) / "github"
    out = []
    try:
        for d in sorted(root.iterdir()):
            if not d.is_dir():
                continue
            if (d / ".git").exists():
                out.append(d)
                continue
            out += [sub for sub in sorted(d.iterdir()) if sub.is_dir() and (sub / ".git").exists()]
    except OSError:
        pass
    return out


def cwd_choices(rel: str, task=None, home: Path | None = None) -> tuple[str | None, list[str]]:
    """(guess, choices) for a relative script path: choices are the checkouts that have the file; guess is
    the one whose folder name is the work item's topic (or a folder of WORKLOG_TOPIC_ALIASES for it, or the
    owner's name before "@"), if exactly one such checkout has the file."""
    if not isinstance(rel, str) or os.path.isabs(rel) or ".." in Path(rel).parts:
        return None, []
    choices = [d for d in repo_dirs(home) if (d / rel).is_file()]
    names = set()
    if task is not None:
        topic = str(getattr(task, "topic", "") or "")
        names |= {topic} | {folder for folder, t in config.WORKLOG_TOPIC_ALIASES.items() if t == topic}
        names.add(str(getattr(task, "owner", "") or "").split("@")[0])
    names.discard("")
    named = [d for d in choices if d.name in names]
    return (str(named[0]) if len(named) == 1 else None), [str(d) for d in choices[:20]]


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
                  "install": install_command(), "deploy": deploy_command("<host>"),
                  "deploy_all": f"bash {SCRIPTS / 'deploy-all.sh'}", "login": web_terminal.login(request)})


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


async def enroll_terminal_route(request):
    refused = _guard(request)
    if refused:
        return refused
    fp = (await web_terminal._body(request)).get("fingerprint")
    if not isinstance(fp, str) or not FP_RE.fullmatch(fp):
        return _json({"ok": False, "text": "fingerprint required"}, 400)
    if fp not in {key_summary(e)["fingerprint"] for e in await asyncio.to_thread(read_key_file)}:
        return _json({"ok": False, "text": f"no passkey {fp} in the key file"}, 404)
    command = install_command(fp)
    try:
        await asyncio.to_thread(web_terminal.type_command, LOCAL, command, True)
    except web_terminal.TmuxError as e:
        return _json({"ok": False, "text": str(e), "install": command}, 409)
    log.info("passkey: %s typed the enroll command of %s in the terminal", web_terminal.login(request), fp)
    return _json({"ok": True, "host": LOCAL, "install": command, "windows": await asyncio.to_thread(web_terminal.windows)})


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
    if not re.search(r"(?:^|[\s;&|(])sudo\s", command):
        return _json({"ok": False, "text": "only a command with sudo can be approved"}, 400)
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


async def multi_request_route(request):
    refused = _guard(request)
    if refused:
        return refused
    from .dashboard_server import MACHINE, load_state
    body = await web_terminal._body(request)
    command = body.get("command")
    if not isinstance(command, str) or not command.strip() or len(command) > passkey_sudo.COMMAND_MAX:
        return _json({"ok": False, "text": "type the command"}, 400)
    command = command.strip()
    num, task = body.get("num"), None
    if num is not None:
        state = await asyncio.to_thread(load_state)
        task = state.tasks.get(num) if type(num) is int else None
        if task is None:
            return _json({"ok": False, "text": f"no work item #{str(num)[:12]}"}, 400)
    cwd = body.get("cwd") or None
    if cwd is not None and not isinstance(cwd, str):
        return _json({"ok": False, "text": "bad working folder"}, 400)
    names = body.get("hosts")
    if not isinstance(names, list) or not names or len(names) > passkey_sudo.BATCH_MAX:
        return _json({"ok": False, "text": "pick at least one host"}, 400)
    known = await asyncio.to_thread(web_terminal.current_hosts, MACHINE)
    hosts = []
    for name in names:
        host = web_terminal.valid_host(name, known)
        if host is None:
            return _json({"ok": False, "text": f"not a host of the list: {str(name)[:64]}"}, 400)
        if host not in hosts:
            hosts.append(host)

    def ask(host, folder):
        return call(host, {"op": "request", "num": num, "command": command, "cwd": folder})

    replies = await asyncio.gather(*(asyncio.to_thread(ask, h, cwd) for h in hosts))
    need = next((r["need_cwd"] for r in replies if isinstance(r.get("need_cwd"), str)), None)
    guess, choices = (cwd_choices(need, task) if need and not cwd else (None, []))
    if guess:
        again = [i for i, r in enumerate(replies) if r.get("need_cwd")]
        redo = await asyncio.gather(*(asyncio.to_thread(ask, hosts[i], guess) for i in again))
        for i, r in zip(again, redo):
            replies[i] = r
    prune()
    login = web_terminal.login(request)
    rows, batch, seen, allow, rp_ids, refused = [], [], {}, None, set(), []
    for host, reply in zip(hosts, replies):
        row = {**reply, "host": host, "helper_host": reply.get("host", "")}
        if reply.get("ok") and isinstance(reply.get("id"), str):
            helper = str(reply.get("host", ""))
            if helper in seen:
                row = {"ok": False, "host": host, "text": f"the same machine as {seen[helper]}: it runs once there"}
            else:
                seen[helper] = host
                ISSUED[reply["id"]] = {"host": host, "helper_host": helper, "num": num, "command": command,
                                       "hash": reply.get("hash"), "login": login, "at": time.time()}
                batch.append({k: reply.get(k) for k in ("host", "id", "challenge", "hash")})
                rp_ids.add(reply.get("rp_id"))
                ids = set(reply.get("allow_credentials") or [])
                allow = ids if allow is None else allow & ids
        elif reply.get("need_cwd"):
            row["choices"] = choices
        else:
            refused.append((host, str(reply.get("text") or "refused")[:300]))
        rows.append(row)
    out = {"ok": bool(batch), "requests": rows, "cwd_guess": guess, "command": command, "num": num}

    def failed(text: str, parts: list[tuple[str, str]]) -> web.Response:
        # A work item's command that no host can run: one note, the agent is told (#2704). A working folder
        # to pick is no failure: the page asks for it.
        noted = num is not None and not any(r.get("need_cwd") for r in rows)
        if noted:
            spawn_failure(num, login, command, parts)
        return _json({**out, "ok": False, "text": text, "noted": noted}, 409)

    if not batch:
        return failed("no host gave a request: " + "; ".join(f"{r['host']}: {r.get('text', '?')}" for r in rows),
                      refused or [(r["host"], str(r.get("text", "?"))) for r in rows])
    if len(rp_ids) != 1:
        text = "the hosts have different rpIds: one passkey cannot approve them all"
        return failed(text, [(", ".join(hosts), text)])
    try:
        # One host: sign the helper's own challenge, so a helper from before #2674 (no batch support) works too.
        challenge = batch[0]["challenge"] if len(batch) == 1 else passkey_sudo.b64u(passkey_sudo.batch_challenge(batch))
    except passkey_sudo.Refused as e:
        return failed(str(e), [(", ".join(hosts), str(e))])
    gid = secrets.token_hex(16)
    GROUPS[gid] = {"ids": [e["id"] for e in batch], "batch": batch, "login": login, "at": time.time(),
                   "refused": refused}  # the hosts that gave no request: in the note of the run
    log.info("passkey: %s asked to run %r on %s (group %s)", login, command, ", ".join(e["host"] for e in batch), gid)
    return _json({**out, "group": gid, "batch": batch, "challenge": challenge, "rp_id": rp_ids.pop(),
                  "allow_credentials": sorted(allow or [])})


async def multi_approve_route(request):
    refused = _guard(request)
    if refused:
        return refused
    body = await web_terminal._body(request)
    gid = body.get("group")
    group = GROUPS.pop(gid, None) if isinstance(gid, str) else None  # one attempt for each group
    if group is None:
        return _json({"ok": False, "text": "unknown group: ask again"}, 404)
    credential = body.get("credential")

    def approve(rid):
        issued = ISSUED.get(rid)
        if issued is None:
            return {"ok": False, "text": "unknown request"}
        msg = {"op": "approve", "id": rid, "host": issued["helper_host"], "hash": issued["hash"], "credential": credential}
        if len(group["batch"]) > 1:
            msg["batch"] = group["batch"]
        return call(issued["host"], msg)

    replies = await asyncio.gather(*(asyncio.to_thread(approve, rid) for rid in group["ids"]))
    first = ISSUED.get(group["ids"][0]) or {}
    run = None
    if first.get("num") is not None:
        run = {"num": first["num"], "command": first["command"], "login": web_terminal.login(request),
               "ids": [rid for rid, reply in zip(group["ids"], replies) if reply.get("ok")],
               "hosts": {rid: (ISSUED.get(rid) or {}).get("helper_host") or (ISSUED.get(rid) or {}).get("host", "")
                         for rid in group["ids"]},
               "refused": [((ISSUED.get(rid) or {}).get("host", "?"), reply.get("text", "?"))
                           for rid, reply in zip(group["ids"], replies) if not reply.get("ok")]
               + [tuple(r) for r in group.get("refused", [])],
               "results": {}}
    results = []
    for rid, reply in zip(group["ids"], replies):
        issued = ISSUED.get(rid) or {}
        results.append({**reply, "id": rid, "host": issued.get("host", ""), "helper_host": issued.get("helper_host", "")})
        if reply.get("ok"):
            issued["approved"] = True
            if run is not None:
                issued["run"] = run
            task = asyncio.get_running_loop().create_task(watch(rid))
            WATCHERS.add(task)
            task.add_done_callback(WATCHERS.discard)
    log.info("passkey: %s approved group %s: %s", web_terminal.login(request), gid,
             ", ".join(f"{r['host']}={'ok' if r.get('ok') else 'refused'}" for r in results))
    ok = any(r.get("ok") for r in results)
    if run is not None and not run["ids"]:  # each host refused: one note, the block stays
        task = asyncio.get_running_loop().create_task(finish_run(run))
        WATCHERS.add(task)
        task.add_done_callback(WATCHERS.discard)
    return _json({"ok": ok, "results": results, "noted": run is not None, **({} if ok else {"text": "; ".join(
        f"{r['host']}: {r.get('text', '?')}" for r in results)})}, 200 if ok else 409)


REASON_MAX = 500


async def report_route(request):
    """POST <token>/passkey-report {"num", "command", "hosts", "reason"} (#2704): an "Approve with passkey" of a
    work item failed in the browser (no passkey, the prompt refused after a retry, a network error, an unknown
    group). One "[passkey failed]" note on the item; its agent gets it."""
    refused = _guard(request)
    if refused:
        return refused
    from .dashboard_server import load_state
    body = await web_terminal._body(request)
    num, command, reason, hosts = body.get("num"), body.get("command"), body.get("reason"), body.get("hosts") or []
    if (type(num) is not int or not isinstance(command, str) or not command.strip()
            or len(command) > passkey_sudo.COMMAND_MAX or not isinstance(reason, str) or not reason.strip()
            or not isinstance(hosts, list) or len(hosts) > passkey_sudo.BATCH_MAX
            or not all(isinstance(h, str) and 0 < len(h) <= 64 for h in hosts)):
        return _json({"ok": False, "text": "num, command, reason and hosts required"}, 400)
    state = await asyncio.to_thread(load_state)
    if num not in state.tasks:
        return _json({"ok": False, "text": f"no work item #{num}"}, 400)
    spawn_failure(num, web_terminal.login(request), command.strip(),
                  [(", ".join(hosts) or "the browser", " ".join(reason.split())[:REASON_MAX])])
    return _json({"ok": True})


def add_routes(app: web.Application, token: str) -> None:
    app.router.add_get(f"/{token}/passkey-info", info_route)
    app.router.add_post(f"/{token}/passkey-enroll", enroll_route)
    app.router.add_post(f"/{token}/passkey-enroll-terminal", enroll_terminal_route)
    app.router.add_post(f"/{token}/passkey-request", request_route)
    app.router.add_post(f"/{token}/passkey-approve", approve_route)
    app.router.add_post(f"/{token}/passkey-result", result_route)
    app.router.add_post(f"/{token}/passkey-multi-request", multi_request_route)
    app.router.add_post(f"/{token}/passkey-multi-approve", multi_approve_route)
    app.router.add_post(f"/{token}/passkey-report", report_route)
