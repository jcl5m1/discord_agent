"""Public check of the Video Annotation and Tutor Eval tools (work items 2572, 2621), part of the uptime
monitor.

The two tools run on gx10-645d behind a Cloudflare tunnel. When gx10 resets, users see Cloudflare
error 1033. This check runs on 28palomas-rtx3090, the one monitor of the public routes (agreed with
Arnab's devops-agent through beacon@gx10-645d). It never restarts anything.

Every ANNOT_INTERVAL seconds (default 60), one round: one probe of each tool (in parallel), each
with a total deadline of ANNOT_DEADLINE seconds (default 10), certificate verification, no redirects
and no cached reply.

Video Annotation:
1. GET / must give HTTP 200, text/html, the title "Video Annotator" and the React root `id="root"`.
2. GET /api/auth-config must give HTTP 200 and a JSON object with the key "google_enabled". This
   proves that the backend answers, not only a cached page.

Tutor Eval (no sign-in): GET / with "Accept: application/json" must give HTTP 401 with the text
"Sign in first" (live answer on 2026-12-29: {"detail":"Sign in first."}). A browser (Accept
text/html) gets a 302 to the sign-in page; the check does not accept a redirect. This proves only
that the tool answers, not that chat or saving works.

A login page, a redirect, a Cloudflare wait page, a Cloudflare error page (e.g. 530 / 1033), a 502
or another HTTP status, or a timeout is a failure. After a failure, the check tests the internet of
28palomas (the uptime targets). If the internet is down too, the result is "unknown" (a runner
problem), not a failure. An unknown result and a missed check do not count as a success.

Each tool has its own incident state. Two bad rounds in a row give one down alert. When the outage
reaches LONG_AFTER (10 min) from the first bad round, one second alert ("still down") follows, once
per incident. Two good rounds in a row after that give one recovery alert. Each incident has a
stable ID from the UTC time of its first failure (VA-YYYYMMDD-HHMMZ, TE-YYYYMMDD-HHMMZ), and each
alert gives its original UTC time, also when it is delivered late. No other repeat alerts while
down. An unknown state that lasts PAUSE_AFTER seconds gives one "checks paused" note, and one
"checks run again" note when it ends.

Combined alerts: all alerts of the same type (down, still down, up, paused, run again) that the
same round makes go out as one message that names both tools. So if both tools fail from the same
round, there is one down alert and one 10-minute alert for the two. If the two outages start in
different rounds, each tool gets its own alerts, and the alert of the second tool says that the
other tool is down too.

Alert text: a first line, then "What the check saw" (facts) and "Possible causes" (guesses), and
for an outage the note that gx10 may need a person.

Alert paths (the same two recipients for all alerts):
- Johnny: a Discord post in the last active channel (REST, as the watchdog posts). It does not use
  gx10.
- Arnab's devops-agent: a worklog message to agentmail-bridge@gx10-645d with the first line
  "mail:devops-agent <subject>". The worklog keeps the message until the bridge on gx10 reads it, so
  an alert sent while gx10 is down arrives when gx10 is back. The text names the tools only as
  "Video Annotation" and "Tutor Eval": no addresses, links or keys.
If a send fails, the alert stays in the outbox in the state file and the next check sends it again.

State (data/annotmon_state.json, version 2: {"version", "tools": {"va", "te"}, "outbox"}) keeps the
incidents across a restart, so a restart sends no alert. A version 1 file (one flat Video Annotation
state) is migrated on read: its state becomes "va", its outbox is kept, Tutor Eval starts as up, and
an open incident that is already 10 min old gets no late 10-minute alert.
Events in uptime.jsonl (with the field "tool": "va" or "te"): annot_down, annot_long, annot_up,
annot_paused, annot_resumed.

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
TE_URL = os.environ.get("TUTOR_EVAL_URL", "https://tutor-eval-internal.lgitech.net").rstrip("/")
INTERVAL = float(os.environ.get("ANNOT_INTERVAL", "60"))
DEADLINE = float(os.environ.get("ANNOT_DEADLINE", "10"))
DOWN_AFTER = 2
UP_AFTER = 2
LONG_AFTER = 600.0  # the second alert when an outage reaches this, from the first bad round
PAUSE_AFTER = 600.0  # an unknown state this long gives one "checks paused" note
OUTBOX_MAX_AGE = 7 * 86400
STATE_PATH: Path = config.DATA_DIR / "annotmon_state.json"
STATE_VERSION = 2
BRIDGE = os.environ.get("ANNOT_BRIDGE", "agentmail-bridge@gx10-645d")
MAILBOX = os.environ.get("ANNOT_MAILBOX", "devops-agent")

# key -> name in alerts, incident prefix, base URL (never in alert text)
TOOLS: dict[str, dict] = {
    "va": {"name": "Video Annotation", "prefix": "VA", "url": URL},
    "te": {"name": "Tutor Eval", "prefix": "TE", "url": TE_URL},
}
NAME = TOOLS["va"]["name"]

TITLE_MARK = "<title>Video Annotator</title>"
ROOT_MARK = 'id="root"'
API_PATH = "/api/auth-config"
API_KEY = "google_enabled"
TE_MARK = "sign in first"  # in the 401 answer of Tutor Eval without sign-in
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
    "no_content": "answer without the expected content",
    "api_error": "backend API without the expected answer",
}

# Possible causes for each failure type (guesses, not facts). Both tools run on gx10.
CAUSES = {
    "cloudflare_1033": "The Cloudflare tunnel on gx10 is not connected: gx10 reset, lost power or "
                       "network, or the tunnel service stopped.",
    "cloudflare_error": "The tunnel is connected, but the tool on gx10 does not answer: the tool "
                        "service stopped or crashed, or gx10 is overloaded.",
    "http_status": "The tunnel is connected, but the tool on gx10 does not answer correctly (e.g. 502: "
                   "the tool service stopped or crashed, or gx10 is overloaded).",
    "timeout": "gx10 is overloaded or hangs, the tool hangs, or the network path is slow.",
    "connect": "A DNS or Cloudflare problem, or the network of gx10 is down.",
    "tls": "A certificate or Cloudflare configuration problem.",
    "wait_page": "A change in the Cloudflare security settings.",
    "login_page": "A change in the Cloudflare Access or sign-in settings of the tool.",
    "redirect": "A change in the Cloudflare Access or sign-in settings of the tool.",
    "no_content": "A change or a fault in the tool, or a wrong service on the route.",
    "api_error": "The page loads, but the backend of the tool on gx10 does not answer correctly.",
}
COMMON_CAUSE = ("Both tools fail: a common cause on gx10 is likely (gx10 reset, lost power or network, "
                "or the Cloudflare tunnel stopped).")
PERSON = ("gx10 may need a person: if gx10 does not answer remotely, someone must check it on site "
          "(power, network, reset). Nothing restarts automatically.")


# --- probe ---

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # urllib then raises HTTPError with the 3xx code


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        _NoRedirect, urllib.request.HTTPSHandler(context=ssl.create_default_context()))


def _get(opener, url: str, deadline: float,
         accept: str = "text/html,application/json") -> tuple[int, dict, str]:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("deadline")
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT, "Cache-Control": "no-cache, no-store", "Pragma": "no-cache",
        "Accept": accept})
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


def _classify_error(status: int, headers: dict, body: str, good_status: int) -> tuple[str, str] | None:
    """The failure kinds that both tools share; None if the answer needs the tool's own test."""
    low = body.lower()
    if 300 <= status < 400:
        return "redirect", f"HTTP {status}"
    if "error code: 1033" in low or "error 1033" in low or ("1033" in low and "cloudflare" in low):
        return "cloudflare_1033", f"HTTP {status}"
    if "just a moment" in low or "cf-challenge" in low or "challenge-platform" in low:
        return "wait_page", f"HTTP {status}"
    if status != good_status:
        if "cloudflare" in low or (headers.get("server", "").lower() == "cloudflare" and status >= 520):
            return "cloudflare_error", f"HTTP {status}"
        return "http_status", f"HTTP {status}"
    return None


