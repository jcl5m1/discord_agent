"""Non-raw AI providers as their own OS user (#1431, placeframe #1427).

Placeframe's rule: raw imagery only on trusted hosts and providers. Kimi (Moonshot) and Muse (Meta) are
"non-raw" providers: they may work on code and redacted data only. The software check in placeframe-nav
(image_access/agent_guard.py) finds the provider from the process tree: a guard against mistakes, not a
wall. This module makes it a wall: the harness starts the CLIs of the non-raw providers as a separate OS
user (NONRAW_USER, e.g. pfnonraw) that cannot read raw data or credentials.

    sudo -n -u <NONRAW_USER> <NONRAW_LAUNCHER> run --cwd DIR --run ID --stdin-json -- kimi

The launcher (tools/nonraw/pfnonraw-launch, installed root-owned by tools/nonraw/setup_nonraw_user.sh) checks
again that its user cannot read the forbidden paths, then starts the CLI. The CLI's arguments (the prompt)
and the environment values in the launcher's ENV_KEYS pass on stdin, not on the command line (so not in
sudo's log or in `ps`); the worklog token is a separate one that
works only for `wl` (WorklogService.nonraw_token).

The flag: NONRAW_USER empty (the default) = off; this module then changes nothing. NONRAW_USER set = on:
a non-raw provider runs only through the launcher. When the user, the launcher or its self check is missing,
the turn fails with NonrawRefused and a log line. It never falls back to running the CLI as the harness user.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import stat
import subprocess
import time

from . import config

try:
    import pwd
except ImportError:  # Windows: no OS user to switch to, so check() refuses (#2775)
    pwd = None

log = logging.getLogger("discord_agent.nonraw")

READY_OK_TTL = 300.0  # seconds a passed check stays valid
READY_FAIL_TTL = 60.0  # seconds before a failed check is tried again
CHECK_TIMEOUT = 20.0
_ready: tuple[bool, str, float] | None = None


class NonrawRefused(RuntimeError):
    """A non-raw provider was asked to run, but the wall is not in place: it does not run."""


def enabled() -> bool:
    return bool(config.NONRAW_USER)


def applies(cli: str) -> bool:
    """True when the flag is on and `cli` (kimi, muse) is a non-raw provider's CLI."""
    return enabled() and cli in config.NONRAW_PROVIDERS


def _launcher_problem(path: str) -> str | None:
    """Why the launcher file is not safe to run through sudo, else None."""
    try:
        st = os.stat(path)
    except OSError as e:
        return f"launcher {path} missing ({e.strerror})"
    if st.st_uid != 0:
        return f"launcher {path} is not owned by root"
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return f"launcher {path} is writable by group or others"
    return None


def _sudo(*args: str) -> list[str]:
    return ["sudo", "-n", "-u", config.NONRAW_USER, config.NONRAW_LAUNCHER, *args]


def check(now: float | None = None) -> tuple[bool, str]:
    """(ready, reason): the user exists, the launcher is root-owned and its self check passes as the user."""
    global _ready
    now = time.monotonic() if now is None else now
    if _ready is not None and now - _ready[2] < (READY_OK_TTL if _ready[0] else READY_FAIL_TTL):
        return _ready[0], _ready[1]
    ok, why = False, ""
    if pwd is None:
        _ready = (False, "this OS has no pwd module (Windows): the wall needs a Unix OS user", now)
        log.warning("non-raw providers %s refused: %s", ",".join(config.NONRAW_PROVIDERS), _ready[1])
        return _ready[0], _ready[1]
    try:
        pwd.getpwnam(config.NONRAW_USER)
    except KeyError:
        why = f"the OS user {config.NONRAW_USER} does not exist (run tools/nonraw/setup_nonraw_user.sh as root)"
    else:
        why = _launcher_problem(config.NONRAW_LAUNCHER) or ""
        if not why:
            try:
                r = subprocess.run(_sudo("check"), capture_output=True, text=True, timeout=CHECK_TIMEOUT,
                                   stdin=subprocess.DEVNULL, cwd="/")
                ok = r.returncode == 0
                why = (r.stdout or r.stderr).strip()[:300] or f"exit {r.returncode}"
            except (OSError, subprocess.TimeoutExpired) as e:
                why = f"launcher check failed: {e}"
    if not ok:
        log.warning("non-raw providers %s refused: %s", ",".join(config.NONRAW_PROVIDERS), why)
    _ready = (ok, why, now)
    return ok, why


