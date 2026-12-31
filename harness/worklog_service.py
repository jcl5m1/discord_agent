"""The worklog's Discord transport and the harness's part in it.

- #worklog channel: every change is one message there (worklog.encode). Each
  bot keeps the events in data/worklog.db and rebuilds the state by applying
  them in message-id order, which is the same on every machine. An event that
  arrives out of order (an earlier id after a later one) triggers a full replay.
- Local API: agents' `wl` command (bin/wl) posts its arguments to this bot on
  127.0.0.1, with a token from data/worklog_token, so agents never hold the bot
  token. Changes are posted to #worklog. An event whose outcome can depend on a
  competing event from another machine (SETTLE_OPS: claim, add, lease, ...) is
  confirmed when this bot hears its own message on the gateway plus ECHO_MARGIN
  (at most SETTLE seconds), so a competing earlier event has time to arrive first.
  Other events (note, send, check-in, ...) are confirmed when this bot has applied
  them; a check in the background tells the agent if one is refused later (#2706).
- Harness duties, for the workers this bot runs: register them, deliver messages
  sent to them (into the running turn, or as a new turn), remind them to check in,
  release a claim that has gone CHECKIN_EVERY without a check-in, and put open work
  in an idle agent's topics its way: offered (the agent may take it or pass), or,
  with WORKLOG_DISPATCH, dispatched (claimed for the agent and started as a turn).
  A claim stays assigned while its provider process is active, so release never
  implies process exit.
- Dashboard: the same local API serves a token-protected web view of every
  project. Replies use task-linked mail to notify the assigned agent. Check-ins
  stay in the worklog instead of reposting to agent chat.
- Quiet channels: with WORKLOG_CHANNEL_ECHO off (the default), worklog traffic
  (mail, offers, dispatches, reminders, released claims) reaches the agents as
  turn input only; the agents' channels show only a work item blocked on the user.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import socket
import sqlite3
import time
from pathlib import Path
from collections import deque
from typing import Awaitable, Callable

import discord
from aiohttp import web

from . import config, coordinator, feed, files, idlemon, linkjobs, progress, tokenuse, worklog_dashboard
from .access_log import RedactingAccessLogger
from .worklog import (CANON, CHECKIN_EVERY, DISPATCHED_TEXT, HEARTBEAT_TEXT, PERSON_RE, TEXT_MAX, CommandError,
                      Worklog, decode, encode, fmt_time, harness_release, is_activity, machine_key, no_progress,
                      prio_name, run_command, split_event, topic_keys, topic_matches)

log = logging.getLogger("discord_agent.worklog")

# The worker name for actions the user takes in the dashboard (replies and drops).
DASHBOARD_WORKER = "human:dashboard"

UPDATE_CATCH_UP = 6 * 3600  # a machine that was offline still runs an `/update all` this recent
EVENTS_PING = 25  # seconds between keep-alive lines on the dashboard's live-update stream
EVENTS_GATHER = 0.3  # wait this long after a change, so a burst of events sends one notice
SETTLE = 2.5  # at most this many seconds after posting before a change is confirmed
# The events whose outcome an earlier event from another machine can change (#2706): a claim, a task number, a lease,
# a status change. They wait for this bot's own message on the gateway (the earlier events of the channel arrived
# before it), plus ECHO_MARGIN, at most SETTLE. Other events (note, send, check-in, ...) do not wait: the caller gets
# the outcome when this bot has applied the event (before: 2.5 s per `wl note`, now about the Discord post time).
SETTLE_OPS = frozenset({"add", "claim", "release", "done", "block", "drop", "reopen", "lease", "unlease", "update"})
ECHO_MARGIN = 0.25  # seconds after this bot hears its own message before a SETTLE_OPS event is confirmed
HEARD_KEEP = 1000  # gateway message ids kept, to see if a posted message was heard before its post returned
REMIND_AT = CHECKIN_EVERY - 5 * 60  # remind this long after the last check-in
# A resync (after a reconnect, a sleep, or a failed DB write) reads again this much of #worklog before the newest
# event it has, and adds the events it lacks (#1340: a gap after the newest event was never filled).
RESYNC_WINDOW = 24 * 3600
SLEEP_GAP = 300  # seconds between two duty-loop turns (60 s apart) that mean the machine slept: resync first
WAKE_LIMIT = 12  # deliveries that start a turn, per worker per hour
# A message about a priority-1 work item is never left in the inbox by WAKE_LIMIT (placeframe #1114: the
# "Work item #N (p1) is yours" messages of two web issue reports came when the main agent had used its 12
# deliveries; they stayed in its inbox and nobody started work for about an hour). It still counts.
URGENT_PRIO = 1
# A message that WAKE_LIMIT left in the inbox is kept in a list (meta "wake_held", so a restart keeps it). When the
# limit lets the agent wake again, the duty loop gives it all of them in one delivery (#2637: on 12-30 six agent-mail
# messages to ci-remotesupportlivekit stayed unread for 35 minutes; nothing told the agent, and its own
# `wl inbox | tail -5` then marked them read). A message the agent already read is not given again.
HELD_TEXT_MAX = 60_000  # characters of held messages in one delivery; for more, the agent runs `wl inbox`
OFFER_AFTER = 10 * 60  # an agent idle this long with no claim is offered the best open task
OFFER_WAIT = 30 * 60  # a task offered to one agent isn't offered to another for this long
OFFER_GAP = 60 * 60  # at most one offer per agent per this long
OFFER_NEW_AFTER = 120  # a task is offered only this long after it was added (time to add its dependencies)
DISPATCH_NOTE = "[dispatched]"  # note a dispatch puts on the item: how in-flight dispatches are counted


@web.middleware
async def _json_errors(request: web.Request, handler):
    """An error in a POST handler answers JSON, so the dashboard can show it."""
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 - the page must get an answer it can read
        if request.method != "POST":
            raise
        log.exception("worklog: %s %s failed", request.method, request.path)
        return web.json_response({"ok": False, "text": f"the worklog failed: {e}"}, status=500)


class WorklogService:
    def __init__(
        self,
        client: discord.Client,
        deliver: Callable[[str, str, str], Awaitable[None]],
        notify: Callable[[str, str], Awaitable[None]],
        idle_for: Callable[[str], float | None] | None = None,
        active: Callable[[str], bool] | None = None,
        on_update: Callable[[int, dict], Awaitable[None]] | None = None,
        activity: Callable[[str], str | None] | None = None,
        usage: Callable[[], dict] | None = None,
        agents: Callable[[], list] | None = None,
        report: Callable[[str], Awaitable[None]] | None = None,
        hold_work: Callable[[], bool] | None = None,
        on_update_cancel: Callable[[str], Awaitable[str]] | None = None,
        on_focus: Callable[[dict], Awaitable[None]] | None = None,
        on_interrupt: Callable[[str, str], str] | None = None,
        hub_worker: str = "",
        on_hub_message: Callable[[str, str, int | None], Awaitable[None]] | None = None,
        on_done: Callable[[dict], None] | None = None,
    ):
        """deliver(worker, sender, text) hands a message to that worker's agent;
        notify(worker, text) posts a line in that worker's Discord channel;
        idle_for(worker) is how long that worker's agent has been idle, in seconds
        (None: busy, stopped, or not one to offer work to). active(worker) is true
        while its provider process still exists. on_update(request id, request) runs
        this machine's part of an `/update all` request. usage() supplies the
        dashboard's "Models & usage" data. agents() gives the coordinator's view of this
        bot's agents (coordinator.AgentStatus); without it, idle_for() is used. report(text)
        tells the health agent about work items the assignment rule could not place.
        hold_work() is true while a harness update is pending (update_queue): no dispatches
        and no offers then; check-in reminders and releases go on. on_update_cancel(who)
        drops this machine's queued update (`wl update --cancel`) and returns the answer.
        on_focus(event) runs for each new "focus" event (harness/focus.py); on_interrupt(agent,
        who) stops that agent's running turn (`wl interrupt`, the dashboard) and returns the answer.
        on_hub_message(sender, text, task) gets each message to hub_worker (the WhatsApp hub, #1588)
        instead of an agent. on_done(event) runs for each new "done" event of one of this bot's agents
        (harness/sharedff.py fast-forwards the shared checkouts then)."""
        self.on_done = on_done
        self.hub_worker = hub_worker
        self.on_hub_message = on_hub_message
        self.on_focus = on_focus
        self.on_interrupt = on_interrupt
        self.hold_work = hold_work
        self.on_update_cancel = on_update_cancel
        self.agents = agents
        self.report = report
        self.reporter = coordinator.Reporter()
        self.blocks: dict[str, str] = {}  # worker -> why the last plan gave it no work
        self.on_update = on_update
        self.activity = activity  # activity(worker): its active turn, for `wl status`
        self.usage = usage
        self.idle_for = idle_for
        self.active = active
        self._offers: dict[int, tuple[str, float]] = {}  # task -> (worker, when) it was last offered
        self._offered: dict[str, float] = {}  # worker -> when it was last offered a task
        self.client = client
        self.deliver = deliver
        self.notify = notify
        self.machine = socket.gethostname().split(".")[0]
        self.state = Worklog()
        self.channel: discord.TextChannel | None = None
        self.ready = asyncio.Event()
        self.live_from = 0  # side effects only for events newer than the startup sync
        self._refetch = False  # an event could not be stored: the duty loop resyncs (#1340)
        # When this harness process started. A claim or check-in after this time comes from a process that runs
        # now: the restart did not stop it (#849).
        self.started_at = time.time()
        self._db = self._open_db()
        self._post_lock = asyncio.Lock()
        self._wakes: dict[str, deque] = {}
        self._reminded: set[tuple[int, float]] = set()
        self._active_overdue: set[tuple[int, float]] = set()
        self._stall_prompted: dict[tuple[int, str, int], float] = {}  # (task, owner, progress since) -> prompt time
        self._lease_told: set[tuple[str, float]] = set()  # (resource, yield request time): requester told at the grace end
        self.token = self._load_token()
        # The wl-only token of the non-raw user's sessions (#1431): made at first use (env_for nonraw=True).
        self._nonraw_path = config.DATA_DIR / "worklog_token_nonraw"
        self._nonraw_token: str | None = self._nonraw_path.read_text().strip() if self._nonraw_path.exists() else None
        self._version = 0  # counts state changes, for the dashboard's live updates
        self._changed = asyncio.Event()
        self._heard: set[int] = set()  # ids of #worklog messages heard on the gateway (the last HEARD_KEEP)
        self._heard_order: deque = deque()
        self._heard_event = asyncio.Event()
        self._confirms: set[asyncio.Task] = set()  # background checks of events that did not wait (#2706)
        self.url = f"http://127.0.0.1:{config.WORKLOG_PORT}"

    # ------------------------------------------------------------- storage
    def _open_db(self) -> sqlite3.Connection:
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(config.DATA_DIR / "worklog.db")
        db.executescript("""
            create table if not exists events(id integer primary key, json text not null);
            create table if not exists reads(worker text, msg integer, primary key(worker, msg));
            create table if not exists meta(key text primary key, value text not null);
            create table if not exists dispatches(
                task integer primary key, worker text not null, at real not null,
                attempts integer not null);
        """)
        return db

    def _load_token(self, path: Path | None = None) -> str:
        path = path or config.DATA_DIR / "worklog_token"
        if path.exists():
            return path.read_text().strip()
        token = secrets.token_urlsafe(24)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(token)
        os.chmod(path, 0o600)
        return token

    @property
    def nonraw_token(self) -> str:
        """The token of the non-raw user's sessions (#1431): it works for POST /wl only, never for the
        dashboard routes (they can serve files of this user, e.g. images)."""
        if self._nonraw_token is None:
            self._nonraw_token = self._load_token(self._nonraw_path)
        return self._nonraw_token

    def _rebuild(self) -> None:
        state = Worklog()
        for eid, payload in self._db.execute("select id, json from events order by id"):
            state.apply(eid, json.loads(payload))
        self.state = state
        self._mark_changed()

    def _mark_changed(self) -> None:
        """Wake the dashboards' live-update streams."""
        self._version += 1
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()
        self.sync_lease_flags()

    def sync_lease_flags(self, now: float | None = None) -> None:
        """Keep a flag file <WORKLOG_LEASE_FLAG_DIR>/<resource> while that lease's holder is asked to yield."""
        now = time.time() if now is None else now
        d = config.WORKLOG_LEASE_FLAG_DIR
        try:
            names = set(self.state.leases) | ({f.name for f in d.iterdir()} if d.is_dir() else set())
            for res in names:
                if not res or "/" in res or res.startswith("."):
                    continue
                f = d / res
                wait = self.state.yield_requested(res, now)
                if wait is None:
                    f.unlink(missing_ok=True)
                    continue
                held = self.state.leases[res]
                body = json.dumps({"resource": res, "holder": held.owner, "by": wait.by, "prio": prio_name(wait.prio),
                                   "why": wait.why, "requested": wait.at, "lease_ends": held.expires}) + "\n"
                if not f.is_file() or f.read_text() != body:
                    d.mkdir(parents=True, exist_ok=True)
                    tmp = d / f".{res}.tmp"
                    tmp.write_text(body)
                    tmp.replace(f)
        except OSError as e:
            log.warning("worklog: lease flag files in %s: %s", d, e)

    def reads(self, worker: str) -> set[int]:
        return {r[0] for r in self._db.execute("select msg from reads where worker=?", (worker,))}

    def mark_read(self, worker: str, ids: list[int]) -> None:
        self._db.executemany("insert or ignore into reads values(?, ?)", [(worker, i) for i in ids])
        self._db.commit()

    # ------------------------------------------------------------- startup
    async def start(self, guild: discord.Guild) -> None:
        self.channel = await self._find_channel(guild)
        await self.lock(guild)
        self._rebuild()
        # With a new canon (#1340) read all of #worklog once: add every event this machine lacks. Else read
        # from RESYNC_WINDOW before the newest event, for gaps a crash or a failed write left.
        canon_done = self._meta("canon") == str(CANON.version)
        after = self._window_start() if canon_done else 0
        async for msg in self.channel.history(
            limit=None, after=discord.Object(id=after) if after else None, oldest_first=True
        ):
            self._store(msg, commit=False)
        self._db.commit()
        if not canon_done:
            self._set_meta("canon", str(CANON.version))
            log.info("worklog: read all of #%s for canon %d", self.channel.name, CANON.version)
        self._rebuild()
        self.live_from = self.state.last_id
        self.ready.set()
        log.info("worklog ready in #%s: %d events, %d tasks, %d workers",
                 self.channel.name, len(self.state.history), len(self.state.tasks),
                 len(self.state.workers))
        asyncio.get_running_loop().create_task(self._duty_loop())
        asyncio.get_running_loop().create_task(self._after_restart())
        for req in self.missed_updates():
            self._start_update(req)
        await self._serve()

    async def _find_channel(self, guild: discord.Guild) -> discord.TextChannel:
        # Two bots may create it at once: everyone uses the oldest one.
        found = sorted((c for c in guild.text_channels if c.name == config.WORKLOG_CHANNEL),
                       key=lambda c: c.id)
        if found:
            return found[0]
        log.info("creating #%s", config.WORKLOG_CHANNEL)
        await guild.create_text_channel(
            config.WORKLOG_CHANNEL,
            topic="Shared worklog for the agents on every machine. Written by the harness bots; "
                  "use `wl` (agents) or /worklog to read it.",
        )
        await asyncio.sleep(2)
        return sorted((c for c in guild.text_channels if c.name == config.WORKLOG_CHANNEL),
                      key=lambda c: c.id)[0]

    async def lock(self, guild: discord.Guild) -> None:
        """Hide #worklog from people (it's for the bots) and keep it open to every bot.

        Every harness bot does this at startup, and again when a bot joins (its
        role is created), so each bot's own role is always allowed in. The
        server owner and administrators still see it: Discord shows them every
        channel, so they mute it instead.
        """
        channel = self.channel
        if not hasattr(channel, "overwrites"):  # a test stand-in
            return
        hidden = discord.PermissionOverwrite(view_channel=False)
        bots = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                           read_message_history=True)
        current = channel.overwrites
        # Let every bot in first, and hide it from @everyone only if that all
        # worked: hiding first would shut out a bot (this one included) whose
        # role isn't allowed yet.
        try:
            for role in guild.roles:
                if role.is_bot_managed() and current.get(role) != bots:
                    await channel.set_permissions(role, overwrite=bots)
            if current.get(guild.default_role) != hidden:
                await channel.set_permissions(guild.default_role, overwrite=hidden)
        except discord.HTTPException as e:
            log.warning("left #%s visible: couldn't set its permissions (the bot needs "
                        "Manage Roles): %s", channel.name, e)

    def _meta(self, key: str) -> str | None:
        row = self._db.execute("select value from meta where key=?", (key,)).fetchone()
        return row[0] if row else None

    def _set_meta(self, key: str, value: str) -> None:
        self._db.execute("insert or replace into meta values(?, ?)", (key, value))
        self._db.commit()

    def _window_start(self) -> int:
        """The id to read #worklog after in a resync: RESYNC_WINDOW before the newest event (0: all)."""
        if not self.state.last_id:
            return 0
        return max(0, self.state.last_id - (int(RESYNC_WINDOW * 1000) << 22))

    async def resync(self) -> None:
        """Pick up events posted while this bot was disconnected, and events it missed before its newest one
        (#1340: a failed DB write or a lost gateway event left a gap that a read "after the newest event" never
        filled). It reads RESYNC_WINDOW back and adds each event it lacks, by message id. While it runs, the view
        is stale: the harness releases nothing (#1115: a bot that woke from sleep released 16 claims from a
        30-hour-old view)."""
        if not self.ready.is_set() or self.channel is None:
            return
        self.syncing = True
        self._refetch = False
        late = False  # events older than the newest one were added: replay once
        try:
            newest = self.state.last_id
            async for msg in self.channel.history(
                limit=None, after=discord.Object(id=self._window_start()), oldest_first=True
            ):
                if msg.id in self.state.results:
                    continue
                if msg.id < newest:
                    try:
                        late = self._store(msg) is not None or late
                    except sqlite3.Error as e:
                        self._write_failed(msg, e)
                    continue
                if late:
                    await self._replay_late()
                    late = False
                await self.ingest(msg)
            if late:
                await self._replay_late()
        finally:
            self.syncing = False

    async def _replay_late(self) -> None:
        """Replay all events after late ones were stored; deliver the messages the replay made."""
        before = {m.id for m in self.state.messages}
        n = len(self.state.results)
        self._rebuild()
        log.warning("worklog: resync added %d missed event(s)", max(0, len(self.state.results) - n))
        new = [m for m in self.state.messages if m.id > self.live_from and m.id not in before]
        if new:
            await self._side_effects({}, new)

    def _write_failed(self, msg, e: Exception) -> None:
        """The event could not be stored (#1340: disk full). It stays unseen: the next resync reads it again."""
        log.error("worklog: could not store event %s (%s); it is read again at the next resync", msg.id, e)
        self._refetch = True

    def view_stale(self, now: float | None = None) -> bool:
        """This bot's worklog view may miss events: a resync runs, or the machine slept (the duty loop saw a time jump)
        and the resync after it has not finished. Duties that release claims wait then."""
        return bool(getattr(self, "syncing", False))

    def _store(self, msg: discord.Message, commit: bool = True) -> dict | None:
        if not msg.author.bot:
            return None
        ev = decode(msg.content)
        if ev is None:
            return None
        ev.setdefault("via", msg.author.id)  # which bot posted it
        self._db.execute("insert or ignore into events values(?, ?)", (msg.id, json.dumps(ev)))
        if commit:
            self._db.commit()
        return ev

    # ------------------------------------------------------------- events
    def _hear(self, msg_id: int) -> None:
        """A #worklog message came on the gateway (or a history read): post() waits for its own (#2706)."""
        if msg_id in self._heard:
            return
        self._heard.add(msg_id)
        self._heard_order.append(msg_id)
        while len(self._heard_order) > HEARD_KEEP:
            self._heard.discard(self._heard_order.popleft())
        heard, self._heard_event = self._heard_event, asyncio.Event()
        heard.set()

    async def _settle(self, msg_id: int, limit: float) -> None:
        """Wait until this bot heard message msg_id on the gateway, plus ECHO_MARGIN; at most `limit` seconds. The
        gateway gives a channel's messages in order: a competing earlier event arrived before this one."""
        loop = asyncio.get_running_loop()
        end = loop.time() + limit
        while msg_id not in self._heard:
            left = end - loop.time()
            if left <= 0:
                return
            try:
                await asyncio.wait_for(self._heard_event.wait(), left)
            except asyncio.TimeoutError:
                return
        await asyncio.sleep(max(0.0, min(ECHO_MARGIN, end - loop.time())))

    async def ingest(self, msg: discord.Message, gateway: bool = True) -> None:
        """A message in #worklog, from the gateway or our own post (gateway=False)."""
        if gateway:
            self._hear(msg.id)
        if not self.ready.is_set() or msg.id in self.state.results:
            return
        try:
            ev = self._store(msg)
        except sqlite3.Error as e:
            self._write_failed(msg, e)
            return
        if ev is None:
            return
        if msg.id < self.state.last_id:  # arrived out of order: replay everything
            before = {m.id for m in self.state.messages}
            self._rebuild()
            if self.state.results.get(msg.id, (False,))[0]:
                self._dispatch_event(ev)
            # Deliver messages the replay made (a long message whose last part came late).
            new = [m for m in self.state.messages if m.id > self.live_from and m.id not in before]
            if new:
                await self._side_effects(ev, new)
            return
        before = len(self.state.messages)
        ok, _ = self.state.apply(msg.id, ev)
        self._mark_changed()
        if ok:
            self._dispatch_event(ev)
        if not ok and msg.id > self.live_from and len(self.state.messages) > before:
            # A refused event can still send mail: a lease request that asks the holder to yield.
            await self._side_effects(ev, self.state.messages[before:])
        if ok and msg.id > self.live_from:
            await self._side_effects(ev, self.state.messages[before:])
            if ev.get("op") == "update":
                self._start_update(msg.id)
            if ev.get("op") == "focus" and self.on_focus is not None:
                asyncio.get_running_loop().create_task(self.on_focus(ev))
            if ev.get("op") == "done" and self.on_done is not None \
                    and str(ev.get("by", "")).split("/")[0] in self.my_workers():
                try:
                    self.on_done(ev)
                except Exception:
                    log.exception("worklog: on_done failed")

    # ------------------------------------------------------------- /update all
    def _start_update(self, req: int) -> None:
        if self.on_update is not None and req in self.state.updates:
            asyncio.get_running_loop().create_task(self.on_update(req, self.state.updates[req]))

    def missed_updates(self, now: float | None = None) -> list[int]:
        """Recent `/update all` requests this machine has not answered (it was offline)."""
        now = time.time() if now is None else now
        return [req for req, u in self.state.updates.items()
                if now - u["at"] < UPDATE_CATCH_UP and self.machine not in u["results"]]

    def bot_machines(self, now: float | None = None) -> set[str]:
        """Machines with a harness bot seen recently: the ones an update should reach."""
        return self.state.bot_machines(time.time() if now is None else now)

    async def report_update(self, req: int, ok: bool, text: str, old: str = "", new: str = "") -> None:
        await self.post({
            "op": "updated", "by": f"harness@{self.machine}", "req": req, "machine": self.machine,
            "ok": ok, "text": text, "old": old, "new": new,
        }, settle=0)

    async def post(self, ev: dict, settle: float | None = None) -> tuple[bool, str]:
        """Post an event and report its outcome. With settle=None, a SETTLE_OPS event waits until this bot hears it
        on the gateway plus ECHO_MARGIN (at most SETTLE seconds); another event gives the outcome when this bot has
        applied it, and a background check tells its sender if it is refused later (#2706). A number: wait that
        many seconds. SETTLE is read at call time, not bound as a default, so a test can patch it (#1557)."""
        assert self.channel is not None
        if CANON.version:  # the canon rules (renumbering) do not apply to this event (#1340)
            ev = dict(ev, canon=CANON.version)
        t0 = time.monotonic()
        sent = []
        try:
            async with self._post_lock:  # a long event's parts go out together, in order
                for part, line in split_event(ev):
                    sent.append((await self.channel.send(encode(part, line)), part, line))
        except discord.HTTPException as e:
            # Parts sent before this are not used: no event follows them.
            log.warning("worklog: Discord refused a %s event: %s", ev.get("op"), e)
            return False, f"Discord refused the event: {e}"
        t1 = time.monotonic()
        for msg, _, _ in sent:
            await self.ingest(msg, gateway=False)
        t2 = time.monotonic()
        msg, last, line = sent[-1]
        wait = settle is not None or ev.get("op") in SETTLE_OPS
        if settle is not None:
            await asyncio.sleep(settle)
        elif wait:
            await self._settle(msg.id, SETTLE)
        t3 = time.monotonic()
        (log.info if t3 - t0 > 1.0 else log.debug)(
            "worklog: %s event in %.0f ms (Discord post %.0f, apply %.0f, settle %.0f)", ev.get("op"),
            (t3 - t0) * 1000, (t1 - t0) * 1000, (t2 - t1) * 1000, (t3 - t2) * 1000)
        if msg.id not in self.state.results and self._refetch:
            # Posted, but this bot could not store it: it applies at the next resync. Not "refused": a retry
            # would add it twice (#1340: 3 work items were added twice so).
            return False, ("posted, but this bot could not save it (DB write failed); it applies at the next "
                           "resync. Do not post it again.")
        ok, text = self.state.results.get(msg.id, (False, "not applied"))
        if not ok:
            await self._mark_refused(msg, last, line, text)
        elif not wait:
            task = asyncio.get_running_loop().create_task(self._confirm_late(ev, msg, last, line))
            self._confirms.add(task)
            task.add_done_callback(self._confirms.discard)
        return ok, text

    async def _mark_refused(self, msg, last: dict, line: str, text: str) -> None:
        try:  # so the #worklog line doesn't read as if it happened
            await msg.edit(content=encode(last, f"❌ refused: {line} ({text})"))
        except discord.HTTPException:
            pass

    async def _confirm_late(self, ev: dict, msg, last: dict, line: str) -> None:
        """An event that did not wait (#2706): after SETTLE, check that a competing earlier event did not make it
        refused. If it did, mark its #worklog line and tell its sender (one of this bot's agents)."""
        await asyncio.sleep(SETTLE)
        ok, text = self.state.results.get(msg.id, (True, ""))
        if ok:
            return
        await self._mark_refused(msg, last, line, text)
        by = str(ev.get("by", ""))
        log.warning("worklog: %s by %s was refused after it was confirmed: %s", ev.get("op"), by, text)
        to, mine = by, self.my_workers()
        if to not in mine and to.split("/")[0] in mine:
            to = to.split("/")[0]
        if to in mine:
            what = f"`wl {ev.get('op')}`" + (f" on #{ev['task']}" if ev.get("task") else "")
            try:
                await self.deliver(to, "harness", f"Your {what} was refused after all ({text}): an earlier event "
                                   "from another machine came first. Check the item (`wl show`) and try again.")
            except Exception:  # noqa: BLE001 - the notice is best effort; the log has it
                log.exception("worklog: could not tell %s of a refused %s", to, ev.get("op"))

    async def _side_effects(self, ev: dict, new_messages: list) -> None:
        mine = self.my_workers()
        if ev.get("op") == "block":
            await self._block_notice(ev, mine)
        for m in new_messages:
            if self.on_hub_message is not None and self.hub_worker and m.to == self.hub_worker:
                # The WhatsApp hub (#1588): the message goes to the user's phone, not to an agent.
                if m.sender != self.hub_worker:
                    try:
                        await self.on_hub_message(m.sender, m.text, m.task)
                    except Exception:  # noqa: BLE001 - a failed forward must not stop mail delivery
                        log.exception("worklog: forward to the WhatsApp hub failed")
                continue
            # A subagent runs inside its parent's session: a message to "<agent>/sub-N"
            # goes to the parent (else nobody gets it once the subagent has ended).
            to, parent = m.to, m.to.split("/")[0]
            if to not in mine and parent in mine:
                to = parent
            if m.sender == to or (to != m.to and to == m.sender.split("/")[0]):
                # The sender's own session (an agent to itself or its subagent, a subagent to its
                # parent's other subagent): it knows what it wrote. Delivering it would start a turn
                # that may send again, a loop. The message stays in the inbox and the work item's
                # thread. A subagent's message to its parent is still delivered.
                continue
            if to in mine:
                prefix = (f"(re #{m.task}) " if m.task else "") + (f"(to {m.to}) " if to != m.to else "")
                # The worklog coordinator (harness/wlcoord, #1115) limits its own messages (one dispatch message per
                # agent per tick, acks and resends): WAKE_LIMIT must not drop them (12-08: 428 messages left unread).
                # Messages about p1 items pass too (#1114).
                if m.sender.startswith("coordinator@") or self._may_wake(to, urgent=self.urgent_task(m.task)):
                    await self.deliver(to, m.sender, prefix + m.text)
                else:
                    self._hold_wake(to, m.id)
                    log.info("worklog: %s has had %d deliveries this hour; message left in inbox and held "
                             "until the limit lets the agent wake", to, WAKE_LIMIT)

    def waits_for_user(self, num: int) -> bool:
        """True if work item #num is blocked and waits only for the user: no unfinished work
        item it depends on (the same rule as the dashboard's to-do)."""
        task = self.state.tasks.get(num)
        if task is None or task.status != "blocked":
            return False
        return not any(n in self.state.tasks and self.state.tasks[n].status not in ("done", "dropped")
                       for n in task.after)

    async def _block_notice(self, ev: dict, mine: set[str]) -> None:
        """A work item of one of this bot's agents (or of its subagent) is blocked on the user:
        post the block text in that agent's channel. Only with WORKLOG_CHANNEL_ECHO on:
        else the dashboard To-do shows it."""
        num = ev.get("task")
        if not config.WORKLOG_CHANNEL_ECHO:
            return
        if type(num) is not int or not self.waits_for_user(num):
            return
        task = self.state.tasks[num]
        owner = task.owner or str(ev.get("by") or "")
        worker = owner if owner in mine else owner.split("/")[0]
        if worker not in mine:
            return
        reason = (task.result or "").strip() or "no reason given"
        if len(reason) > 1500:
            reason = reason[:1500] + "…"
        try:
            await self.notify(worker, f"⛔ #{num} {task.title} waits for you: {reason}\n"
                                      "-# Answer on the worklog dashboard (/worklog).")
        except Exception:  # noqa: BLE001 - a failed post must not stop mail delivery
            log.exception("worklog: block notice for #%d failed", num)

    def urgent_task(self, num) -> bool:
        """Work item #num is open or claimed and has priority URGENT_PRIO (its messages pass WAKE_LIMIT)."""
        task = self.state.tasks.get(num) if type(num) is int else None
        return task is not None and task.prio == URGENT_PRIO and task.status in ("open", "claimed")

    def _may_wake(self, worker: str, urgent: bool = False) -> bool:
        now = time.time()
        times = self._wakes.setdefault(worker, deque())
        while times and now - times[0] > 3600:
            times.popleft()
        if len(times) >= WAKE_LIMIT and not urgent:
            return False
        times.append(now)
        return True

    def _wake_held(self) -> dict[str, list[int]]:
        try:
            data = json.loads(self._meta("wake_held") or "{}")
        except ValueError:
            return {}
        return {str(w): [int(i) for i in ids] for w, ids in data.items()} if isinstance(data, dict) else {}

    def _hold_wake(self, worker: str, msg_id: int) -> None:
        """WAKE_LIMIT left this message in the inbox: deliver_wake_held() gives it to the agent later."""
        held = self._wake_held()
        ids = held.setdefault(worker, [])
        if msg_id not in ids:
            ids.append(msg_id)
            self._set_meta("wake_held", json.dumps(held))

    async def deliver_wake_held(self) -> None:
        """Give each agent the messages that WAKE_LIMIT left in its inbox, in one delivery, when the limit lets it
        wake. Messages the agent read meanwhile (`wl inbox`) are dropped from the list. If the delivery fails, the
        list stays and the next duty turn tries again."""
        held = self._wake_held()
        if not held:
            return
        by_id = {m.id: m for m in self.state.messages}
        mine = self.my_workers()
        changed = False
        for worker, ids in list(held.items()):
            read = self.reads(worker)
            msgs = [by_id[i] for i in ids if i in by_id and i not in read]
            if worker not in mine or not msgs:
                del held[worker]
                changed = True
                continue
            if len(msgs) != len(ids):
                held[worker] = [m.id for m in msgs]
                changed = True
            if not self._may_wake(worker):
                continue
            lines, size, shown = [], 0, 0
            for m in msgs:
                line = (f"[{fmt_time(m.at)}] {m.sender}{f' re #{m.task}' if m.task else ''}"
                        f"{f' (to {m.to})' if m.to != worker else ''}: {m.text}")
                if lines and size + len(line) > HELD_TEXT_MAX:
                    break
                lines.append(line)
                size += len(line)
                shown += 1
            more = (f"\n({len(msgs) - shown} more: run `wl inbox` to read them.)" if shown < len(msgs) else "")
            text = (f"{len(msgs)} worklog message(s) for you waited in your inbox: you had {WAKE_LIMIT} deliveries "
                    "in the last hour (the hourly wake limit). Here they are. Answer each sender with "
                    "`wl send <sender> \"...\"` if the message needs an answer.\n\n" + "\n\n".join(lines) + more)
            try:
                await self.deliver(worker, "harness", text)
            except Exception:  # noqa: BLE001 - keep the list; the next duty turn tries again
                log.exception("worklog: delivery of %d held message(s) to %s failed", len(msgs), worker)
                continue
            log.info("worklog: %d message(s) held by the wake limit delivered to %s", len(msgs), worker)
            del held[worker]
            changed = True
        if changed:
            self._set_meta("wake_held", json.dumps(held))

    # ------------------------------------------------------------- harness duties
    def my_workers(self) -> set[str]:
        me = self.client.user.id if self.client.user else 0
        return {w.name for w in self.state.workers.values() if w.bot == me}

    def focus_of(self, worker: str, now: float | None = None) -> dict | None:
        """The focus of this agent (or of its parent agent) now, or None (harness/focus.py)."""
        return self.state.focus_of(worker, time.time() if now is None else now)

    def live_workers(self) -> set[str] | None:
        """The worker names of the harness instances on this machine now (None if unknown)."""
        try:
            data = json.loads((config.DATA_DIR / "instances.json").read_text())
            return {self.worker_name(i["name"]) for i in data.values() if not i.get("stopped")}
        except (OSError, ValueError, KeyError, AttributeError):
            return None

    def worker_name(self, instance_name: str) -> str:
        from .bot import _slug  # local import: bot imports this module

        return f"{_slug(instance_name)}@{self.machine}"

    async def register(self, worker: str, channel_id: int, session: str, desc: str) -> None:
        """Register (or update) a worker this bot runs, if anything changed."""
        if not self.ready.is_set():
            return
        w = self.state.workers.get(worker)
        me = self.client.user.id
        if w and (w.bot, w.channel, w.machine, w.session, w.desc) == (me, channel_id, self.machine,
                                                                      session, desc):
            return
        await self.post({"op": "register", "by": worker, "bot": me, "channel": channel_id,
                         "machine": self.machine, "session": session, "desc": desc})

    def session_names(self) -> dict[str, str]:
        """Each known agent session id with its worker name (for tokenuse)."""
        return {w.session: name for name, w in self.state.workers.items() if w.session}

    def orphaned_subagents(self) -> dict[str, list]:
        """For each agent of this bot, the tasks that its subagents (`<agent>/sub-N`) still hold and that the
        restart stopped. The subagents ran inside the agent's process, which the restart stopped. But a subagent
        that claimed or checked in after this process started is live: the agent started it after the restart
        (#849). Such a task is not in the list."""
        mine = self.my_workers()
        out: dict[str, list] = {}
        for task in sorted(self.state.tasks.values(), key=lambda t: t.num):
            parent = task.owner.split("/")[0]
            if (task.status == "claimed" and "/" in task.owner and parent in mine
                    and task.checkin_at < self.started_at):
                out.setdefault(parent, []).append(task)
        return out

    def live_name_warning(self, owner: str, num: int) -> str:
        """A warning for a claim of #num by `owner` when `owner` already holds #num and claimed or checked in
        after this harness process started: then an agent with this name is live, and a second agent with the
        same name does the same work again (#849). Empty if there is no such holder."""
        task = self.state.tasks.get(num)
        if (task is None or task.status != "claimed" or task.owner != owner or "/" not in owner
                or task.checkin_at < self.started_at):
            return ""
        return (f"\n  warning: {owner} already holds #{num} (claimed {fmt_time(task.claimed_at)}, last check-in "
                f"{fmt_time(task.checkin_at)}, after the last harness restart), so an agent with this name is "
                "probably live. If you are a new agent with this name, stop and tell your parent agent: two agents "
                "with one name do the same work twice.")

    async def _after_restart(self, delay: float = 45) -> None:
        # After the resume turns have started, so the message goes into them where there is one.
        await asyncio.sleep(delay)
        for worker, tasks in self.orphaned_subagents().items():
            lines = "\n".join(f"- #{t.num} {t.title} (held by {t.owner}, last check-in {fmt_time(t.checkin_at)})"
                              for t in tasks)
            log.info("worklog: telling %s about %d subagent claims cut off by the restart", worker, len(tasks))
            await self.deliver(worker, "harness", (
                "The harness restarted, and that stopped the background subagents that held these claims "
                f"(no claim or check-in since the restart):\n{lines}\n"
                "Subagents that you started after the restart are not in this list: they still run. "
                "Before you start a new subagent, make sure that no running subagent has its name. "
                "For each claim in the list, start a new subagent on it at once, with the same `--as` name. Tell it to "
                "run `wl claim <id> --as <name>` first (wl warns if an agent with that name is live: then it stops and "
                "tells you), then read the work item notes and continue. If you don't continue a work item, release it: "
                '`wl release <id> --as <name>`. Run long jobs as systemd units, not inside a subagent, '
                "so a restart does not stop them."))

    async def _duty_loop(self) -> None:
        last = time.monotonic()
        while True:
            await asyncio.sleep(60)
            gap, last = time.monotonic() - last, time.monotonic()
            wall = time.time()
            if gap > SLEEP_GAP or wall - getattr(self, "_duty_wall", wall) > SLEEP_GAP:
                # The machine slept (or the loop was frozen): events came while it was away. Read them before any
                # duty acts on the old view (#1115).
                log.warning("worklog: duty loop was away %.0f s: resync before duties",
                            max(gap, wall - getattr(self, "_duty_wall", wall)))
                await self.resync()
            elif self._refetch:  # an event could not be stored: read it again
                await self.resync()
            self._duty_wall = wall
            try:
                await self._duty_once()
            except Exception:
                log.exception("worklog duty check failed")

    def cover_mode(self, now: float | None = None) -> str:
        """"act", "shadow" or "": how the live worklog coordinator covers this machine (#1811; worklog.COORD_LEASE)."""
        return self.state.coord_cover(time.time() if now is None else now).get(machine_key(self.machine), "")

    def coordinated(self, now: float | None = None) -> bool:
        """The worklog coordinator (harness/wlcoord) acts for this machine's agents now: this bot's dispatch, offers,
        claim clock, stall check and idle-monitor actions 1, 2 and 5 stand down (no double dispatch, one claim clock).
        They run again when the coordinator's lease ends."""
        return self.cover_mode(now) == "act"

    async def _duty_once(self) -> None:
        coordinated = self.coordinated()
        if coordinated != getattr(self, "_was_coordinated", False):
            self._was_coordinated = coordinated
            log.warning("worklog: %s", "the worklog coordinator covers this machine: own dispatch, offers and claim "
                                       "clock stand down" if coordinated else
                        "no worklog coordinator covers this machine: own dispatch, offers and claim clock run")
        if not coordinated:
            await self._check_claims()
        self.sync_lease_flags()
        await self._tell_lease_waiters()
        await self.deliver_wake_held()
        if coordinated:
            return  # the coordinator dispatches to this machine's agents (#1811)
        if self.hold_work is not None and self.hold_work():
            return  # a harness update is pending: start no new work
        if config.WORKLOG_DISPATCH:
            await self._dispatch_work()
        if config.WORKLOG_OFFERS:
            await self._offer_work()

    async def publish_agents(self, view: dict, now: float | None = None) -> bool:
        """Post this machine's agent view (an "agents" event) for the worklog coordinator, when the coordinator
        covers this machine and runs on another one (#1811). At most one post per WORKLOG_AGENTS_MIN_S; a view that
        did not change goes again after WORKLOG_AGENTS_EVERY_S (the coordinator treats an older view as offline).
        Returns True when it posted."""
        now = time.time() if now is None else now
        if not self.cover_mode(now) or self.state.coord_machine(now) in ("", machine_key(self.machine)):
            return False
        digest = json.dumps({k: v for k, v in view.items() if k != "jobs"}, sort_keys=True)
        last_at, last_digest = getattr(self, "_agents_posted", (0.0, ""))
        if now - last_at < config.WORKLOG_AGENTS_MIN_S:
            return False
        if digest == last_digest and now - last_at < config.WORKLOG_AGENTS_EVERY_S:
            return False
        self._agents_posted = (now, digest)
        ok, text = await self.post({"op": "agents", "by": f"harness@{self.machine}", "machine": self.machine,
                                    **view}, settle=0)
        if not ok:
            log.warning("worklog: agent view not posted: %s", text)
        return ok

    async def _tell_lease_waiters(self, now: float | None = None) -> None:
        """A yield request whose holder did not release the lease: tell the requester (an agent of this bot) once,
        when the grace ends, that the resource is free for it."""
        now = time.time() if now is None else now
        mine = self.my_workers()
        for res, wait in list(self.state.lease_waits.items()):
            held = self.state.leases.get(res)
            if not (wait.deadline <= now < wait.until and held and held.expires <= now and held.owner != wait.by):
                continue  # still held, released (that sent a message), or taken
            to = wait.by if wait.by in mine else wait.by.split("/")[0]
            if to not in mine or (res, wait.at) in self._lease_told:
                continue
            self._lease_told.add((res, wait.at))
            await self.deliver(to, f"harness@{self.machine}",
                               (f"(to {wait.by}) " if to != wait.by else "")
                               + f"{res}: the lease of {held.owner} ended (it did not yield in time). Run "
                               f"`wl lease {res} --prio {prio_name(wait.prio)}` now; it is kept for you until "
                               f"{fmt_time(wait.until)}.")

    def _offer_plan(self, now: float) -> list[tuple[str, object]]:
        """(worker, task) offers to make now: each idle agent of this bot with no claim gets the best open,
        unblocked task in its own topics (folder, name, `wl topics`, and their subtopics) that it hasn't passed
        on, if no other agent was offered that task in the last OFFER_WAIT. Tasks with no topic are offered to
        nobody."""
        if self.idle_for is None:
            return []
        idle = []
        for w in sorted(self.my_workers()):
            if self.state.owned_by(w) or now - self._offered.get(w, 0) < OFFER_GAP or self.focus_of(w, now):
                continue
            quiet = self.idle_for(w)
            if quiet is not None and quiet >= OFFER_AFTER:
                idle.append(w)
        plan, taken = [], set()
        for w in idle:
            # Only tasks in this agent's own project topics: other projects' work would fill its context.
            keys = topic_keys(self.state.workers[w], config.WORKLOG_TOPIC_ALIASES) if w in self.state.workers else set()
            choices = [t for t in self.state.ready(w, now) if t.num not in taken and topic_matches(t.topic, keys, self.state.topic_parents)
                       and now - t.created >= OFFER_NEW_AFTER
                       and not (t.num in self._offers and self._offers[t.num][0] != w
                                and now - self._offers[t.num][1] < OFFER_WAIT)]
            if choices:
                plan.append((w, choices[0]))
                taken.add(choices[0].num)
        return plan

    async def _offer_work(self) -> None:
        now = time.time()
        for worker, task in self._offer_plan(now):
            if not self._may_wake(worker):
                continue
            self._offers[task.num] = (worker, now)
            self._offered[worker] = now
            log.info("worklog: offering #%d to idle %s", task.num, worker)
            desc = f"\n{task.desc[:600]}" if task.desc else ""
            await self.deliver(worker, "harness:offer", (
                f"You have no claimed work item, and #{task.num} (p{task.prio}"
                + (f", {self.state.topic_path(task.topic)}" if task.topic else "") + f") is open: {task.title}{desc}\n"
                f'If you can do it, claim it (`wl claim {task.num} "<what you start>"`) and work on it, '
                "or give it to a subagent. If it isn't yours to do (other project, needs the user, "
                f'waits on other work), say why: `wl pass {task.num} "<why>"`, or '
                f"`wl depends {task.num} --on <work items>`. Then stop; don't start other work."))

    # ------------------------------------------------------------- dispatch
    @staticmethod
    def _file_set(text: str) -> set[str]:
        return {f.strip() for f in text.split(",") if f.strip()}

    def _dispatched_in_flight(self, worker: str | None = None) -> list:
        """Dispatched work items still claimed, i.e. being executed (the DISPATCH_NOTE a
        dispatch puts on the item marks it). With `worker`: only that worker's and its
        subagents'; else every machine's, from the shared state."""
        out = []
        for t in self.state.tasks.values():
            if t.status != "claimed":
                continue
            if worker is not None and not (t.owner == worker or t.owner.startswith(worker + "/")):
                continue
            if any(note.startswith(DISPATCH_NOTE) for _, _, note in t.notes):
                out.append(t)
        return out

    def _dispatch_attempts(self, num: int) -> tuple[float, int]:
        """(when, how often) a work item was last dispatched; (0, 0) when never. Kept in the
        local db, so a bot restart neither re-dispatches nor forgets a failed attempt."""
        row = self._db.execute("select at, attempts from dispatches where task=?", (num,)).fetchone()
        return (row[0], row[1]) if row else (0.0, 0)

    def _dispatch_due(self, num: int, now: float) -> bool:
        """A failed dispatch (its claim lapsed; the item is open again) is retried with an
        exponential backoff, at most WORKLOG_DISPATCH_RETRIES times."""
        at, attempts = self._dispatch_attempts(num)
        if not attempts:
            return True
        if attempts >= config.WORKLOG_DISPATCH_RETRIES:
            return False
        return now - at >= config.WORKLOG_DISPATCH_BACKOFF * 2 ** (attempts - 1)

    def _record_dispatch(self, num: int, worker: str, now: float) -> int:
        _, attempts = self._dispatch_attempts(num)
        self._db.execute("insert or replace into dispatches values(?, ?, ?, ?)",
                         (num, worker, now, attempts + 1))
        self._db.commit()
        return attempts + 1

    def _dispatch_event(self, ev: dict) -> None:
        """An applied event that clears a work item's dispatch attempts: a reopen (new work), and real work
        on it, i.e. an agent's own claim or a real check-in (worklog.is_activity: not the harness's dispatch
        claim, not a heartbeat). Real work shows that the cause of the failed dispatches is gone (#1463: the
        agent signed in again and worked on it), so a later release does not find its retries used up."""
        op, num = ev.get("op"), ev.get("task")
        if type(num) is not int:
            return
        if op == "reopen" or (op in ("claim", "checkin") and is_activity(ev)):
            self._forget_dispatch(num)

    def _forget_dispatch(self, num: int) -> None:
        """A reopened work item is new work: old dispatch attempts and offers do not hold it back."""
        self._db.execute("delete from dispatches where task=?", (num,))
        self._db.commit()
        self._offers.pop(num, None)

    def _agents(self) -> list:
        """This bot's agents as the coordinator sees them (from idle_for() when no agents() is set)."""
        if self.agents is not None:
            return self.agents()
        if self.idle_for is None:
            return []
        out = []
        for w in sorted(self.my_workers()):
            idle = self.idle_for(w)
            rec = self.state.workers.get(w)
            provider = (rec.desc.split(" in ", 1)[0].strip() if rec and " in " in rec.desc else "")
            ok = coordinator.background_ok(provider) if provider else True
            out.append(coordinator.AgentStatus(w, "idle" if idle is not None else "busy", idle, provider, ok))
        return out

    def _plan(self, now: float) -> coordinator.Plan:
        return coordinator.plan(self, self._agents(), now)

    def _dispatch_plan(self, now: float) -> list[tuple[str, object]]:
        """(worker, task) dispatches to make now (coordinator.plan has the rules)."""
        return [(a.worker, t) for a, t in self._plan(now).assign]

    async def _dispatch_work(self) -> None:
        """Claim each planned task for its idle worker and start a turn that does it. The
        claim goes first and is settled, so a task is dispatched exactly once even when two
        bots plan it at the same time: the loser's claim is refused and no turn starts.
        Then report the ready work items that the rules could not place (coordinator)."""
        now = time.time()
        plan = self._plan(now)
        self.blocks = plan.blocks
        for agent, task in plan.assign:
            worker = agent.worker
            if not self._may_wake(worker):
                plan.findings.append(coordinator.Finding(task.num, "wake-limit", [worker]))
                continue
            ok, outcome = await self.post({"op": "claim", "by": worker, "task": task.num,
                                           "text": DISPATCHED_TEXT})
            if not ok:
                log.info("worklog: dispatch of #%d to %s skipped: %s", task.num, worker, outcome)
                continue
            attempt = self._record_dispatch(task.num, worker, now)
            await self.post({"op": "note", "by": f"harness@{self.machine}", "task": task.num,
                             "text": f"{DISPATCH_NOTE} to {worker} (attempt {attempt})"}, settle=0)
            self._offers[task.num] = (worker, now)
            self._offered[worker] = now
            log.info("worklog: dispatched #%d to idle %s (%s, attempt %d)", task.num, worker,
                     agent.provider or "provider unknown", attempt)
            topic = self.state.topic_path(task.topic) if task.topic else ""
            await self.deliver(worker, "harness:dispatch",
                               coordinator.dispatch_text(task, worker, agent.background_ok, topic))
        await self._report(plan.findings, now)

    async def _report(self, findings: list, now: float) -> None:
        """Log and report the work items that break the rule "no unclaimed ready work while
        capable agents are idle" (coordinator.Finding.violation)."""
        due = self.reporter.due(findings, now)
        for f in due:
            log.warning("worklog: assignment rule: %s", f.text())
        if due and self.report is not None:
            lines = "\n".join(f"- {f.text()}" for f in due)
            await self.report(
                "[Worklog: ready work items that no idle agent got]\n" + lines + "\n"
                "Fix the cause where you can (reopen, retopic, release a parked claim, add a topic to an "
                "agent with `wl topics`), or tell the user which agent could take them.")

    def _orphans(self, now: float) -> list:
        """Lapsed claims of workers no harness bot runs (e.g. terminal sessions)
        that this bot should release: the bot that posted the claim or latest
        check-in does it; if it doesn't within another CHECKIN_EVERY (it's down,
        or the claim predates this rule), any bot does, and a duplicate release
        is simply refused."""
        me = self.client.user.id if self.client.user else 0
        out = []
        for task in self.state.tasks.values():
            if not task.lapsed(now):
                continue
            w = self.state.workers.get(task.owner)
            if w and w.bot:
                continue  # its own bot releases it (below)
            parent = self.state.workers.get(task.owner.split("/")[0]) if "/" in task.owner else None
            if parent and parent.bot and parent.bot != me:
                # A subagent of an agent that another bot runs: that bot (or the worklog coordinator of its machine,
                # #1115 act mode, which counts linked jobs and commits as progress) decides. 12-09: a stale bot on
                # another machine released live subagent claims (docs/worklog_coordinator.md sections 6 and 7).
                continue
            if task.via == me or now - task.checkin_at > 2 * CHECKIN_EVERY:
                out.append(task)
        return out

    async def _release(self, task, worker: str, now: float) -> bool:
        age = now - task.checkin_at
        log.info("worklog: releasing #%d from %s (no check-in for %dm)", task.num, worker, age // 60)
        if self.view_stale(now):
            log.warning("worklog: not releasing #%d: this bot's worklog view is not current (resync)", task.num)
            return False
        ok, _ = await self.post(harness_release(self.machine, task, f"no check-in from {worker} for "
                                                                    f"{CHECKIN_EVERY // 60} min"))
        return ok

    async def _check_claims(self) -> None:
        now = time.time()
        if not config.WORKLOG_CLAIM_CLOCK:
            # The worklog coordinator (harness/wlcoord, #1115) owns claim progress, prompts and releases.
            await self._check_stalls(now)
            return
        for task in self._orphans(now):
            worker = task.owner
            if not await self._release(task, worker, now) or self.state.tasks[task.num].owner:
                continue
            await self.post({"op": "send", "by": f"harness@{self.machine}", "to": worker,
                             "task": task.num, "text": (
                                 f"#{task.num} was released: no check-in for {CHECKIN_EVERY // 60} min. "
                                 f"Claim it again (wl claim {task.num}) if you're still on it, and "
                                 f'check in every 30 min: wl checkin {task.num} "<up to 10 words>"')})
        for worker in self.my_workers():
            for task in self.state.owned_by(worker):
                age = now - task.checkin_at
                key = (task.num, task.checkin_at)
                # An agent in focus talks with the user: its claims get the heartbeat, not a reminder.
                if age > REMIND_AT and ((self.active and self.active(worker)) or self.focus_of(worker, now)):
                    if key not in self._active_overdue or age > CHECKIN_EVERY:
                        await self.post({
                            "op": "checkin", "by": worker, "task": task.num,
                            "text": HEARTBEAT_TEXT,
                            "via": self.client.user.id if self.client.user else 0,
                        })
                    if key not in self._active_overdue:
                        # No message to the agent: it has nothing to do, and a message that cannot go
                        # into the running turn waits as a turn of its own and runs after the work
                        # is finished (a stale reminder).
                        self._active_overdue.add(key)
                        log.info("worklog: #%d of %s renewed by heartbeat (provider process active)",
                                 task.num, worker)
                    current = self.state.tasks.get(task.num)
                    if current:
                        self._active_overdue.add((current.num, current.checkin_at))
                    continue
                if age > CHECKIN_EVERY:
                    await self._release(task, worker, now)
                    if config.WORKLOG_CHANNEL_ECHO:  # else the dashboard shows it
                        await self.notify(worker, f"⌛ #{task.num} released: no check-in for "
                                                  f"{CHECKIN_EVERY // 60} min")
                elif age > REMIND_AT and (task.num, task.checkin_at) not in self._reminded:
                    self._reminded.add((task.num, task.checkin_at))
                    await self.deliver(worker, "harness", (
                        f"Check in on #{task.num} within 5 minutes or the claim is released: "
                        f'wl checkin {task.num} "<up to 10 words of progress>"'
                    ))
        await self._check_stalls(now)

    async def _check_stalls(self, now: float) -> None:
        """Claims with no real progress (worklog.no_progress) for WORKLOG_STALL_HOURS: the agent gets
        one prompt, and the health agent and the work item's creator get a note. After
        WORKLOG_STALL_GRACE_MIN more with no progress, the claim goes back to the pool.

        Check-ins alone do not show that an agent works: the heartbeat renews a claim while the
        agent's process runs, and an agent that waits checks in "waits for ..." for hours (on 12-07
        an agent waited 5 h for a harness update that never came, with 4 claims)."""
        limit = config.WORKLOG_STALL_HOURS * 3600
        if limit <= 0:
            return
        grace = config.WORKLOG_STALL_GRACE_MIN * 60
        mine = self.my_workers()
        jobs = progress.load_job_progress(str(linkjobs.DIR / linkjobs.STATE), now)  # one rule (#2328)
        prompts: dict[str, list[str]] = {}
        notes: list[str] = []
        live: set[tuple[int, str, int]] = set()
        for task in sorted(self.state.tasks.values(), key=lambda t: t.num):
            if task.status != "claimed" or task.owner.split("/")[0] not in mine:
                continue
            owner = task.owner
            agent = owner.split("/")[0]
            if self.focus_of(agent, now):
                continue  # it talks with the user now
            age, kind = no_progress(task, now)
            if not kind or age < limit:
                continue
            if now - jobs.get(task.num, 0) < limit:
                continue  # a linked job (`wl link`) progressed: the claim is not stalled
            key = (task.num, owner, int(now - age))
            live.add(key)
            hours = f"{age / 3600:.1f} h"
            what = ("only automatic heartbeats kept the claim" if kind == "heartbeat"
                    else f'the check-ins only say it waits ("{task.progress[:80]}")')
            prompted = self._stall_prompted.get(key)
            if prompted is None:
                self._stall_prompted[key] = now
                prompts.setdefault(agent, []).append(f"#{task.num} ({owner}): no progress for {hours}; {what}")
                notes.append(f"#{task.num} held by {owner}: no progress for {hours}; {what}. Agent prompted; "
                             f"released in {grace / 60:.0f} min if nothing changes.")
                await self._tell_creator(task, owner, f"#{task.num} '{task.title[:80]}' has no progress for {hours} "
                                               f"({what}). {owner} was asked to continue it or release it.")
            elif now - prompted >= grace:
                if self.view_stale(now):
                    continue
                ok, _ = await self.post(harness_release(self.machine, task,
                                                        f"stalled: no progress for {hours}; {what}"))
                if not ok:
                    continue
                self._stall_prompted.pop(key, None)
                log.warning("worklog: #%d released from %s: stalled %s (%s)", task.num, owner, hours, kind)
                notes.append(f"#{task.num} released from {owner}: no progress for {hours}; {what}.")
                await self.deliver(agent, "harness", (
                    f"#{task.num} was released: no progress for {hours} ({what}). Another agent can take it now. "
                    f"Claim it again only when you work on it (wl claim {task.num})."))
                await self._tell_creator(task, owner, f"#{task.num} '{task.title[:80]}' was released from {owner}: "
                                               f"no progress for {hours} ({what}). It is open again.")
        self._stall_prompted = {k: v for k, v in self._stall_prompted.items() if k in live}
        for agent, lines in sorted(prompts.items()):
            log.warning("worklog: %d stalled claim(s) of %s: agent prompted", len(lines), agent)
            await self.deliver(agent, "harness", (
                "[Worklog: stalled claims] These claims show no progress (no note, no new check-in; only "
                "heartbeats, or check-ins that say they wait):\n" + "\n".join(f"- {x}" for x in lines) + "\n"
                "For each one: do real work now and write a note (wl note N \"...\"), or release it (wl release N), "
                "or block it on what it waits for (wl block N \"waits for ...\"; wl depends N --on M). "
                f"Do not wait for a harness event while you hold a claim. In {grace / 60:.0f} min the harness "
                "releases each claim that still shows no progress."))
        if notes and self.report is not None:
            await self.report("[Worklog: stalled claims]\n" + "\n".join(f"- {x}" for x in notes))

    async def _tell_creator(self, task, owner: str, text: str) -> None:
        """A note to the agent that created the work item (often the coordinator), when it is another agent."""
        creator = task.created_by
        if not creator or PERSON_RE.match(creator) or creator.startswith(("human:", "harness")) \
                or creator.split("/")[0] == owner.split("/")[0]:
            return
        await self.post({"op": "send", "by": f"harness@{self.machine}", "to": creator, "task": task.num,
                         "text": text}, settle=0)

    def env_for(self, worker: str, nonraw: bool = False) -> dict[str, str]:
        """Environment for an agent's CLI, so `wl` works and knows who it is. nonraw: for a session of the
        non-raw user (#1431): its own wl-only token; PATH is the launcher's (it has its own copy of wl)."""
        if nonraw:
            return {"WORKLOG_WORKER": worker, "WORKLOG_URL": self.url, "WORKLOG_TOKEN": self.nonraw_token}
        return {
            "WORKLOG_WORKER": worker,
            "WORKLOG_URL": self.url,
            "WORKLOG_TOKEN": self.token,
            "PATH": f"{config.BASE_DIR / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}",
        }

    # ------------------------------------------------------------- local API
    def dashboard_url(self) -> str:
        if config.PUBLIC_BASE_URL:
            return f"{config.PUBLIC_BASE_URL}/agents/_worklog/{self.token}/"
        return f"{self.url}/?token={self.token}"

    def _dashboard_authorized(self, request: web.Request) -> bool:
        supplied = request.headers.get("X-Worklog-Token") or request.query.get("token", "")
        return secrets.compare_digest(supplied, self.token)

    async def _dashboard_page(self, request: web.Request) -> web.Response:
        if not self._dashboard_authorized(request):
            return web.Response(status=403, text="bad worklog token")
        return web.Response(
            text=worklog_dashboard.page(), content_type="text/html", headers={"Cache-Control": "no-store"}
        )

    async def _dashboard_state(self, request: web.Request) -> web.Response:
        if not self._dashboard_authorized(request):
            return web.json_response({"error": "bad worklog token"}, status=403)
        data = worklog_dashboard.snapshot(self.state, self.machine)
        data["agents_now"] = idlemon.view(self.state)
        if self.usage is not None:
            try:
                data["usage"] = self.usage()
            except Exception:
                log.exception("worklog: usage data for the dashboard failed")
        return web.json_response(data, headers={"Cache-Control": "no-store"})

    @staticmethod
    def _dashboard_user(request: web.Request) -> str:
        """The person using the dashboard: the Tailscale login that Tailscale Serve
        adds to each request, else DASHBOARD_WORKER."""
        login = request.headers.get("Tailscale-User-Login", "").strip()
        return login if login and " " not in login and len(login) <= 100 else DASHBOARD_WORKER

    async def _dashboard_reply(self, request: web.Request) -> web.Response:
        if not self._dashboard_authorized(request):
            return web.json_response({"ok": False, "text": "bad worklog token"}, status=403)
        try:
            body = await request.json()
        except ValueError:
            body = {}
        num = body.get("task") if isinstance(body, dict) else None
        text = body.get("text", "") if isinstance(body, dict) else ""
        text = text.strip() if isinstance(text, str) else ""
        if type(num) is not int or not 1 <= len(text) <= TEXT_MAX:
            return web.json_response({"ok": False, "text": f"work item and 1-{TEXT_MAX} characters of text required"},
                                     status=400)
        task = self.state.tasks.get(num)
        if task is None:
            return web.json_response({"ok": False, "text": f"no work item #{num}"}, status=400)
        user = self._dashboard_user(request)
        if task.status in ("done", "dropped"):
            return await self._dashboard_reopen(task, text, user)
        if task.status == "blocked":
            # A reply to a block takes the work item off the To-do queue (#2701), as dashboard_server.reply.
            ok, outcome = await self.run(["note", str(num), f"{worklog_dashboard.USER_REPLY} {text}"], user)
            if not ok:
                return web.json_response({"ok": False, "text": outcome}, status=409,
                                         headers={"Cache-Control": "no-store"})
            if body.get("focus") is True and (agent := self.focus_agent(task)):
                await self.run(["focus", agent, str(num)], user)
            steps = worklog_dashboard.hand_back_steps(
                self.state, num, user, f"{user} replied to your block on #{num} '{task.title}': {text}",
                "the user replied to the block")
            target, _, claim, rest = steps
            claimed = bool(claim) and (await self.run(claim[0][1], claim[0][0]))[0]
            if not claimed:
                await self.run(rest[0][1], rest[0][0])
            for who, argv in rest[1:]:
                await self.run(argv[:2] + [argv[2] + worklog_dashboard.hand_back_text(num, target, claimed)]
                               + argv[3:], who)
            did = f"claimed by {target}" if claimed else "open"
            return web.json_response({"ok": True, "text": f"#{num}: reply noted; {did}", "unblocked": did,
                                      "thread": None}, headers={"Cache-Control": "no-store"})
        if not task.owner:
            # No agent to notify: the comment goes on the work item as a note, where the
            # dashboard timeline and whoever later claims the item see it.
            ok, outcome = await self.run(["note", str(num), f"[comment] {text}"], user)
            return web.json_response({"ok": ok, "text": outcome, "thread": None},
                                     status=200 if ok else 409,
                                     headers={"Cache-Control": "no-store"})
        if body.get("focus") is True and (agent := self.focus_agent(task)):
            await self.run(["focus", agent, str(num)], user)
        ok, outcome = await self.run(["send", task.owner, text, "--task", str(num)], user)
        latest = next((m for m in reversed(self.state.messages)
                       if m.task == num and m.sender == user), None)
        return web.json_response(
            {
                "ok": ok,
                "text": outcome,
                "thread": ({"id": latest.id, "sender": latest.sender, "to": latest.to,
                            "at": latest.at, "text": latest.text} if latest else None),
            },
            status=200 if ok else 409,
            headers={"Cache-Control": "no-store"},
        )

    def focus_agent(self, task) -> str:
        """The top-level agent a dashboard focus on this work item goes to."""
        agent = task.owner if task.owner and not PERSON_RE.match(task.owner) else self._last_owner(task)
        return agent.split("/")[0] if agent else ""

    async def _dashboard_focus(self, request: web.Request) -> web.Response:
        """Start or end a focus ({"agent" or "task", "off"}), or interrupt an agent ({"interrupt"})."""
        if not self._dashboard_authorized(request):
            return web.json_response({"ok": False, "text": "bad worklog token"}, status=403)
        try:
            body = await request.json()
        except ValueError:
            body = {}
        body = body if isinstance(body, dict) else {}
        user = self._dashboard_user(request)
        agent = body.get("agent") if isinstance(body.get("agent"), str) else ""
        num = body.get("task") if type(body.get("task")) is int else 0
        if not agent and num in self.state.tasks:
            agent = self.focus_agent(self.state.tasks[num])
        if not agent:
            return web.json_response({"ok": False, "text": "an agent or a work item with an agent is required"},
                                     status=400)
        if body.get("interrupt") is True:
            argv = ["interrupt", agent]
        elif body.get("off") is True or not num:
            argv = ["focus", agent, "off"]
        else:
            argv = ["focus", agent, str(num)]
        ok, outcome = await self.run(argv, user)
        return web.json_response({"ok": ok, "text": outcome}, status=200 if ok else 409,
                                 headers={"Cache-Control": "no-store"})

    def _last_owner(self, task) -> str:
        """The agent that last held a work item: its owner, else the agent of its latest
        claim, check-in, done, block or drop note, else its creator when that is an agent."""
        if task.owner and not PERSON_RE.match(task.owner):  # a drop by a person makes the person the owner
            return task.owner
        for _, by, note in reversed(task.notes):
            if by in self.state.workers and not PERSON_RE.match(by) and re.match(
                    r"\[(check-in|done|blocked|dropped|released)\]", note):
                return by
        creator = task.created_by
        return creator if creator in self.state.workers and not PERSON_RE.match(creator) else ""

    async def _dashboard_reopen(self, task, text: str, user: str) -> web.Response:
        """A reply on a done or dropped work item: the person says it is not finished.
        Reopen it (open and unclaimed, so the coordinator dispatches it to an idle agent of
        its topic), put the reply on it as a [reopened] note for whoever claims it, and send
        the reply to the agent that last held it."""
        num, was = task.num, task.status
        agent = self._last_owner(task)
        ok, outcome = await self.run(["reopen", str(num)], user)
        if not ok:
            return web.json_response({"ok": False, "text": outcome, "thread": None}, status=409,
                                     headers={"Cache-Control": "no-store"})
        noted, note_out = await self.run(["note", str(num), f"[reopened] {text}"], user)
        outcome += "" if noted else f" (the note failed: {note_out})"
        if agent and agent != user:
            message = (f"#{num} '{task.title}' was {was}; {user} reopened it from the dashboard. It is open "
                       f"and unclaimed again; the harness dispatches it, or claim it (`wl claim {num}`) "
                       f"if you continue it. The reply: {text}")
            sent, sent_out = await self.run(["send", agent, message, "--task", str(num)], user)
            outcome += f"; {agent} was told" if sent else f" (the message to {agent} failed: {sent_out})"
        return web.json_response({"ok": True, "text": outcome, "reopened": True, "status": "open",
                                  "agent": agent or None, "thread": None},
                                 headers={"Cache-Control": "no-store"})

    async def _dashboard_drop(self, request: web.Request) -> web.Response:
        """Drop a task from the dashboard and tell its owner to stop work on it."""
        if not self._dashboard_authorized(request):
            return web.json_response({"ok": False, "text": "bad worklog token"}, status=403)
        try:
            body = await request.json()
        except ValueError:
            body = {}
        num = body.get("task") if isinstance(body, dict) else None
        reason = body.get("reason", "") if isinstance(body, dict) else ""
        reason = reason.strip() if isinstance(reason, str) else None
        if type(num) is not int or reason is None or len(reason) > 2000:
            return web.json_response({"ok": False, "text": "work item and at most 2000 characters of reason required"},
                                     status=400)
        task = self.state.tasks.get(num)
        if task is None:
            return web.json_response({"ok": False, "text": f"no work item #{num}"}, status=400)
        if task.status in ("done", "dropped"):
            return web.json_response({"ok": False, "text": f"work item #{num} is already {task.status}"}, status=409)
        owner, user = task.owner, self._dashboard_user(request)
        ok, outcome = await self.run(
            ["drop", str(num), reason or "Dropped from the dashboard", "--force"], user
        )
        if ok and owner and owner != user:
            text = f"The user dropped #{num} from the dashboard. Stop work on it."
            if reason:
                text += f" Reason: {reason}"
            await self.run(["send", owner, text, "--task", str(num)], user)
        return web.json_response(
            {"ok": ok, "text": outcome}, status=200 if ok else 409, headers={"Cache-Control": "no-store"}
        )

    async def _dashboard_add(self, request: web.Request) -> web.Response:
        """Add a work item from the dashboard. The harness dispatches it to an idle
        agent of its topic, or offers it (see _dispatch_work and _offer_work)."""
        if not self._dashboard_authorized(request):
            return web.json_response({"ok": False, "text": "bad worklog token"}, status=403)
        try:
            body = await request.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        title, desc, prio = body.get("title"), body.get("desc"), body.get("prio")
        topic = body.get("topic") if "topic" in body else body.get("area")  # "area": the old field name
        desc = "" if desc is None else desc
        prio = 2 if prio is None else prio
        if not (isinstance(title, str) and isinstance(desc, str) and isinstance(topic, str)
                and type(prio) is int and 1 <= prio <= 3
                and 1 <= len(title.strip()) <= 200 and len(desc.strip()) <= TEXT_MAX
                and 1 <= len(topic.strip()) <= 60):
            return web.json_response(
                {"ok": False, "text": "title (1-200 characters), topic (1-60 characters), "
                                      f"description (at most {TEXT_MAX} characters) and priority 1-3 required"},
                status=400)
        user = self._dashboard_user(request)
        # "--name=value" and "--" so that text that starts with "-" is not read as an option.
        ok, outcome = await self.run(["add", f"--desc={desc.strip()}", f"--topic={topic.strip()}",
                                      f"--prio={prio}", "--", title.strip()], user)
        num = None
        if ok:
            if m := re.search(r"added #(\d+)", outcome):
                num = int(m.group(1))
            else:
                mine = [t.num for t in self.state.tasks.values()
                        if t.created_by == user and t.title == title.strip()]
                num = max(mine) if mine else None
        return web.json_response({"ok": ok, "text": outcome, "num": num}, status=200 if ok else 409,
                                 headers={"Cache-Control": "no-store"})

    async def _dashboard_topic(self, request: web.Request) -> web.Response:
        """Add a note or a web link to a topic's details from the dashboard."""
        if not self._dashboard_authorized(request):
            return web.json_response({"ok": False, "text": "bad worklog token"}, status=403)
        try:
            body = await request.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        fields = {k: body.get(k, "") for k in ("note", "link", "label", "unlink")}
        # "area": the old field name (and the old endpoint, routed to this handler).
        fields["topic"] = body.get("topic") if "topic" in body else body.get("area", "")
        if not all(isinstance(v, str) for v in fields.values()) or not fields["topic"].strip() \
                or not any(fields[k].strip() for k in ("note", "link", "unlink")) \
                or len(fields["note"]) > 4000:
            return web.json_response({"ok": False, "text": "topic, and a note (at most 4000 characters), link or unlink required"},
                                     status=400)
        argv = ["topic", fields["topic"].strip()]
        for key in ("note", "link", "label", "unlink"):
            if fields[key].strip():
                argv += [f"--{key}", fields[key].strip()]
        ok, outcome = await self.run(argv, self._dashboard_user(request))
        return web.json_response({"ok": ok, "text": outcome}, status=200 if ok else 400,
                                 headers={"Cache-Control": "no-store"})

    async def _dashboard_file(self, request: web.Request) -> web.StreamResponse:
        """A file a work item links to (read-only), or a redirect to its Google Doc."""
        if not self._dashboard_authorized(request):
            return web.Response(status=403, text="bad worklog token")
        status, headers, body = worklog_dashboard.file_response(self.state, self.machine, request.query)
        if isinstance(body, Path):
            return await files.gated_response(request, "", body, headers) or web.FileResponse(body, headers=headers)
        return web.Response(status=status, headers=headers, text=body if status != 302 else None)

    async def _dashboard_events(self, request: web.Request) -> web.StreamResponse:
        """Server-sent events: one `data:` line after each worklog change, so open
        dashboards fetch the new state at once instead of on a timer."""
        if not self._dashboard_authorized(request):
            return web.Response(status=403, text="bad worklog token")
        response = web.StreamResponse(headers={
            "Content-Type": "text/event-stream", "Cache-Control": "no-store", "X-Accel-Buffering": "no",
        })
        await response.prepare(request)
        try:
            await response.write(b"retry: 3000\n\n")
            while True:
                changed = self._changed
                try:
                    await asyncio.wait_for(changed.wait(), EVENTS_PING)
                except asyncio.TimeoutError:
                    await response.write(b": ping\n\n")
                    continue
                await asyncio.sleep(EVENTS_GATHER)
                await response.write(f"data: {self._version}\n\n".encode())
        except (ConnectionResetError, ConnectionError):
            pass
        return response

    async def _serve(self) -> None:
        app = web.Application(middlewares=[_json_errors])
        app.router.add_get("/", self._dashboard_page)
        app.router.add_get("/state", self._dashboard_state)
        app.router.add_get("/events", self._dashboard_events)
        app.router.add_get("/file", self._dashboard_file)
        app.router.add_post("/reply", self._dashboard_reply)
        app.router.add_post("/drop", self._dashboard_drop)
        app.router.add_post("/focus", self._dashboard_focus)
        app.router.add_post("/topic", self._dashboard_topic)
        app.router.add_post("/area", self._dashboard_topic)  # the old endpoint
        app.router.add_post("/add", self._dashboard_add)
        app.router.add_post("/wl", self._handle)
        runner = web.AppRunner(app, access_log_class=RedactingAccessLogger)  # no ?token= in bot.log (#1422)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", config.WORKLOG_PORT).start()
        log.info("worklog API on %s", self.url)

    async def _handle(self, request: web.Request) -> web.Response:
        supplied = request.headers.get("X-Worklog-Token", "")
        if not (secrets.compare_digest(supplied, self.token) or (
                self._nonraw_token and secrets.compare_digest(supplied, self._nonraw_token))):
            return web.json_response({"ok": False, "text": "bad worklog token"}, status=403)
        if not self.ready.is_set():
            return web.json_response({"ok": False, "text": "the worklog is still starting; retry"})
        body = await request.json()
        ok, text = await self.run(body.get("argv") or [], str(body.get("worker") or ""), private=True)
        out = {"ok": ok, "text": text}
        if hasattr(text, "code"):  # a command with its own exit code (`wl lease-check`)
            out["exit"] = text.code
        return web.json_response(out)

    async def run(self, argv: list[str], worker: str, private: bool = False) -> tuple[bool, str]:
        """Run a `wl` command as `worker` (also used by /worklog).

        private: the output goes only to the caller (`bin/wl`), not to a Discord channel."""
        if argv[:1] == ["import-legacy"]:
            return await self.import_legacy(argv[1:])
        if argv[:1] == ["wait"] and not self._has_harness(worker):
            await self._wait_for_mail(worker, argv)
        try:
            busy = {}
            if self.activity is not None:
                for name in self.my_workers():
                    if text := self.activity(name):
                        busy[name] = text
            text, ev, read = run_command(self.state, argv, worker, self.reads(worker),
                                         live=self.live_workers(), machine=self.machine, busy=busy)
        except CommandError as e:
            return False, str(e)
        if read:
            self.mark_read(worker, read)
        if ev is None:
            return True, text
        if ev["op"] == "interrupt":  # this machine only: no event
            if self.on_interrupt is None:
                return False, "this bot runs no agents"
            return True, self.on_interrupt(ev["agent"], ev["by"])
        if ev["op"] == "agents":  # this machine only: no event
            return True, idlemon.text(idlemon.view(self.state), ev.get("n", 15))
        if ev["op"] == "usage":  # this machine only: no event
            rows = await asyncio.to_thread(tokenuse.collect, ev["hours"], self.session_names())
            return True, tokenuse.report(rows, ev["hours"])
        if ev["op"] == "feed_key":  # this machine only: no event
            if ev["action"] == "add" and not private:
                return False, "run `wl feed-key add` in a terminal on this machine: the key must not be posted in Discord"
            return feed.command(ev)
        if ev["op"] == "update_cancel":  # this machine only: no event
            if self.on_update_cancel is None:
                return False, "this bot runs no harness updates"
            log.warning("wl update --cancel by %s", ev["by"])
            return True, await self.on_update_cancel(ev["by"])
        note = ""
        if ev["op"] == "link" and ev.get("kind") == "job" and not ev.get("off"):
            # This bot's idle monitor polls the job (the link's machine is this one): check it here (#850).
            d, why = await asyncio.to_thread(linkjobs.resolve_job, ev["target"])
            if d is None:
                return False, (f"wl link: {why}. Nothing linked. --job accepts: " + "; ".join(linkjobs.JOB_FORMS)
                               + ". For a job with no job folder (a manual run), link its unit (--unit) or "
                               "its log file (--watch).")
            if why:  # a reconstruction id: link its job folder
                ev["target"] = d.name if linkjobs.find_job(d.name) == d else str(d)
                note = f" ({why})"
        if ev["op"] == "update":
            # Like `/update all:True`: every bot (this one too: ingest runs it) updates.
            log.warning("wl update by %s (force=%s)", ev["by"], ev["force"])
        live = self.live_name_warning(ev["by"], ev["task"]) if ev["op"] == "claim" else ""
        ok, outcome = await self.post(ev)
        if ok and note:
            outcome += note
        if ok and ev["op"] == "claim":
            outcome += live + self._overlaps(ev["task"])
        if ok and ev["op"] == "block":
            warning = worklog_dashboard.block_warning(ev.get("text") or "")
            outcome += f"\n  warning: {warning}" if warning else ""
        if ok and ev["op"] == "update":
            reqs = [r for r, u in self.state.updates.items()
                    if u["by"] == ev["by"] and u["machine"] == self.machine]
            machines = sorted(self.bot_machines())
            outcome = (f"update request {max(reqs) if reqs else '?'}: {outcome}. Asked: "
                       f"{', '.join(machines) or '(no machine seen)'}; this machine updates last. "
                       "A machine with agent turns running queues the update and updates when no turn "
                       "runs" + (" (force: it does not wait)" if ev["force"] else "")
                       + ". Results: `wl update --status`.")
        return ok, outcome

    def _has_harness(self, worker: str) -> bool:
        w = self.state.workers.get(worker)
        return bool(w and w.bot)

    async def _wait_for_mail(self, worker: str, argv: list[str]) -> None:
        """`wl wait` for a session no harness bot delivers to (e.g. a terminal):
        block until it has unread mail, or the timeout (default and cap: 1 h)."""
        timeout = 3600.0
        if "--timeout" in argv:
            try:
                timeout = min(timeout, float(argv[argv.index("--timeout") + 1]))
            except (IndexError, ValueError):
                pass
        end = time.monotonic() + timeout
        while time.monotonic() < end and not self.state.inbox(worker, self.reads(worker)):
            await asyncio.sleep(2)

    async def import_legacy(self, args: list[str]) -> tuple[bool, str]:
        """Copy a per-project worklog DB (ops/worklog.py's SQLite) into this one.

        wl import-legacy PATH [--map old=new ...]; only into an empty worklog,
        so task numbers stay the same.
        """
        if not args:
            return False, "usage: wl import-legacy PATH [--map old=new ...]"
        if self.state.tasks:
            return False, "the shared worklog already has work items; import only into an empty one"
        rename = dict(a.split("=", 1) for a in args[args.index("--map") + 1:] if "=" in a) \
            if "--map" in args else {}
        name = lambda n: rename.get(n, n) if n else ""  # noqa: E731
        db = sqlite3.connect(f"file:{os.path.expanduser(args[0])}?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        now = time.time()
        events: list[dict] = []
        for w in db.execute("select * from workers order by registered"):
            events.append({"op": "register", "by": name(w["name"]), "session": w["session"] or "",
                           "desc": f"(imported) {w['descr'] or ''}".strip()})
        tasks = list(db.execute("select * from tasks order by id"))
        num = {t["id"]: i for i, t in enumerate(tasks, 1)}
        for t in tasks:
            events.append({"op": "add", "by": name(t["created_by"]) or "import", "title": t["title"],
                           "desc": t["descr"] or "", "area": t["area"] or "", "files": t["files"] or "",
                           "prio": t["prio"] or 2})
        for n in db.execute("select * from notes order by id"):
            if n["task"] in num:
                events.append({"op": "note", "by": name(n["author"]), "task": num[n["task"]],
                               "text": f"[{time.strftime('%m-%d %H:%M', time.localtime(n['ts']))}] {n['text']}"})
        for t in tasks:
            owner = name(t["owner"])
            if t["status"] == "claimed" and owner:
                events.append({"op": "claim", "by": owner, "task": num[t["id"]], "text": "imported claim"})
            elif t["status"] in ("done", "blocked", "dropped"):
                op = {"done": "done", "blocked": "block", "dropped": "drop"}[t["status"]]
                events.append({"op": op, "by": owner or name(t["created_by"]) or "import",
                               "task": num[t["id"]], "text": t["result"] or "", "force": True})
        for l in db.execute("select * from leases where expires > ?", (now,)):
            events.append({"op": "lease", "by": name(l["owner"]), "res": l["resource"],
                           "ttl": int(l["expires"] - now), "why": l["why"] or ""})
        for m in db.execute("select * from messages where read_ts is null order by id"):
            events.append({"op": "send", "by": name(m["sender"]), "to": name(m["recipient"]),
                           "text": m["text"], "task": num.get(m["task"])})
        refused = []
        for ev in events:  # nothing competes with an import: no settling wait
            ok, text = await self.post(ev, settle=0)
            if not ok:
                refused.append(f"{ev['op']} by {ev['by']}: {text}")
        return not refused, (f"imported {len(events)} events: {len(tasks)} work items"
                             + "".join(f"\n  refused: {r}" for r in refused))

    def _overlaps(self, num: int) -> str:
        task = self.state.tasks.get(num)
        files = self._file_set(task.files if task else "")
        out = []
        for other in self.state.tasks.values():
            shared = files & self._file_set(other.files)
            if other.num != num and other.status == "claimed" and shared:
                out.append(f"\n  warning: #{other.num} ({other.owner}) also touches {', '.join(sorted(shared))}")
        return "".join(out)