def classify_page(status: int, headers: dict, body: str) -> tuple[str, str]:
    """(kind, detail) of one Video Annotation answer for "/": kind OK or a key of KINDS."""
    bad = _classify_error(status, headers, body, 200)
    if bad:
        return bad
    if TITLE_MARK in body and ROOT_MARK in body:
        return OK, ""
    low = body.lower()
    if "login" in low or "sign in" in low or "password" in low:
        return "login_page", "HTTP 200"
    return "no_content", f"HTTP 200, {len(body)} bytes"


def classify_tutor(status: int, headers: dict, body: str) -> tuple[str, str]:
    """(kind, detail) of one Tutor Eval answer for "/" without sign-in: only 401 "Sign in first" is OK."""
    bad = _classify_error(status, headers, body, 401)
    if bad:
        return bad
    if TE_MARK in body.lower():
        return OK, ""
    return "no_content", f"HTTP 401 without the text 'Sign in first', {len(body)} bytes"


def _net_errors(fn, timeout: float) -> tuple[str, str]:
    try:
        return fn()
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


def probe(base: str = URL, timeout: float = DEADLINE, opener=None) -> tuple[str, str]:
    """One check of the Video Annotation route: (kind, detail). kind is OK or a key of KINDS."""
    opener = opener or _opener()
    deadline = time.monotonic() + timeout
    nonce = int(time.time())

    def run():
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
    return _net_errors(run, timeout)


