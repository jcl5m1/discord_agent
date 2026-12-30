"""Public check of the Video Annotation tool (work item 2572), part of the uptime monitor.

The tool runs on gx10-645d behind a Cloudflare tunnel. When gx10 resets, annotators see Cloudflare
error 1033. This check runs on 28palomas-rtx3090, the one monitor of the public route (agreed with
Arnab's devops-agent through beacon@gx10-645d). It never restarts anything.

Every ANNOT_INTERVAL seconds (default 60), one probe with a total deadline of ANNOT_DEADLINE seconds
(default 10), certificate verification, no redirects and no cached reply:

1. GET / must give HTTP 200, text/html, the title "Video Annotator" and the React root `id="root"`.
2. GET /api/auth-config must give HTTP 200 and a JSON object with the key "google_enabled". This
   proves that the backend answers, not only a cached page.

A login page, a redirect, a Cloudflare wait page, a Cloudflare error page (e.g. 1033) or another
HTTP status is a failure. After a failure, the check tests the internet of 28palomas (the uptime
targets). If the internet is down too, the result is "unknown" (a runner problem), not a failure.
An unknown result and a missed check do not count as a success.

One probe is one round: the round is good only if both requests pass. Two failed requests in one
round are one bad round. Alerts: DOWN_AFTER bad rounds in a row give one down alert. UP_AFTER successes in a row after that give
one recovery alert. Each incident has a stable ID from the UTC time of its first failure
(VA-YYYYMMDD-HHMMZ), and each alert gives its original UTC time, also when it is delivered late. No repeat alerts while down. An unknown state that lasts PAUSE_AFTER seconds
gives one "checks paused" note, and one "checks run again" note when it ends.

Alert paths:
- Johnny: a Discord post in the last active channel (REST, as the watchdog posts). It does not use
  gx10.
- Arnab's devops-agent: a worklog message to agentmail-bridge@gx10-645d with the first line
  "mail:devops-agent <subject>". The worklog keeps the message until the bridge on gx10 reads it, so
  an alert sent while gx10 is down arrives when gx10 is back. The text names the tool only as
  "Video Annotation": no addresses, links or keys.
If a send fails, the alert stays in the outbox in the state file and the next check sends it again.

State (data/annotmon_state.json) keeps the incident across a restart, so a restart sends no alert.
Events in uptime.jsonl: annot_down, annot_up, annot_paused, annot_resumed.

ANNOT_MONITOR=0 turns the check off.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import ssl
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Awaitable, Callable

from . import config

log = logging.getLogger("annotmon")

ENABLED = os.environ.get("ANNOT_MONITOR", "1") != "0"
URL = os.environ.get("ANNOT_URL", "https://annotations-internal.lgitech.net").rstrip("/")
INTERVAL = float(os.environ.get("ANNOT_INTERVAL", "60"))
DEADLINE = float(os.environ.get("ANNOT_DEADLINE", "10"))
DOWN_AFTER = 2
UP_AFTER = 2
PAUSE_AFTER = 600.0  # an unknown state this long gives one "checks paused" note
OUTBOX_MAX_AGE = 7 * 86400
STATE_PATH: Path = config.DATA_DIR / "annotmon_state.json"
BRIDGE = os.environ.get("ANNOT_BRIDGE", "agentmail-bridge@gx10-645d")
MAILBOX = os.environ.get("ANNOT_MAILBOX", "devops-agent")
NAME = "Video Annotation"

TITLE_MARK = "<title>Video Annotator</title>"
ROOT_MARK = 'id="root"'
API_PATH = "/api/auth-config"
API_KEY = "google_enabled"
USER_AGENT = "discord-agent-annotmon/1.0 (uptime check)"

OK = "ok"
UNKNOWN = "unknown"
KINDS = {
    "timeout": "no answer in the deadline",
    "connect": "connection failed",
    "tls": "certificate or TLS error",
    "cloudflare_1033": "Cloudflare error 1033 (tunnel not connected)",
    "cloudflare_error": "Cloudflare error page",
    "wait_page": "Cloudflare wait page",
    "login_page": "login page",
    "redirect": "redirect",
    "http_status": "bad HTTP status",
    "no_content": "page without the expected content",
    "api_error": "backend API without the expected answer",
}


# --- probe ---

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # urllib then raises HTTPError with the 3xx code


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        _NoRedirect, urllib.request.HTTPSHandler(context=ssl.create_default_context()))


def _get(opener, url: str, deadline: float) -> tuple[int, dict, str]:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("deadline")
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT, "Cache-Control": "no-cache, no-store", "Pragma": "no-cache",
        "Accept": "text/html,application/json"})
    try:
        with opener.open(req, timeout=left) as resp:
            body = resp.read(256 * 1024).decode("utf-8", "replace")
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, body
    except urllib.error.HTTPError as e:
        try:
            body = e.read(256 * 1024).decode("utf-8", "replace")
        except Exception:
            body = ""
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, body


def classify_page(status: int, headers: dict, body: str) -> tuple[str, str]:
    """(kind, detail) of one answer for "/": kind OK or a key of KINDS."""
    low = body.lower()
    if 300 <= status < 400:
        return "redirect", f"HTTP {status}"
    if "error code: 1033" in low or "error 1033" in low or ("1033" in low and "cloudflare" in low):
        return "cloudflare_1033", f"HTTP {status}"
    if "just a moment" in low or "cf-challenge" in low or "challenge-platform" in low:
        return "wait_page", f"HTTP {status}"
    if status != 200:
        if "cloudflare" in low or (headers.get("server", "").lower() == "cloudflare" and status >= 520):
            return "cloudflare_error", f"HTTP {status}"
        return "http_status", f"HTTP {status}"
    if TITLE_MARK in body and ROOT_MARK in body:
        return OK, ""
    if "login" in low or "sign in" in low or "password" in low:
        return "login_page", "HTTP 200"
    return "no_content", f"HTTP 200, {len(body)} bytes"


def probe(base: str = URL, timeout: float = DEADLINE, opener=None) -> tuple[str, str]:
    """One check of the public route: (kind, detail). kind is OK or a key of KINDS."""
    opener = opener or _opener()
    deadline = time.monotonic() + timeout
    nonce = int(time.time())
    try:
        kind, detail = classify_page(*_get(opener, f"{base}/?annotmon={nonce}", deadline))
        if kind != OK:
            return kind, detail
        status, _, body = _get(opener, f"{base}{API_PATH}?annotmon={nonce}", deadline)
        if 300 <= status < 400:
            return "redirect", f"API HTTP {status}"
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if status != 200 or not isinstance(data, dict) or API_KEY not in data:
            page_kind, detail = classify_page(status, {}, body)
            if page_kind in ("cloudflare_1033", "wait_page"):
                return page_kind, "API " + detail
            return "api_error", f"API HTTP {status}"
        return OK, ""
    except (TimeoutError, socket.timeout):
        return "timeout", f"over {timeout:g} s"
    except urllib.error.URLError as e:
        reason = e.reason
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return "timeout", f"over {timeout:g} s"
        if isinstance(reason, ssl.SSLError):
            return "tls", str(reason)[:120]
        return "connect", str(reason)[:120]
    except ssl.SSLError as e:
        return "tls", str(e)[:120]
    except OSError as e:
        return "connect", str(e)[:120]


# --- state machine ---

def utc(ts: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(ts)) if ts else "unknown"


def duration(seconds: float) -> str:
    s = int(round(seconds))
    h, m = s // 3600, (s % 3600) // 60
    return f"{h} h {m} min" if h else f"{m} min {s % 60} s"


def _clean(detail: str) -> str:
    """No addresses or links in alert text (agent-mail rule)."""
    host = URL.split("://", 1)[-1].split("/", 1)[0]
    return detail.replace(URL, "the tool").replace(host, "the tool host")


def new_state() -> dict:
    return {"status": "up", "fails": 0, "goods": 0, "first_fail": None, "down_since": None,
            "last_success": None, "last_check": None, "kind": None, "detail": "", "incident": None,
            "unknown_since": None, "paused_sent": False, "outbox": []}


def _alert(state: dict, now: float, subject: str, text: str, event: str) -> list[tuple[str, dict]]:
    """Queue one alert for Johnny and one for the devops-agent."""
    text += f" Alert time: {utc(now)}."
    for to in ("johnny", "devops"):  # each path is sent and retried on its own
        state["outbox"].append({"to": to, "subject": subject, "text": text, "ts": now})
    return [(event, {"incident": state["incident"], "kind": state.get("kind")})]


def step(state: dict, now: float, kind: str, detail: str = "") -> list[tuple[str, dict]]:
    """Apply one check result to the state. Puts alerts in state["outbox"]; returns uptime events."""
    events: list[tuple[str, dict]] = []
    state["last_check"] = now
    if kind == UNKNOWN:
        state["unknown_since"] = state.get("unknown_since") or now
        if not state.get("paused_sent") and now - state["unknown_since"] >= PAUSE_AFTER:
            state["paused_sent"] = True
            events += _alert(
                state, now, f"{NAME} checks paused",
                f"{NAME}: the public check on 28palomas is paused. The internet connection of the check "
                f"machine fails ({detail or 'runner problem'}). This is not a tool outage. "
                f"Unknown since: {utc(state['unknown_since'])}. Last success: {utc(state.get('last_success'))}.",
                "annot_paused")
        return events
    if state.get("paused_sent"):
        events += _alert(
            state, now, f"{NAME} checks run again",
            f"{NAME}: the public check on 28palomas runs again. It was paused from "
            f"{utc(state['unknown_since'])} to {utc(now)} ({duration(now - state['unknown_since'])}).",
            "annot_resumed")
    state["unknown_since"], state["paused_sent"] = None, False

    if kind == OK:
        state["last_success"] = now
        state["fails"] = 0
        state["goods"] = state.get("goods", 0) + 1
        if state["status"] == "down" and state["goods"] >= UP_AFTER:
            since = state.get("down_since") or now
            events += _alert(
                state, now, f"{NAME} up again (incident {state['incident']})",
                f"{NAME} is UP again (incident {state['incident']}). The public check passed "
                f"{UP_AFTER} rounds in a row from 28palomas. Down from {utc(since)} to {utc(now)} "
                f"({duration(now - since)}). Failure type was: {KINDS.get(state.get('kind'), state.get('kind'))}.",
                "annot_up")
            state["status"], state["down_since"] = "up", None
        if state["status"] == "up":
            state["first_fail"] = None
        return events

    state["goods"] = 0
    state["fails"] = state.get("fails", 0) + 1
    state["first_fail"] = state.get("first_fail") or now
    state["kind"], state["detail"] = kind, _clean(detail)
    why = f" ({state['detail']})" if state["detail"] else ""
    if state["status"] == "up" and state["fails"] >= DOWN_AFTER:
        state["incident"] = time.strftime("VA-%Y%m%d-%H%MZ", time.gmtime(state["first_fail"]))
        state["status"], state["down_since"] = "down", state["first_fail"]
        events += _alert(
            state, now, f"{NAME} down (incident {state['incident']})",
            f"{NAME} is DOWN (incident {state['incident']}). The public check failed {state['fails']} "
            f"rounds in a row from 28palomas. Failure type: {KINDS.get(kind, kind)}"
            f"{why}. First failure: {utc(state['first_fail'])}. "
            f"Last success: {utc(state.get('last_success'))}. Nothing restarts automatically. "
            f"One recovery alert follows when the page is stable again.",
            "annot_down")
    return events


# --- storage and delivery ---

def read_state(path: Path | None = None) -> dict:
    state = new_state()
    try:
        state.update(json.loads((path or STATE_PATH).read_text()))
    except (OSError, ValueError):
        pass
    return state


def write_state(state: dict, path: Path | None = None) -> None:
    path = path or STATE_PATH
    tmp = path.with_suffix(".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(state))
        tmp.replace(path)
    except OSError as e:
        log.warning("can't write %s: %s", path, e)


def send_discord(subject: str, text: str) -> bool:
    """Post in the last active channel, as the watchdog does (REST, no gateway, no gx10)."""
    from . import watchdog
    channels = watchdog._alert_channels(json.loads(config.HEARTBEAT_PATH.read_text()))
    if not channels:
        return False
    watchdog._post(channels[0], text[:1900])
    return True


def send_devops(subject: str, text: str) -> bool:
    """A worklog message to the agent-mail bridge on gx10; the worklog keeps it until gx10 reads it."""
    from . import agentmail_bridge
    ok, out = agentmail_bridge.send_worklog(
        BRIDGE, f"mail:{MAILBOX} {subject}\n{text}", as_=f"harness@{socket.gethostname().split('.')[0]}")
    if not ok:
        log.warning("annotmon: worklog send failed: %.200s", out)
    return ok


SENDERS: dict[str, Callable[[str, str], bool]] = {"johnny": send_discord, "devops": send_devops}


def flush(state: dict, now: float, senders: dict | None = None) -> None:
    """Send the queued alerts; keep the ones that fail for the next check."""
    senders = senders or SENDERS
    keep = []
    for msg in state.get("outbox", []):
        if now - msg.get("ts", now) > OUTBOX_MAX_AGE:
            log.warning("annotmon: alert dropped after %d days: %.100s", OUTBOX_MAX_AGE // 86400, msg["text"])
            continue
        try:
            sent = senders[msg["to"]](msg["subject"], msg["text"])
        except Exception:
            log.exception("annotmon: send to %s failed", msg["to"])
            sent = False
        if not sent:
            keep.append(msg)
    state["outbox"] = keep


# --- loop ---

async def _net_ok() -> bool:
    from . import uptime
    return await uptime.check_network()


_inflight: dict = {}  # the probe thread of a check that passed its deadline


async def check_once(state: dict, now: float, probe_fn=probe,
                     net_ok: Callable[[], Awaitable[bool]] = _net_ok) -> list[tuple[str, dict]]:
    """One probe (in a thread, with the deadline) and one state step. No overlapping requests: while the
    probe of an earlier check still runs (e.g. a DNS hang), no new probe starts and the check fails."""
    old = _inflight.get("fut")
    if old is not None and not old.done():
        kind, detail = "timeout", "the earlier probe still runs"
    else:
        fut = _inflight["fut"] = asyncio.ensure_future(asyncio.to_thread(probe_fn))
        try:
            kind, detail = await asyncio.wait_for(asyncio.shield(fut), DEADLINE + 2)
        except asyncio.TimeoutError:
            kind, detail = "timeout", f"over {DEADLINE:g} s"
    if kind != OK and not await net_ok():
        kind, detail = UNKNOWN, f"internet of 28palomas down during a {KINDS.get(kind, kind)}"
    return step(state, now, kind, detail)


async def run(stop: asyncio.Event, append_event: Callable[..., dict] | None = None,
              probe_fn=probe, net_ok: Callable[[], Awaitable[bool]] = _net_ok,
              senders: dict | None = None, state_path: Path | None = None,
              interval: float | None = None) -> None:
    if not ENABLED:
        return
    interval = INTERVAL if interval is None else interval
    log.info("annotmon: checking %s every %ds", URL, interval)
    state = read_state(state_path)
    while not stop.is_set():
        t0 = time.monotonic()
        now = time.time()
        try:
            for event, fields in await check_once(state, now, probe_fn, net_ok):
                if append_event:
                    append_event(event, ts=now, **fields)
            await asyncio.to_thread(flush, state, now, senders)
        except Exception:
            log.exception("annotmon: check failed")
        write_state(state, state_path)
        try:  # one check at a time: the next one starts after this one ends
            await asyncio.wait_for(stop.wait(), max(min(1.0, interval), interval - (time.monotonic() - t0)))
        except asyncio.TimeoutError:
            pass