def require(cli: str) -> None:
    """Raises NonrawRefused (and logs) when `cli` must not start now."""
    ok, why = check()
    if not ok:
        raise NonrawRefused(
            f"{cli} is a non-raw provider and runs only as the OS user {config.NONRAW_USER} (#1431), "
            f"but that is not ready: {why}. Nothing was started as the harness user.")


def new_run_id() -> str:
    return "r" + secrets.token_hex(8)


def command(cli: str, args: list[str], cwd: str | None = None, run_id: str | None = None,
            stdin_json: bool = False) -> list[str]:
    """The sudo command that runs `cli args` as the non-raw user. cwd None: that user's home.
    stdin_json: args are not on the command line; send stdin_payload(args, env) first on stdin."""
    out = _sudo("run", "--cwd", cwd or "-")
    if run_id:
        out += ["--run", run_id]
    if stdin_json:
        return out + ["--stdin-json", "--", cli]
    return out + ["--", cli, *args]


def stdin_payload(args: list[str], env: dict[str, str] | None) -> bytes:
    """What --stdin-json reads: a byte count line, then JSON {"env", "args"}. env keeps only the values the
    launcher accepts (it drops all others too), and never the main worklog token."""
    keep = {k: v for k, v in (env or {}).items() if k in config.NONRAW_ENV_KEYS}
    try:  # the main token opens the dashboard routes; only the wl-only one may pass
        if keep.get("WORKLOG_TOKEN") == (config.DATA_DIR / "worklog_token").read_text().strip():
            del keep["WORKLOG_TOKEN"]
    except OSError:
        pass
    body = json.dumps({"env": keep, "args": list(args)}).encode()
    return f"{len(body)}\n".encode() + body


def sudo_env() -> dict[str, str]:
    """The environment of the sudo process itself: nothing from the harness's .env (sudo drops it anyway)."""
    return {k: os.environ[k] for k in ("PATH", "LANG") if k in os.environ}


def signal_run(run_id: str, sig: str, wait: bool = True) -> None:
    """INT, TERM or KILL to a run through the launcher (the harness user cannot signal the user's processes)."""
    try:
        if wait:
            subprocess.run(_sudo("signal", run_id, sig), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=15, cwd="/")
        else:
            subprocess.Popen(_sudo("signal", run_id, sig), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, cwd="/", start_new_session=True)
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("non-raw signal %s to run %s failed: %s", sig, run_id, e)


_query_cache: dict[str, tuple[float, object]] = {}


def query(name: str, default, ttl: float = 0.0):
    """A launcher read command (kimi-sessions, kimi-models, muse-auth) as JSON; default when it fails.
    ttl: seconds an answer is used again (kimi-models: autocomplete asks often)."""
    hit = _query_cache.get(name)
    if ttl and hit and time.monotonic() - hit[0] < ttl:
        return hit[1]
    ok, _ = check()
    if not ok:
        return default
    try:
        r = subprocess.run(_sudo(name), capture_output=True, text=True, timeout=CHECK_TIMEOUT,
                           stdin=subprocess.DEVNULL, cwd="/")
        if r.returncode == 0:
            value = json.loads(r.stdout)
            _query_cache[name] = (time.monotonic(), value)
            return value
        log.warning("non-raw %s failed: %s", name, (r.stderr or r.stdout).strip()[:300])
    except (OSError, subprocess.TimeoutExpired, ValueError) as e:
        log.warning("non-raw %s failed: %s", name, e)
    return default