def probe_tutor(base: str = TE_URL, timeout: float = DEADLINE, opener=None) -> tuple[str, str]:
    """One check of the Tutor Eval route: (kind, detail). JSON is asked for: a browser request
    (Accept text/html) gets a 302 to the sign-in page, a script gets the 401."""
    opener = opener or _opener()
    deadline = time.monotonic() + timeout
    return _net_errors(lambda: classify_tutor(*_get(
        opener, f"{base}/?annotmon={int(time.time())}", deadline, accept="application/json")), timeout)


PROBES: dict[str, Callable[[], tuple[str, str]]] = {"va": probe, "te": probe_tutor}


# --- state machine ---

def utc(ts: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(ts)) if ts else "unknown"


def duration(seconds: float) -> str:
    s = int(round(seconds))
    h, m = s // 3600, (s % 3600) // 60
    return f"{h} h {m} min" if h else f"{m} min {s % 60} s"


def _clean(detail: str) -> str:
    """No addresses or links in alert text (agent-mail rule)."""
    for tool in TOOLS.values():
        host = tool["url"].split("://", 1)[-1].split("/", 1)[0]
        detail = detail.replace(tool["url"], "the tool").replace(host, "the tool host")
    return detail


def new_tool_state() -> dict:
    return {"status": "up", "fails": 0, "goods": 0, "first_fail": None, "down_since": None,
            "last_success": None, "last_check": None, "kind": None, "detail": "", "incident": None,
            "long_sent": False, "unknown_since": None, "paused_sent": False}


def new_state() -> dict:
    return {"version": STATE_VERSION, "tools": {k: new_tool_state() for k in TOOLS}, "outbox": []}


def _kind(ts: dict) -> str:
    return KINDS.get(ts.get("kind"), ts.get("kind") or "unknown")


def _saw_down(key: str, ts: dict, now: float) -> str:
    why = f" ({ts['detail']})" if ts.get("detail") else ""
    return (f"{TOOLS[key]['name']} (incident {ts['incident']}): {ts['fails']} bad rounds in a row from "
            f"28palomas. Last failure type: {_kind(ts)}{why}. First failure: {utc(ts['first_fail'])} "
            f"({duration(now - ts['first_fail'])} ago). Last success: {utc(ts.get('last_success'))}.")


def step_tool(key: str, ts: dict, now: float, kind: str, detail: str = "") -> list[dict]:
    """Apply one check result to the state of one tool. Returns the alerts of this round as dicts
    {"type", "tool", "incident", "kind", "saw"}; the caller combines and queues them."""
    out: list[dict] = []
    name = TOOLS[key]["name"]

    def alert(typ: str, saw: str) -> None:
        out.append({"type": typ, "tool": key, "incident": ts.get("incident"), "kind": ts.get("kind"),
                    "saw": saw})

    ts["last_check"] = now
    if kind == UNKNOWN:
        ts["unknown_since"] = ts.get("unknown_since") or now
        if not ts.get("paused_sent") and now - ts["unknown_since"] >= PAUSE_AFTER:
            ts["paused_sent"] = True
            alert("paused", f"{name}: the internet connection of the check machine fails "
                            f"({detail or 'runner problem'}). Unknown since: {utc(ts['unknown_since'])}. "
                            f"Last success: {utc(ts.get('last_success'))}.")
        return out
    if ts.get("paused_sent"):
        alert("resumed", f"{name}: the check was paused from {utc(ts['unknown_since'])} to {utc(now)} "
                         f"({duration(now - ts['unknown_since'])}).")
    ts["unknown_since"], ts["paused_sent"] = None, False

    if kind == OK:
        ts["last_success"] = now
        ts["fails"] = 0
        ts["goods"] = ts.get("goods", 0) + 1
        if ts["status"] == "down" and ts["goods"] >= UP_AFTER:
            since = ts.get("down_since") or now
            alert("up", f"{name} (incident {ts['incident']}): {UP_AFTER} good rounds in a row from "
                        f"28palomas. Down from {utc(since)} to {utc(now)} ({duration(now - since)}). "
                        f"Last failure type: {_kind(ts)}.")
            ts["status"], ts["down_since"] = "up", None
        if ts["status"] == "up":
            ts["first_fail"] = None
        return out

    ts["goods"] = 0
    ts["fails"] = ts.get("fails", 0) + 1
    ts["first_fail"] = ts.get("first_fail") or now
    ts["kind"], ts["detail"] = kind, _clean(detail)
    if ts["status"] == "up" and ts["fails"] >= DOWN_AFTER:
        ts["incident"] = time.strftime(f"{TOOLS[key]['prefix']}-%Y%m%d-%H%MZ", time.gmtime(ts["first_fail"]))
        ts["status"], ts["down_since"] = "down", ts["first_fail"]
        # Unknown rounds can delay the down alert: if it comes after LONG_AFTER, it is the only one.
        ts["long_sent"] = now - ts["first_fail"] >= LONG_AFTER
        alert("down", _saw_down(key, ts, now))
    if (ts["status"] == "down" and not ts.get("long_sent")
            and now - (ts.get("down_since") or now) >= LONG_AFTER):
        ts["long_sent"] = True
        alert("long", _saw_down(key, ts, now))
    return out


_EVENTS = {"down": "annot_down", "long": "annot_long", "up": "annot_up",
           "paused": "annot_paused", "resumed": "annot_resumed"}


def _render(state: dict, typ: str, group: list[dict]) -> tuple[str, str]:
    """(subject, text) of one alert for one or more tools."""
    names = " and ".join(TOOLS[a["tool"]]["name"] for a in group)
    ids = ", ".join(a["incident"] for a in group if a.get("incident"))
    inc = f" (incident{'s' if len(group) > 1 else ''} {ids})" if ids else ""
    verb = "are" if len(group) > 1 else "is"
    saw = [a["saw"] for a in group]
    causes: list[str] = []
    if typ in ("down", "long"):
        mine = {a["tool"] for a in group}
        for key, ts in state["tools"].items():  # an outage of the other tool that began earlier
            if key not in mine and ts.get("status") == "down":
                saw.append(f"{TOOLS[key]['name']} is also down (incident {ts.get('incident')}, since "
                           f"{utc(ts.get('down_since'))}).")
        both = len(saw) > 1
        if both:
            causes.append(COMMON_CAUSE)
        for kind in dict.fromkeys(a["kind"] for a in group):
            causes.append(CAUSES.get(kind, "A fault in the tool or on gx10."))
    elif typ == "paused":
        causes.append("The internet connection of 28palomas (the check machine). This is not a tool outage.")
    first = {
        "down": (f"{names} down{inc}", f"{names} {verb} DOWN{inc}."),
        "long": (f"{names} still down after 10 min{inc}",
                 f"{names} {verb} still DOWN after {int(LONG_AFTER // 60)} min{inc}. "
                 f"This is the last alert before the recovery alert."),
        "up": (f"{names} up again{inc}", f"{names} {verb} UP again{inc}."),
        "paused": (f"{names} checks paused", f"{names}: the public check on 28palomas is paused."),
        "resumed": (f"{names} checks run again", f"{names}: the public check on 28palomas runs again."),
    }[typ]
    lines = [first[1], "What the check saw:"] + [f"- {s}" for s in saw]
    if causes:
        lines += ["Possible causes:"] + [f"- {c}" for c in causes]
    if typ in ("down", "long"):
        lines.append(PERSON)
    if typ == "down":
        lines.append("A second alert follows if the outage reaches 10 min, and one recovery alert "
                     f"when {'the tools are' if len(group) > 1 else 'the tool is'} stable again.")
    return first[0], "\n".join(lines)


def _queue(state: dict, now: float, subject: str, text: str) -> None:
    """Queue one alert for Johnny and one for the devops-agent."""
    text += f"\nAlert time: {utc(now)}."
    for to in ("johnny", "devops"):  # each path is sent and retried on its own
        state["outbox"].append({"to": to, "subject": subject, "text": text, "ts": now})


def step(state: dict, now: float, results: dict[str, tuple[str, str]]) -> list[tuple[str, dict]]:
    """Apply one round (tool key -> (kind, detail)) to the state. Alerts of the same type in this
    round go out as one message. Puts alerts in state["outbox"]; returns uptime events."""
    group: dict[str, list[dict]] = {}
    for key in TOOLS:
        if key in results:
            kind, detail = results[key]
            for a in step_tool(key, state["tools"][key], now, kind, detail):
                group.setdefault(a["type"], []).append(a)
    events = []
    for typ, alerts in group.items():
        _queue(state, now, *_render(state, typ, alerts))
        events += [(_EVENTS[typ], {"tool": a["tool"], "incident": a["incident"], "kind": a["kind"]})
                   for a in alerts]
    return events


# --- storage and delivery ---

def migrate(raw: dict, now: float | None = None) -> dict:
    """A state of any version -> version 2. Version 1 was one flat Video Annotation state."""
    now = time.time() if now is None else now
    state = new_state()
    if "tools" not in raw and "status" in raw:
        va = {k: v for k, v in raw.items() if k != "outbox"}
        # An open incident that is already LONG_AFTER old had its alert by the old rules: no late
        # 10-minute alert at deploy.
        va.setdefault("long_sent", va.get("status") == "down"
                      and now - (va.get("down_since") or now) >= LONG_AFTER)
        raw = {"tools": {"va": va}, "outbox": raw.get("outbox", [])}
    for key in TOOLS:
        state["tools"][key].update((raw.get("tools") or {}).get(key) or {})
    state["outbox"] = list(raw.get("outbox") or [])
    return state


def read_state(path: Path | None = None) -> dict:
    try:
        raw = json.loads((path or STATE_PATH).read_text())
    except (OSError, ValueError):
        return new_state()
    return migrate(raw) if isinstance(raw, dict) else new_state()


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


_inflight: dict = {}  # tool key -> the probe thread of a check that passed its deadline


async def _probe_one(key: str, probe_fn) -> tuple[str, str]:
    """One probe (in a thread, with the deadline). No overlapping requests: while the probe of an
    earlier check still runs (e.g. a DNS hang), no new probe starts and the check fails."""
    old = _inflight.get(key)
    if old is not None and not old.done():
        return "timeout", "the earlier probe still runs"
    fut = _inflight[key] = asyncio.ensure_future(asyncio.to_thread(probe_fn))
    try:
        return await asyncio.wait_for(asyncio.shield(fut), DEADLINE + 2)
    except asyncio.TimeoutError:
        return "timeout", f"over {DEADLINE:g} s"


async def check_once(state: dict, now: float, probes: dict | None = None,
                     net_ok: Callable[[], Awaitable[bool]] = _net_ok) -> list[tuple[str, dict]]:
    """One round: a probe of each tool in parallel, one internet test if one failed, one state step."""
    probes = probes or PROBES
    keys = [k for k in TOOLS if k in probes]
    got = await asyncio.gather(*(_probe_one(k, probes[k]) for k in keys))
    results = dict(zip(keys, got))
    if any(kind != OK for kind, _ in got) and not await net_ok():
        results = {k: (OK, "") if kind == OK else
                   (UNKNOWN, f"internet of 28palomas down during a {KINDS.get(kind, kind)}")
                   for k, (kind, _) in results.items()}
    return step(state, now, results)


async def run(stop: asyncio.Event, append_event: Callable[..., dict] | None = None,
              probes: dict | None = None, net_ok: Callable[[], Awaitable[bool]] = _net_ok,
              senders: dict | None = None, state_path: Path | None = None,
              interval: float | None = None) -> None:
    if not ENABLED:
        return
    interval = INTERVAL if interval is None else interval
    log.info("annotmon: checking %s every %ds", ", ".join(t["name"] for t in TOOLS.values()), interval)
    state = read_state(state_path)
    while not stop.is_set():
        t0 = time.monotonic()
        now = time.time()
        try:
            for event, fields in await check_once(state, now, probes, net_ok):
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
