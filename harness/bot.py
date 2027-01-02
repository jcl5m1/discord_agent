"""Discord bot: one channel per agent instance, one message per turn.

Messages in a managed channel are forwarded to the instance's provider as a
turn; the reply streams into a single bot message edited in place. If the harness
(or the whole machine) restarts, the next message in the channel transparently
resumes the stored provider session.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import gzip
import io
import json
import logging
import math
import os
import re
import shlex
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import discord

from . import focus as focus_mod
from . import delivered, mailbatch, noop, tokenuse, whatsapp_hub
from . import config, coordinator, discord_markdown, disk, files, guard, limits, logfile, login_offer, logins, nonraw, resume, service, triggers, update_queue, uptime, usage, workdirs
from .worklog import PERSON_RE
from .worklog_service import REMIND_AT, WorklogService
from .instances import Instance, InstanceManager, normalize_workdir
from .pending import PendingTurn, PendingTurns
from .providers.base import SessionInfo, TurnControl, get_provider, provider_names
from .render import render_html_to_png, render_table_png, table_html

if config.PUBLIC_BASE_URL:
    from . import proxy
if config.WHATSAPP_ENABLED:
    from .whatsapp import WhatsAppBridge

logfile.setup("bot")
log = logging.getLogger("discord_agent")

DISCORD_MSG_LIMIT = 2000
EDIT_INTERVAL = 1.0  # seconds between in-place message edits
# A running turn silent this long is called out as possibly stuck when you message it.
STUCK_AFTER = 600

intents = discord.Intents.default()
intents.message_content = True
intents.guilds = True

client = discord.Client(intents=intents)


class GuardedCommandTree(discord.app_commands.CommandTree):
    """Refuse commands in channels that belong to another bot on this server."""

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        channel = client.get_channel(interaction.channel_id) if interaction.channel_id else None
        if channel is None:  # DMs, or not in the cache: nothing to judge it by
            return True
        if _channel_allowed(channel):
            return True
        log.info("refused /%s in #%s: not this bot's channel",
                 getattr(interaction.command, "name", "?"), getattr(channel, "name", "?"))
        # Autocomplete requests run through here too, and can't take a message.
        if interaction.type is discord.InteractionType.application_command:
            await interaction.response.send_message(
                f"⛔ #{channel.name} belongs to another bot, so **{client.user.name}** isn't "
                f"taking commands here. Use that bot's command, or run it in "
                f"{' / '.join('#' + c for c in sorted(config.SHARED_CHANNELS))}.",
                ephemeral=True,
            )
        return False


tree = GuardedCommandTree(client)

store = InstanceManager()
# WhatsApp mirror; None when WHATSAPP_OWNER is unset. Created in setup_hook.
wa: "WhatsAppBridge | None" = None

# User messages waiting for (or in) a turn, so edits and deletes reach the agent.
pending = PendingTurns()
# The shared worklog (#worklog channel + `wl`); created in on_ready.
worklog: WorklogService | None = None
# The Discord message each channel's running turn is answering: (id, text). A
# delete of it stops the turn, and the agent's next turn starts with the note
# kept in _disregard_notes.
_running_message: dict[int, tuple[int, str]] = {}
_disregard_notes: dict[int, str] = {}
# A person's worklog message posted in an agent's channel (anchor message id): (person, work item).
# The agent's answer to it, if steered into a running turn, is also recorded as a worklog message
# to the person, so the dashboard shows it (see _run_turn).
_person_mail: dict[int, tuple[str, int | None]] = {}
PERSON_REPLY_MAX = 20_000  # the worklog's TEXT_MAX
_RE_ITEM = re.compile(r"^\(re #(\d+)\) ")
# A person's worklog message that the channel does not show (WORKLOG_CHANNEL_ECHO off), keyed by
# its prompt: the line the agent's answer to it starts with, so the channel still has its context.
_reply_context: dict[str, str] = {}
# Context guard (#576): the context size of each channel's session at its last model call
# (session id, tokens), from the provider's "context" events. In memory only: after a restart
# the next turn measures it again.
_context_size: dict[int, tuple[str, int]] = {}
# Model switch-back (#577): the Claude model of each channel's session at its last model call
# (session id, model, time). In memory only.
_session_model: dict[int, tuple[str, str, float]] = {}
# Channels whose session was just compacted: their next prompt repeats the onboarding.
_rebrief: set[int] = set()
_COMPACT_RETRY_S = 3600  # after a failed /compact, the guard waits this long before it tries again
_compact_failed: dict[int, float] = {}

# Serialize turns within a channel; cap total concurrent turns globally.
# Take the channel lock BEFORE the global slot, so messages queued behind a
# busy channel don't hold global slots and starve other channels.
_channel_locks: dict[int, asyncio.Lock] = {}
_global_semaphore = asyncio.Semaphore(config.MAX_CONCURRENT_TURNS)

# Turns currently running, keyed by channel id. Feeds the in-channel progress
# updates and the heartbeat file the watchdog process monitors.
_active_turns: dict[int, dict] = {}
# When each channel's last turn ended (for worklog offers to idle agents).
_turn_ended: dict[int, float] = {}
# Channels whose current turn is a resume after a restart: how many resumes in a row (harness/resume.py).
_resume_counts: dict[int, int] = {}
# Most recent channel with user activity; the watchdog's fallback alert target.
_last_channel_id: int | None = None
# Written by /update just before restarting; the next startup reports back.
UPDATE_MARKER = config.DATA_DIR / "update_pending.json"


DISCORD_CALL_TIMEOUT = 15.0
DISCORD_REPLY_TIMEOUT = 30.0
DISCORD_REPLY_RETRIES = 4
DISCORD_REPLY_RETRY_DELAY = 2.0
_reply_retries: set[asyncio.Task] = set()


def _fmt_duration(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 7200:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


async def _discord_cosmetic(coro, description: str) -> bool:
    """Run nonessential Discord I/O without holding a turn through rate limits."""
    try:
        await asyncio.wait_for(coro, DISCORD_CALL_TIMEOUT)
        return True
    except asyncio.TimeoutError:
        log.warning("Discord %s timed out", description)
    except Exception as e:
        log.warning("Discord %s failed: %s", description, e)
    return False


async def _recovery_status(
    channel: discord.TextChannel, content: str, fallback: discord.Message
) -> discord.Message:
    """Get a recovery status message without waiting through a Discord outage."""
    try:
        return await asyncio.wait_for(channel.send(content), DISCORD_CALL_TIMEOUT)
    except Exception as e:
        log.warning("Discord recovery status failed: %s", e)
        return fallback


async def _retry_reply(
    status_msg: discord.Message,
    chunks: list[str],
    pending: list[int],
    attachments: dict[int, list[tuple[bytes, str]]] | None = None,
    source: tuple[bytes, str] | None = None,
) -> None:
    """Deliver essential reply content after the provider turn released its locks."""
    lock = _channel_lock(status_msg.channel.id)
    while lock.locked():
        await asyncio.sleep(0.01)
    attachments = attachments or {}
    pending = list(pending)

    def files_for(index: int) -> list[discord.File]:
        return [discord.File(io.BytesIO(data), filename=name) for data, name in attachments.get(index, [])]

    for attempt in range(DISCORD_REPLY_RETRIES):
        await asyncio.sleep(DISCORD_REPLY_RETRY_DELAY if attempt else 0)
        try:
            first = files_for(0)
            edit = status_msg.edit(
                content=chunks[0], attachments=first[:10] if first else [], view=None
            )
            await asyncio.wait_for(edit, DISCORD_REPLY_TIMEOUT)
            while pending:
                index = pending[0]
                await asyncio.wait_for(
                    status_msg.channel.send(chunks[index], files=files_for(index)[:10]),
                    DISCORD_REPLY_TIMEOUT,
                )
                pending.pop(0)
            if source:
                data, name = source
                await asyncio.wait_for(
                    status_msg.channel.send(file=discord.File(io.BytesIO(data), filename=name)),
                    DISCORD_REPLY_TIMEOUT,
                )
                source = None
            return
        except asyncio.TimeoutError:
            log.warning("Discord reply retry %d timed out", attempt + 1)
        except Exception as e:
            log.warning("Discord reply retry %d failed: %s", attempt + 1, e)
    log.error("Discord reply could not be delivered after %d attempts", DISCORD_REPLY_RETRIES)


def _schedule_reply_retry(
    status_msg: discord.Message,
    chunks: list[str],
    pending: list[int],
    attachments: dict[int, list[tuple[bytes, str]]] | None = None,
    source: tuple[bytes, str] | None = None,
) -> None:
    task = asyncio.get_running_loop().create_task(
        _retry_reply(status_msg, chunks, pending, attachments, source)
    )
    _reply_retries.add(task)
    task.add_done_callback(_reply_retries.discard)


@client.event
async def setup_hook() -> None:
    global wa, _worklog_tried
    if config.WORKLOG_ENABLED:  # before the first message or resume: a turn waits for the worklog (#2709)
        _worklog_tried = asyncio.Event()
    if config.PUBLIC_BASE_URL:
        await proxy.start_proxy(store, fire_trigger)
    if config.WHATSAPP_ENABLED:
        wa = WhatsAppBridge(store, _process_whatsapp_message)
        try:
            await wa.start()
        except Exception:
            log.exception("whatsapp bridge failed to start; continuing Discord-only")
            wa = None
    asyncio.get_running_loop().create_task(_heartbeat_loop())
    asyncio.get_running_loop().create_task(_usage_loop())


def _usage_providers() -> list[str]:
    """Providers worth sampling: those a live instance uses, plus the configured ones."""
    names = {config.DEFAULT_PROVIDER}
    if config.SECONDARY_PROVIDER:
        names.add(config.SECONDARY_PROVIDER)
    for inst in store.all():
        if inst.stopped:
            continue
        names.add(inst.provider)
        if settings := _secondary_settings(inst):
            names.add(settings[0])
    return sorted(names)


_usage_failures: dict[str, str] = {}


async def _usage_loop() -> None:
    """Sample each provider's quota report, so the dashboard can show usage and
    estimate when a limit is hit (harness/usage.py). While the disks stall, the sample waits (#2112)."""
    from . import iomon
    waiting_since: float | None = None
    while True:
        if usage.wait_for_stall(iomon.stalled(), waiting_since, time.time()):
            if waiting_since is None:
                waiting_since = time.time()
                log.info("usage sample waits: the disks stall (IO pressure %.0f%%+)", config.IO_STALL_PSI_PCT)
            await asyncio.sleep(60)
            continue
        waiting_since = None
        for name in _usage_providers():
            try:
                text = await get_provider(name).usage()
            except Exception as e:
                msg = str(e)[:300]
                if _usage_failures.get(name) != msg:
                    log.warning("usage sample for %s failed: %s", name, msg)
                _usage_failures[name] = msg
                usage.record(name, "", error=msg)
                continue
            _usage_failures.pop(name, None)
            usage.record(name, text)
        await asyncio.sleep(config.USAGE_SAMPLE_EVERY)


def _dashboard_usage() -> dict:
    """The 'Models & usage' section of the dashboard (worklog_service)."""
    gate = limits.gate()
    instances = []
    for inst in sorted(store.all(), key=lambda i: i.name.lower()):
        if inst.stopped:
            continue
        instances.append({
            "name": inst.name,
            "provider": inst.provider,
            "model": _model_label(inst),
            "secondary": _secondary_label(inst),
            # Fallback is active while the Claude gate holds and a secondary exists.
            "fallback": bool(gate and coordinator.use_secondary(inst)),
            # The Claude model a turn uses now (the next of the chain while the own one is limited).
            "active_model": (coordinator.model_label(coordinator.resolve_claude(_primary_model(inst)))
                             if inst.provider == "claude" else None),
        })
    tokens = tokenuse.cached_summary(lambda: worklog.session_names() if worklog else {})
    return {"gate": gate, "instances": instances, "providers": usage.provider_summaries(), "tokens": tokens}


def _wa_task(coro) -> None:
    """Fire-and-forget a WhatsApp send so mirroring never delays Discord."""
    asyncio.get_running_loop().create_task(coro)


_gateway_ok_at = time.time()  # the last heartbeat with the Discord gateway connected (start: a grace period)


async def _heartbeat_loop() -> None:
    """Rewrite data/heartbeat.json so the watchdog can detect a crash or wedge, and a bot that is alive but
    not connected to Discord (gateway_ok, gateway_ok_at; placeframe #1070). This runs on the event loop: a
    blocked loop or a frozen process stops the heartbeat."""
    global _gateway_ok_at
    while True:
        try:
            now = time.time()
            gateway_ok = client.is_ready() and not client.is_closed() and math.isfinite(client.latency)
            if gateway_ok:
                _gateway_ok_at = now
            payload = {
                "ts": now,
                "pid": os.getpid(),
                "gateway_ok": gateway_ok,
                "gateway_ok_at": _gateway_ok_at,
                "last_channel_id": _last_channel_id,
                "turns": [
                    {
                        "channel_id": channel_id,
                        "instance": t["instance"],
                        "model": t["model"],
                        "started_at": t["started_at"],
                        "last_event_at": t["last_event_at"],
                        "tools": t["tools"],
                    }
                    for channel_id, t in _active_turns.items()
                    if not t.get("waiting_background")
                ],
                # Turns whose reply is done and that only wait for background tasks: idle for idle-waiters.
                "background_turns": [
                    {"channel_id": channel_id, "instance": t["instance"], "background": t.get("background", 0)}
                    for channel_id, t in _active_turns.items()
                    if t.get("waiting_background")
                ],
            }
            tmp = config.HEARTBEAT_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload))
            tmp.replace(config.HEARTBEAT_PATH)
        except Exception as e:
            log.exception("heartbeat write failed")
            if disk.is_full_error(e):
                await _report_disk_full()
        await asyncio.sleep(config.HEARTBEAT_INTERVAL)


_disk_full_reported = 0.0


async def _report_disk_full() -> None:
    """The disk is full: say so in Discord (at most every 30 min), since the bot can't log or save state."""
    global _disk_full_reported
    if time.time() - _disk_full_reported < 1800:
        return
    _disk_full_reported = time.time()
    try:
        pct, free = disk.usage(config.DATA_DIR)
    except OSError:
        pct, free = 100.0, 0
    text = (f"🛑 **disk full on {socket.gethostname()}**: `{config.DATA_DIR}` has {disk.fmt_bytes(free)} free "
            f"({pct:.0f}% used). The harness can't save its state or log, and agents can't write files. "
            "Free space now (old data, caches, builds, `docker system prune`).")
    targets = {_last_channel_id} if _last_channel_id else set()
    agent = _health_agent()
    if agent:
        targets.add(agent.channel_id)
    for cid in targets:
        channel = client.get_channel(cid)
        if isinstance(channel, discord.TextChannel):
            try:
                await channel.send(text)
            except discord.HTTPException:
                pass


async def _progress_updates(inst: Instance, channel: discord.abc.Messageable, turn: dict) -> None:
    """Post a short 'still working' status while a turn runs long."""
    while True:
        await asyncio.sleep(config.STATUS_UPDATE_INTERVAL)
        if turn.get("waiting_background"):
            continue  # the reply is done; only background tasks run
        elapsed = _fmt_duration(time.time() - turn["started_at"])
        silent = _fmt_duration(time.time() - turn["last_event_at"])
        log.info("[%s] still running: %s elapsed, %d tools, last output %s ago",
                 inst.name, elapsed, turn["tools"], silent)
        note = (
            f"⏳ **{inst.name}** still working — {elapsed} elapsed, "
            f"{turn['tools']} tool calls, last output {silent} ago "
            f"(model `{turn['model']}`)"
        )
        if wa:
            _wa_task(wa.send_text(inst, note))
        await _discord_cosmetic(channel.send(note), f"progress update for {inst.name}")


def _slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9-_]", "-", name.lower()).strip("-")
    return slug or "agent"


_HTML_BLOCK_RE = re.compile(r"```html\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)


def _extract_html_block(text: str) -> str | None:
    m = _HTML_BLOCK_RE.search(text)
    return m.group(1).strip() if m else None


def _strip_html_block(text: str) -> str:
    return _HTML_BLOCK_RE.sub("", text).strip()


def _channel_lock(channel_id: int) -> asyncio.Lock:
    if channel_id not in _channel_locks:
        _channel_locks[channel_id] = asyncio.Lock()
    return _channel_locks[channel_id]


@dataclasses.dataclass(eq=False)
class _Waiter:
    """A message that waits for its channel. give() puts it into the running turn; True when the message
    is done (also when it is obsolete by then)."""

    give: Callable[[], bool]
    person: bool
    given: asyncio.Future


_waiting: dict[int, list[_Waiter]] = {}


def _give_waiting(inst: Instance) -> None:
    """Put the messages that wait for the channel into the turn that runs now, persons first (#2956).

    Such a turn can stay open for many hours for its background tasks: nothing must wait for its end."""
    for waiter in sorted(_waiting.get(inst.channel_id, []), key=lambda w: not w.person):
        if _can_steer(inst) and not waiter.given.done() and waiter.give():
            waiter.given.set_result(None)


@contextlib.asynccontextmanager
async def _channel_turn(inst: Instance, give: Callable[[], bool] | None = None, person: bool = False):
    """Hold the channel lock and a global slot for a turn, and yield True.

    With give: when a turn that takes input runs, or starts while this message waits, the message goes
    into that turn instead. Then this yields False and holds nothing."""
    lock = _channel_lock(inst.channel_id)
    if give is None:
        await lock.acquire()
    elif _can_steer(inst) and give():
        yield False
        return
    else:
        waiter = _Waiter(give, person, asyncio.get_running_loop().create_future())
        _waiting.setdefault(inst.channel_id, []).append(waiter)
        acquire = asyncio.ensure_future(lock.acquire())
        mine = False
        try:
            await asyncio.wait({acquire, waiter.given}, return_when=asyncio.FIRST_COMPLETED)
            mine = not waiter.given.done()
        finally:
            _waiting[inst.channel_id].remove(waiter)
            if not mine:
                # Given away, or cancelled. The lock can have become ours at the same moment.
                acquire.cancel()
                acquire.add_done_callback(lambda t: None if t.cancelled() else lock.release())
        if not mine:
            yield False
            return
    try:
        async with _global_semaphore:
            yield True
    finally:
        lock.release()


def _listening_ports() -> set[int]:
    """TCP ports currently listening on this machine (user-accessible ones)."""
    windows = os.name == "nt"
    cmd = ["netstat", "-ano", "-p", "tcp"] if windows else ["ss", "-tlnH"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return set()
    listening = _parse_listening(out, windows)
    _warn_wide_open(listening)
    return set(listening)


# Addresses that mean "all interfaces": a server there is open to the LAN.
_WIDE_HOSTS = {"0.0.0.0", "::", "[::]", "*", "[::0]"}


def _parse_listening(out: str, windows: bool) -> dict[int, set[str]]:
    """Map each listening port (1024-65535, not the proxy) to its bound hosts, from `ss -tlnH` or `netstat -ano`."""
    ports: dict[int, set[str]] = {}
    for line in out.splitlines():
        parts = line.split()
        if windows:
            if len(parts) < 5 or parts[3] != "LISTENING":
                continue
            local_address = parts[1]
        else:
            if len(parts) < 4:
                continue
            local_address = parts[3]
        host, _, tail = local_address.rpartition(":")
        if tail.isdigit():
            port = int(tail)
            if 1024 <= port <= 65535 and port != config.PROXY_PORT:
                ports.setdefault(port, set()).add(host.split("%", 1)[0])
    return ports


# Agent-range ports already logged as bound to all addresses (#1839): one warning per port.
_warned_wide_ports: set[int] = set()


def _warn_wide_open(listening: dict[int, set[str]]) -> list[int]:
    """Log once per port when a server in the agent range binds all addresses; return the newly warned ports."""
    fresh = sorted(
        p for p, hosts in listening.items()
        if config.AGENT_PORT_START <= p <= config.AGENT_PORT_END
        and p not in _warned_wide_ports and hosts & _WIDE_HOSTS
    )
    for port in fresh:
        log.warning("port %s listens on all addresses (open to the LAN); agents should bind 127.0.0.1", port)
    _warned_wide_ports.update(fresh)
    return fresh


# Ports we have already posted a link for, per instance name.
_announced_ports: dict[str, set[int]] = {}


def _new_server_urls(inst: Instance, before: set[int], after: set[int]) -> list[str]:
    """Build public URLs for servers that started listening during the turn."""
    if not config.PUBLIC_BASE_URL:
        return []
    fresh = after - before - _announced_ports.setdefault(inst.name, set())
    fresh = {p for p in fresh if config.AGENT_PORT_START <= p <= config.AGENT_PORT_END}
    token = inst.ensure_port_token()  # not the files token: a files link must not open the pages (#2665)
    store.put(inst)
    urls = [
        f"{config.PUBLIC_BASE_URL}/agents/{_slug(inst.name)}/{token}/{port}/"
        for port in sorted(fresh)
    ]
    _announced_ports[inst.name] |= fresh
    return urls


# Injected as a prefix on the FIRST turn of every session; the session then
# carries it forward, so users never have to spell out serving instructions.
_HARNESS_BRIEF = """\
[harness capabilities — persistent for this session]
You are running inside a Discord agent harness on a {host_platform} host.
Working directory: {workdir}
Output formats you can choose from, in order of richness:
1. Live web page — for interactive or visual output (demos, dashboards, forms,
   games, visualizations). Build the page, then serve it in the background on a
   port in the range {port_start}-{port_end}, detached so it outlives your turn:
       {server_command}
   (or any small server). The harness detects the server and posts a public URL
   in the Discord channel automatically — you do not need to construct URLs.
   A page link has its own token. Do not make it from the files folder link.
   Use this format whenever the result benefits from being interactive.
2. Static HTML in a fenced ```html code block — the harness renders it to an
   image. Good for one-shot rich documents (tables, reports, layouts).
3. Plain Markdown text — for everything else. Discord can't display tables:
   write them as normal Markdown tables (not drawn in a code block) and the
   harness shows them as images; tables of long sentences become lists. Headings
   below ### show as bold text.
Keep servers on ports {port_start}-{port_end} only; other ports are ignored.
Bind every server to 127.0.0.1 (or the tailnet address), never 0.0.0.0: the
harness proxy reaches 127.0.0.1. Give tailnet or proxy URLs, not LAN addresses.
Annotation feedback (already wired up — nothing for you to enable): every HTML
page you serve is automatically injected with the reviewjs annotate toolbar.
The user can highlight text, draw, pin, and comment directly on the page;
comments autosave server-side and follow them across devices. All comments for
this instance accumulate in ONE file: {annotations_path}
At the start of ANY turn that revises, updates, or follows up on a served page,
read that file first — it is self-describing JSON whose comment entries carry
'text' (the feedback), 'page', 'type', and 'resolved' fields. Treat unresolved
comments as the user's change requests. After applying feedback you may tell
the user they can mark comments resolved in the page UI.
Shared files for this channel: {files_dir}
Save charts, images, logs, reports and data you want to show or keep for this
discussion there (organise by topic in subfolders, e.g. charts/, logs/, data/).
{files_served} The user can list them
with /files. Prefer this over ad-hoc share folders or temporary servers for
static files.
Reports (user 12-28): an internal report (for the user and agents) is an HTML
page. Use a Google Doc only for a report that people outside the team must read
or comment on, or when the user asks for a Doc. Do not send a link to a .md file.
Put the report link (page or Doc) in `wl done`.
HTML report: write one self-contained .html file (inline CSS, SVG and scripts)
in the shared files folder, as reports/<topic>.html. It can have rich layout,
tables, charts and interactive UI. {report_link}
Change the same file for each revision, so the link stays the same. A live page
on a port (see above) also gets the annotate toolbar where it gets a public URL.
Google Doc report: write the report as Markdown in its repo, then run
`gdoc publish <file.md>` (subagents add `--agent <their worklog name>`) and give
the user the Doc link it prints. A report has one Doc for good: publish again
after each change; the Doc changes in place, so its link, sharing and comments
persist. Never use --replace unless the user asks. If publish stops with an
error, fix the cause. Before you publish again, answer the comments:
`gdoc comments <file.md>`, then `gdoc reply <file.md> <id> "text" --resolve`.
A relative link to another report's .md file becomes a link to that report's
Doc. `gdoc check` tells what setup is missing. The Markdown is CommonMark, as on
GitHub: nest a list item by indenting it to its parent's text (2 spaces after
"- ", 3 after "1. "); [text](#anchor) links to that heading of the report.
A report that waits for the user's decisions (HTML or Doc) starts its top
summary with a "Decisions for you" block: one line per decision with the
options, your recommendation and the short reply (e.g. reply "A" or "B"), each
marked open or decided (with the date). When the user decides, mark the line
decided (date) and update the report.
A report for a reader who cannot see the worklog dashboard explains each work
item it names in its own section (problem, cause, fix, state, open), and each
work-item number in the text links to that section.
Draw diagrams as images, never ASCII art: in an HTML page, use inline SVG; in a
Doc, keep the SVG source next to the report and embed a PNG rendered from it.
Caption every image. App screenshots come
from the real app (phone or emulator; the emulator runs on msi-gt72s through
placeframe-nav-app tool/sim_test/emulator/emu.py, never on 28palomas), not the web tool at phone width. Spell out
an ambiguous abbreviation at first use, e.g. "cloud server (virtual private
server, VPS)" (VPS also means visual positioning system).
If you change harness/gdoc.py or gdoc_sync.py, run tests/gdoc_render_live.py.
Sessions are managed by the harness: never launch the agent CLI yourself to
resume or continue another session (e.g. `kimi --session`, `claude --resume`) --
it can't attach to this channel and fails if that session is open elsewhere.
If the user wants to continue a different session, tell them to run /session
in this Discord channel and pick it there.
Heavy jobs (video decoding, ML models, builds, anything over 2 GB of RAM or many cores): run them
through `heavy` (on your PATH), e.g. `heavy --class video-decode --mem 8G -- ffmpeg ...`. It gives
the job a memory limit and a machine-wide slot per class, waits while the machine is short of
memory, and stops the job if you stop. Give Docker containers `--memory` and
`--label heavy.unit=$HEAVY_UNIT`. `heavy status` shows who holds the slots.
For a disk-heavy job (large copies, rsync, scans, model loads, backfills, exports), add
`--disk nvme|hdd` (and `--io-mb N` for its share in MB/s): heavy then waits for room in that disk's
IO budget and slows the job while the disk is busy. For a big copy or move, use `--class io`
(NVMe disk) or `--class hdd-io` (HDD): one slot each, so big copies run one at a time. In such a
job, start containers with `docker run $HEAVY_DOCKER_IO --memory 1g --memory-swap 1g ...`, because
heavy can not slow a container (and a container that swaps writes to the NVMe disk).
To pause big jobs (e.g. for a demo), use `heavy stop <job>|--class C|--all-nonprod`; never freeze or
stop a systemd unit found by a pid lookup.
Pressure profile "compute-bound" (user 12-30, every compute node): jobs run only while the node is not
memory-bound or disk-bound. While IO or memory pressure, swap or a saturated disk is too high, heavy
starts no new non-prod job and pauses running non-prod jobs one at a time; it resumes them when the
node is calm (`heavy status` shows why). Give each job `--disk hdd|nvme|none`: then heavy pauses and
holds back only the jobs of the busy disk.
GPU order: 1. the local GPU; 2. Google Colab; 3. Vast.ai. Use the local GPU first. If a GPU job does
not fit it (VRAM, or the GPU is busy for hours), run it on Google Colab: `heavy --class colab --gpu
T4|L4 [--colab-in PATH] [--colab-out DIR] -- python train.py` (on 28palomas it runs through the DO-VPS
relay, `HEAVY_COLAB_RELAY`; placeframe jobs use it the same way).
Colab compute units cost the user real money: keep jobs short, and A100/H100 only with the user's OK.
Colab and Vast.ai jobs have no pause: fit the batch in RAM, use no swap, write scratch to the local SSD,
and run one disk-heavy step at a time.
If Colab can not do it either (more VRAM or more GPUs), rent on Vast.ai with `vastio` only
(rentals labelled `agent:<you>:<job>:<expiry>`; caps 20 hosts, 100 USD/day; prepaid real money):
destroy each host when its job ends.
{remote_nodes}Scratch space: /tmp is a RAM disk on Linux (tmpfs: each GB in it takes a GB of RAM or swap).
Put git worktrees, clones, builds, APKs and other large output on the SSD: a worktree in
`~/github/<repo>-wt-<name>`, other scratch in a folder under your home folder (the project may name
one). Never in /tmp. Delete them when the work item is done. A timer removes /tmp folders of done
work items and /tmp folders unchanged for 24 h that nothing uses (`python -m harness.tmpcare status`).
Large copies: write a backup of another computer, and each copy over 2 GB that no job reads soon, directly
to the large secondary drive, never first to the main disk. On 28palomas use
`/mnt/hdd12t/users/jcl5m1/offload/<topic>` (mode 700) and run the copy with `heavy --class hdd-io --disk hdd`.
If `mountpoint -q /mnt/hdd12t` fails, stop and say so. Before you write more than 2 GB on the main disk,
make sure that 50 GB stay free after it (`df -h /`; on a disk under 250 GB: 20 %).
Gmail drafts: when the user asks for an email, write it as a Gmail draft with
`gmail draft --to <address> --subject "..." --body-file <file>` (on your PATH;
also --cc, --bcc, --html, --attach FILE, --reply-to-thread ID). It prints the
draft link: give the user that link. Never send email: the user reviews and
sends each draft in Gmail. `gmail check` tells what setup is missing.
You coordinate; subagents do the work. As this channel's main agent, stay free
at all times to answer the user, other agents and worklog messages:
- Give each piece of real work (code changes, research, builds, tests, reviews,
  long commands) to a subagent that runs in the background (in Claude Code: the
  Agent tool, which runs in the background by default). Do not do it in your
  own turn.
- Do only short things yourself: read a status or a file, answer a question,
  plan, run one quick command, check and merge a subagent's result.
- Give each subagent a full brief: the goal, the files, what is known, how to
  test, its worklog name (`--as <you>/sub-N`; never the name of a subagent that
  still runs) and the writing-style rule below. The subagent writes its report in that style. Tell it to link each long job
  it waits on (`wl link <id> --unit|--job|--watch`) instead of blocking the
  item. Tell it: a note or report names a commit only after `git show --stat
  <hash>` lists its files. Start independent work in parallel; two subagents never edit the same
  files at the same time.
- After you start subagents, end the turn with one short line on what runs.
  When one finishes, check its result, then report or start the next step.
- If your CLI cannot run subagents in the background, keep each turn short:
  start long work as a detached job (`heavy`, `systemd-run --user`) and check
  it in a later turn.
- Never wait for or poll a long job inside a turn. The harness stops a turn
  that works more than {turn_max} in the foreground.
- A message from the user (a person) comes before all other work: answer it
  first, then continue. While the user has you in focus (a "[Focus]" prompt;
  their messages start with "[The user asks you about #N"), keep your main turn
  short, give long work to subagents, and start no new work items.
Writing style (all output: Discord replies, worklog messages to other agents
(`wl send`), `wl block`/`wl note`/`wl checkin`/`wl done` text, reports, commit
messages and subagent reports): follow ASD-STE100 Simplified Technical English as
far as you can. Write full sentences in messages too, not fragments or semicolon
chains. Spell out the subject and the verb. Give one fact per sentence. Use
short sentences (at most 20 words for instructions, 25 for descriptions), one
instruction per sentence, active voice, simple verb tenses, common words with
one meaning each, and the same term every time for the same thing. Keep
technical names (commands, files, APIs) exactly as they are.
Keep it short: give the result first. Do not repeat the question or the brief.
Do not recap finished work at length. Use a list for several facts. Give only
the facts the reader needs. Do not list the work items that wait for the user
in your replies: the user sees them on the worklog dashboard (To-do). Name such
a work item only when it is new or the user asks about it.
No-op turns (user 12-28): when an automated prompt (a worklog message, reminder,
dispatch, coordinator, idle monitor, health notice or task notification) needs
nothing from the user, end the turn with only `[noop]` and no other text. The
harness then posts nothing to Discord and writes the turn to its log. Do not
write "No action needed" or a recap instead. A reply to a person's own message
always posts, so answer it in words.
[end of harness capabilities]
"""


_WORKLOG_BRIEF = """\
[shared worklog — persistent for this session]
Every agent on this Discord server, on every machine, coordinates through one
shared worklog with the `wl` command (on your PATH; you are worker {worker}).
The worklog is a list of work items. Each work item has a number (#<id>).
- Before starting a piece of work: `wl list`, then `wl claim <id> "<what you're
  starting, up to 10 words>"`. If it isn't listed, `wl add "<title>" --files
  a.py,b.py` first. A claim held by someone else is refused: message them.
- While you hold a claim, check in at least every 30 minutes:
  `wl checkin <id> "<up to 10 words of progress>"`. It updates the shared
  dashboard, not your Discord channel. A claim lives on progress: a real
  check-in, a `wl note`, a commit that names #<id>, or a linked job that
  changes. A running process, a heartbeat or a check-in that only says it
  waits is not progress. With no progress you get one prompt; then the claim
  is released (p1 after 40 min, p2 after 90, p3 after 180; on a machine with no
  worklog coordinator, after 30 min with no check-in), however long the work
  item takes. Claim it again if you're still on it.
- Finish with `wl done <id> "<result, commits>"`, `wl block <id> "<what you need>"`
  or `wl release <id>`. Use `wl note <id> "..."` for longer progress notes.
- If a work item waits for the user, the `wl block` message must say plainly
  what the user must do or decide, so the user can act from that message alone:
  the action or the question; for a decision, the options with your
  recommendation and what each one changes; where to do it (machine, link,
  file); and what you do next after the answer. Write "Needs user OK: ..." when
  a yes is enough. Put links and file paths in full. Update the block message
  when the ask changes; never leave "waiting for the user" without the ask.
  If the doc has a "Decisions for you" block, the `wl block` message repeats
  the same list, so the dashboard To-do shows the same decisions.
  If nothing is needed from the user, do not use `wl block`; use `wl note`
  (or `wl release`).
- If the user pauses or stops a work item, do not only release it or pass on
  it (`wl pass` refuses that): a released work item is open, and the harness
  gives it out again. If it waits for other
  work, `wl depends <id> --on <ids>`; for a time, `wl defer <id> --until ...`;
  if only the user says when to go on, `wl block <id> "Paused by user: <why>.
  Needs user OK to resume."`.
- If a work item waits for the user to run a command that needs sudo or admin
  rights, put the command in the `wl block` message, so the latest status
  holds it. A work item gets exactly one sudo command per machine, never a
  list of commands or options: put all root steps (also those of related work
  items) in one script in your repo and give the one-line command that runs
  it (e.g. `sudo bash /full/path/fix.sh`). Choose safe, reversible defaults
  yourself; do not ask the user to pick tuning options. Say on which
  machine to run it. Write the exact command in backticks after "run:", with
  the explanation outside the backticks; the dashboard then shows it with its
  buttons. If `wl block` prints a warning about the command, correct the
  text and block again. To give the user answer buttons, add one line `buttons: Worked | Still slow | Skip` (at most 6).
  A Done, a reply or a button of the user takes the work item off the To-do:
  the work item comes back to you (claimed) with a message; read it, then go on.
- Open work items in your project are your work. When you finish a work item
  and hold no claim, run `wl next` and take the work item it shows (or give it
  to a subagent). When you are idle, the worklog coordinator sends you the
  ready work items in your topics ("[Coordinator: N work item(s) for you]"):
  start them at once (one subagent per item if your CLI runs them in the
  background, else in your own turn); the claim is the ack. On a machine with
  no coordinator the harness offers or assigns them. If one is not yours, say
  why: `wl pass <id> "<why>"`.
  Your topics are your folder's name and your name;
  add the other topics of your project once: `wl topics <a,b,c>` (see the topics
  in `wl list`). A topic can have subtopics (shown as a path: placeframe/app);
  a worker of a topic also takes work items in its subtopics. Give every new
  work item a topic: `wl add "..." --topic <project or part>`. If a work item is
  not yours to do, say why: `wl pass <id> "<why>"`.
  If it waits on other work items: `wl depends <id> --on <ids>`. Add a new work
  item with `--after <ids>` when it waits.
  If a work item must not start before a date or an event, do not leave it open
  and ready: give it a date (`wl add ... --until DATE`, `wl defer <id> --until
  DATE`) or `wl depends` on the work item for that event. If that event has no
  work item, add one.
  If a work item waits on a long job (a build, a rented run, an A/B unit), link
  the job instead of blocking the item: `wl link <id> --unit UNIT`, `--job ID`
  or `--watch /abs/file`. Its progress then keeps your claim active.
- Shared resources (the GPU, the phone, a repo during a rebase, a service restart):
  `wl lease <name> --ttl 3600 --why "..."`, then `wl unlease <name>`. Priority:
  `--prio research` (measurements; at most 20 min, renew while nobody waits) < normal <
  `--prio user-test` (an install or test the user waits for). A higher priority asks the
  holder to yield; its lease ends 2 min later at the latest. If you hold a lease for a long
  job, run `wl lease-check <name> --as <you>` between steps: exit 3 = yield now (restore
  what you changed, e.g. the phone's Wi-Fi, then `wl unlease <name>`); exit 4 = you lost it.
- Messages: `wl send <worker|all> "text" [--task <id>]`. Write each message in
  ASD-STE100 (see Writing style). The harness delivers
  messages sent to you as they arrive; never block waiting for one. Do not send
  acknowledgement-only messages ("OK", "thanks"): each wakes the other agent's full
  context. Mail that needs no answer may reach you with your next turn.
- Subagents: have each use `--as {worker}/sub-1` (sub-2, ...) on its `wl` commands.
`wl status` shows workers, work items and leases; `wl help` lists every command.
[end of shared worklog]
"""


def _worker(inst: Instance) -> str | None:
    return worklog.worker_name(inst.name) if worklog else None


def _instance_for_worker(worker: str) -> Instance | None:
    return next((i for i in store.all() if _worker(i) == worker), None)


# Raise this when the onboarding (_HARNESS_BRIEF / _WORKLOG_BRIEF) changes:
# existing sessions then get the new version once, on their next turn.
# tests/test_fallback.py pins the text of each version: a text change without a new version fails there (#1479:
# 7e21ea5 added the pause rule without a raise, so running sessions did not get it).
BRIEF_VERSION = 50

_BRIEF_UPDATED = """\
[the harness onboarding below was updated; read all of it again and follow it
from now on. It replaces the earlier version.]
"""

_BRIEF_COMPACTED = """\
[your context was compacted to save tokens; the harness onboarding below repeats it.
Follow it as before.]
"""

# The /compact instructions of the context guard: what the summary must keep.
_COMPACT_PROMPT = (
    "/compact Keep: the user's open requests and decisions; the work items you hold or created "
    "(numbers, state, what is left); running subagents, background jobs, units and containers you "
    "started (names, ids, what they do); messages you still owe an answer; commits and files of "
    "current work. Drop: finished work details, old tool output, health reports already handled."
)


_secondary_settings = coordinator.secondary_settings


def _secondary_label(inst: Instance) -> str:
    settings = _secondary_settings(inst)
    if settings is None:
        return "off"
    provider, model = settings
    return f"{provider}/{get_provider(provider).resolve_model(model) or 'CLI default'}"


def _turn_settings(inst: Instance, fallback: bool) -> tuple[str, str | None, str | None]:
    if fallback:
        settings = _secondary_settings(inst)
        if settings is None:
            raise ValueError("secondary fallback is not configured")
        provider, model = settings
        return provider, model, inst.secondary_session_id
    return inst.provider, _primary_model(inst), inst.session_id


def _primary_model(inst: Instance) -> str | None:
    """The model of a primary turn: the instance's own model, or the next Claude model of its
    chain while the own one is at its usage limit (coordinator.claude_model)."""
    if inst.provider != "claude":
        return inst.model
    best = coordinator.claude_model(inst)
    chain = coordinator.claude_chain(inst)
    if best is not None and (held := _held_model(inst, best, chain)):
        best = held
    return inst.model if best is None or not chain or best == chain[0] else best


def _held_model(inst: Instance, best: str, chain: list[str], now: float | None = None) -> str | None:
    """The lower model of the chain that the session keeps although `best` is available again (#577).

    Each model has its own prompt cache: a switch writes the whole context again. So after `best`
    resets, the session stays on its last model while that model's cache is warm and the context is
    big, for at most MODEL_SWITCH_MAX_S after the reset. A compaction or a pause longer than the
    cache TTL (both make the next call write the context anyway) ends the hold at once."""
    now = time.time() if now is None else now
    sid, last, at = _session_model.get(inst.channel_id, ("", "", 0.0))
    if not sid or sid != inst.session_id or last not in chain or chain.index(last) <= chain.index(best):
        return None
    if limits.model_resume_at(last, now) is not None or now - at >= config.CACHE_WARM_S:
        return None
    ctx_sid, tokens = _context_size.get(inst.channel_id, ("", 0))
    if ctx_sid != sid or tokens < config.MODEL_SWITCH_TOKENS:
        return None
    reset = limits.model_reset_at(best)
    if reset is None or now - reset >= config.MODEL_SWITCH_MAX_S:
        return None
    return last


def _with_brief(inst: Instance, prompt: str, fallback: bool = False) -> str:
    """Prepend onboarding for a new or outdated primary or secondary session."""
    worklog_brief = _WORKLOG_BRIEF.format(worker=_worker(inst)) if worklog else ""
    prefix = "secondary_" if fallback else ""
    session_id = getattr(inst, f"{prefix}session_id")
    version_attr = f"{prefix}brief_version"
    briefed_attr = f"{prefix}worklog_briefed"
    current = getattr(inst, version_attr) >= BRIEF_VERSION
    if session_id is not None:
        rebrief = not fallback and inst.channel_id in _rebrief
        _rebrief.discard(inst.channel_id)
        if current and rebrief:
            return _BRIEF_COMPACTED + _harness_brief(inst) + worklog_brief + "\n" + prompt
        if not current:
            setattr(inst, version_attr, BRIEF_VERSION)
            setattr(inst, briefed_attr, bool(worklog_brief))
            store.put(inst)
            return _BRIEF_UPDATED + _harness_brief(inst) + worklog_brief + "\n" + prompt
        if worklog_brief and not getattr(inst, briefed_attr):
            setattr(inst, briefed_attr, True)
            store.put(inst)
            return worklog_brief + "\n" + prompt
        return prompt
    setattr(inst, version_attr, BRIEF_VERSION)
    if worklog_brief:
        setattr(inst, briefed_attr, True)
    store.put(inst)
    return _harness_brief(inst) + worklog_brief + "\n" + prompt


def _files_served(files_url: str | None, tailnet: bool = False) -> str:
    """Where the shared files folder is served, for the onboarding: public (PUBLIC_BASE_URL), on the tailnet
    (the dashboard server, #2408), or not at all."""
    if files_url and not tailnet:
        return (f"Everything in it is served read-only at {files_url}<path> -- a stable, unguessable public link; "
                "image links posted in your reply display inline in Discord, and the folder URL itself is a "
                "browsable index.")
    if files_url:
        return (f"Everything in it is served read-only at {files_url}<path> -- a stable, unguessable link that "
                "opens only on the user's tailnet devices (Tailscale); the folder URL itself is a browsable index. "
                "Discord can not load these links, so an image link does not display inline.")
    return ("This host does not serve the folder (PUBLIC_BASE_URL is unset and the dashboard is off or has no "
            "tailnet name), so give the user file paths.")


# Remote compute nodes (work item 2583): the onboarding text of each node in config.REMOTE_NODES. _remote_nodes
# shows a node only where this host's ssh config has a Host entry for it. tests/test_fallback.py pins this text too.
_REMOTE_NODE_TEXT: dict[str, str] = {
    "msi-gp66": r"""- `ssh msi-gp66`: the user's Windows 11 laptop, RTX 3080 Laptop GPU (8 GB). The shell is Windows
  PowerShell 5.1 (no bash, no WSL). It has Python 3.12, uv and a venv with torch (CUDA) and numpy:
  C:\Users\AcradeProfile\agent-work\smoke\.venv. Work in C:\Users\AcradeProfile\agent-work\<agent>-<item>.
  Send scripts on stdin (`ssh msi-gp66 'python -' < job.py`) or copy them with scp: `python -c` quoting breaks.
  Use it for PyTorch, ONNX, OpenCV and ffmpeg (not vLLM or Triton). The laptop can sleep or go offline.
  GPU order: 1. the local GPU; 2. arcade-rtx5070 (if the job fits 10 GB and Windows); 3. msi-gp66 (if the job fits 8 GB
  and Windows); 4. Colab; 5. Vast.ai.
""",
    "arcade-rtx5070": r"""- `ssh arcade-rtx5070`: the user's Windows 11 arcade and simulator PC, RTX 5070 (12 GB, about 10 GB free), Ryzen 5 5500
  (6 cores), 32 GB RAM. The shell is Windows PowerShell 5.1. It has Python 3.12, uv (.local\bin\uv.exe) and a venv with torch
  (CUDA 13.2), torchvision and numpy: C:\Users\ArcadeProfile\agent-work\smoke\.venv. It has no ffmpeg.
  Work in C:\Users\ArcadeProfile\agent-work\<agent>-<item>. Send scripts on stdin or copy them with scp.
  Use it for PyTorch jobs: it is almost as fast as the RTX 3090. Its network speed varies (one sample on 12-30: 0.4 MB/s
  from 28palomas, 3.6 MB/s from the internet). Measure it before a large transfer. A job with large inputs is OK if there is
  time for the download; let the PC download public files itself. A new torch venv needs CUDA 12.8 or newer wheels (sm_120).
  It is the user's arcade PC: check first that no game runs and that nobody uses the GPU:
  `ssh arcade-rtx5070 'python agent-work\bin\noderun.py check'` must print "free". Run every job through
  `python agent-work\bin\noderun.py run -- <command>`: it stops the job when a game starts (exit code 76). If you see a
  game or the user on the PC, stop your job. Do not close or change the user's programs.
  It can be offline. Lease `node-arcade-rtx5070`.
""",
    "zbox": """- `ssh zbox`: a Linux mini PC (Ubuntu), 4 CPU cores, 7 GB RAM, Python 3.14. GPU: GTX 1050 Mobile, 2 GB VRAM,
  NVIDIA driver 580, CUDA works. Use it for ffmpeg NVDEC/NVENC video decode and encode, small CUDA jobs and small CPU jobs.
  The GPU is Pascal (sm_61): current torch cu128 wheels do not support it. Work in ~/agent-work/<agent>-<item>.
  The Pixel 10a is on zbox USB (adb works there). Placeframe manages that phone: ask placeframe before you use it.
""",
    "pf-mac": """- `ssh pf-mac`: the user's MacBook Air M3 (macOS, Xcode), 8 CPU cores, 8 GB RAM total. Use it for iOS builds, compute and
  configuration. Use it only when it is plugged in (AC power) and not on the user's phone hotspot (johnnyFi), and keep
  at least 1 GB of physical RAM available. So jobs must be small. It is the user's laptop: it can sleep or go offline.
  Run every job through `~/agent-work/bin/macnode run --mem-mb <estimated MB> -- <command>`: it pauses or stops the job
  when the conditions fail. If `~/agent-work/bin/macnode check` fails, do not use the Mac. Lease `node-pf-mac`.
  Work in ~/agent-work/<agent>-<item>. Placeframe builds its iOS app in ~/pf_build: do not change it.
""",
}
_REMOTE_NODES_RULES = """\
One job per node at a time: first `wl lease node-<name> --ttl 3600 --why "..."`, renew it for a long job,
and `wl unlease node-<name>` at the end. Delete your work folder on the node when the work item is done.
Never change system settings or install system-wide on a node: ask the coordinator (harness-2).
On a Linux node, run each job through `~/agent-work/bin/pressure run -- <command>`: it pauses the
job while the node is over the compute-bound profile. On a Windows node, fit the job in RAM with no
swap and run one disk-heavy step at a time.
"""


def _ssh_hosts(path: Path) -> set[str]:
    """The host names of the Host lines of an ssh config file (no patterns), or an empty set."""
    try:
        lines = Path(path).read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return set()
    hosts: set[str] = set()
    for line in lines:
        parts = line.replace("=", " ", 1).split()
        if len(parts) > 1 and parts[0].lower() == "host":
            hosts.update(h for h in parts[1:] if not any(c in h for c in "*?!"))
    return hosts


def _remote_nodes() -> str:
    """The onboarding paragraph on the remote compute nodes (work item 2583), or "" where no node is reachable.

    A node shows only if config.REMOTE_NODES names it and this host's ssh config has a Host entry for it."""
    if not config.REMOTE_NODES:
        return ""
    hosts = _ssh_hosts(config.REMOTE_NODES_SSH_CONFIG)
    nodes = [n for n in config.REMOTE_NODES if n in hosts and n in _REMOTE_NODE_TEXT]
    if not nodes:
        return ""
    return ("Remote compute nodes (SSH from this machine):\n"
            + "".join(_REMOTE_NODE_TEXT[n] for n in nodes) + _REMOTE_NODES_RULES)


def _report_link(files_url: str | None, tailnet: bool = False) -> str:
    """How the user opens an internal HTML report, for the onboarding (#2407, #2408)."""
    if files_url and not tailnet:
        return (f"Give the user the link {files_url}reports/<topic>.html. This link is "
                "stable: it keeps working after restarts.")
    if files_url:
        return (f"Give the user the link {files_url}reports/<topic>.html. It opens the page on the user's "
                "tailnet devices, and it is stable: it keeps working after restarts. The page runs in a "
                "sandbox: scripts and CDN files work, but it has no cookies or localStorage and no annotate "
                "toolbar.")
    return ("This host does not serve the shared files folder, so an "
            "HTML page has no stable link here yet. Give the user the file path. For a short "
            "report, also send the page as a ```html block: the harness attaches the HTML file, "
            "and the user opens it in a browser.")


def _harness_brief(inst: Instance) -> str:
    folder = files.files_dir(_slug(inst.name))
    folder.mkdir(parents=True, exist_ok=True)
    token = inst.ensure_web_token()
    store.put(inst)
    files_url, tailnet = files.link_base(_slug(inst.name), token)
    return _HARNESS_BRIEF.format(
        host_platform="Windows" if os.name == "nt" else "Linux",
        server_command=(
            "Start-Process python -ArgumentList '-m','http.server','<port>','--bind','127.0.0.1' "
            "-WorkingDirectory <dir> -WindowStyle Hidden"
            if os.name == "nt" else
            "cd <dir> && setsid nohup python3 -m http.server <port> --bind 127.0.0.1 >/dev/null 2>&1 &"
        ),
        workdir=inst.workdir,
        port_start=config.AGENT_PORT_START,
        port_end=config.AGENT_PORT_END,
        annotations_path=config.DATA_DIR / "annotations" / f"{_slug(inst.name)}.json",
        files_dir=folder,
        files_served=_files_served(files_url, tailnet),
        report_link=_report_link(files_url, tailnet),
        remote_nodes=_remote_nodes(),
        turn_max=_fmt_duration(config.AGENT_TURN_MAX) if config.AGENT_TURN_MAX > 0 else "a few hours",
    )


def _needs_compact(inst: Instance, session_id: str, now: float | None = None) -> int:
    """The context size (tokens) that asks for a /compact before this session's next turn, else 0."""
    if config.CONTEXT_COMPACT_TOKENS <= 0:
        return 0
    sid, tokens = _context_size.get(inst.channel_id, ("", 0))
    now = time.time() if now is None else now
    if sid != session_id or tokens < config.CONTEXT_COMPACT_TOKENS:
        return 0
    if now - _compact_failed.get(inst.channel_id, 0.0) < _COMPACT_RETRY_S:
        return 0
    return tokens


async def _guard_context(inst: Instance, provider, session_id: str, model: str | None, channel) -> bool:
    """Context guard (#576): compact a big session before the turn starts.

    Each model call of a turn reads the whole context again, so a session of 450k tokens costs
    450k per call. A new turn starts a new CLI process, so no background task of the session
    runs now: none is lost. Returns True if the session was compacted."""
    tokens = _needs_compact(inst, session_id)
    if not tokens:
        return False
    log.info("[%s] context guard: %dk tokens (limit %dk); compacting session %s", inst.name,
             tokens // 1000, config.CONTEXT_COMPACT_TOKENS // 1000, session_id)
    before = after = 0
    try:
        async def run() -> None:
            nonlocal before, after
            async for ev in provider.run_turn(inst.workdir, _COMPACT_PROMPT, session_id, model,
                                             env={"HARNESS_AGENT": inst.name}):
                if ev.kind == "compacted":
                    parts = (ev.text or "").split()
                    before, after = int(parts[0]), int(parts[1])
                elif ev.kind in ("error", "limit"):
                    log.warning("[%s] context guard: /compact failed: %.200s", inst.name, ev.text)
        await asyncio.wait_for(run(), 900)
    except Exception as e:  # noqa: BLE001 - the turn runs anyway
        log.warning("[%s] context guard: /compact failed: %s", inst.name, e)
    if not after:
        _compact_failed[inst.channel_id] = time.time()
        return False
    _context_size[inst.channel_id] = (session_id, after)
    _rebrief.add(inst.channel_id)
    log.info("[%s] context compacted: %dk -> %dk tokens", inst.name, (before or tokens) // 1000, after // 1000)
    await _discord_cosmetic(
        channel.send(f"🧹 context compacted ({(before or tokens) // 1000}k → {after // 1000}k tokens)"),
        f"compact notice for {inst.name}")
    return True


def _from_person(anchor) -> bool:
    """Whether a person sent the message that starts a reply segment (#2429).

    A person's Discord message, or a person's worklog message (in _person_mail), is from a person.
    A _QuietAnchor of another sender, or a post of the bot itself (a health notice), is not.
    An unknown author counts as a person, so that its reply posts."""
    if anchor is None:
        return False
    if getattr(anchor, "id", None) in _person_mail:
        return True
    if isinstance(anchor, _QuietAnchor):
        return False
    author = getattr(anchor, "author", None)
    return author is None or not getattr(author, "bot", False)


async def _run_turn(
    inst: Instance,
    prompt: str,
    status_msg: discord.Message,
    use_fallback: bool = False,
    fallback_context: dict | None = None,
    automated: bool = False,
) -> str:
    """Run one primary or secondary provider turn, streaming into status_msg.

    Returns how it ended: "done", "error", "interrupted", "limited", "stalled",
    or "crashed" (the CLI failed before writing anything or using a tool).

    automated: an automated input (worklog, reminder, coordinator, health) started the turn.
    A reply segment that no person started does not post a no-op reply (harness/noop.py, #2429).
    The sentinel `[noop]` never posts, in any segment (#3032).
    """
    provider_name, model, session_id = _turn_settings(inst, use_fallback)
    provider = get_provider(provider_name)
    loop = asyncio.get_running_loop()
    started = loop.time()
    model_label = provider.resolve_model(model) or "CLI default"
    seg_prefix = _reply_context.pop(prompt, "")  # the context line of the first reply (a quiet person mail)
    if (held_worker := _worker(inst)) and (held_mail := mailbatch.take(held_worker)):
        prompt = mailbatch.digest(held_mail) + "\n\n" + prompt
        log.info("[%s] %d held worklog message(s) given with this turn", inst.name, len(held_mail))
    raw_prompt = prompt
    handoff = inst.fallback_handoff if not use_fallback else None
    if handoff:
        prompt = (
            "[model fallback] The secondary model handled work while your subscription was limited. "
            "Its session is separate. Inspect the files, worklog, and background jobs before continuing. "
            "Do not repeat finished work.\n\n" + handoff + "\n\nThe user's current request:\n" + prompt
        )
    elif use_fallback:
        prompt = (
            f"[automatic model fallback] The primary {limits.provider_label(inst.provider)} subscription is "
            "unavailable until its reset. "
            "You are the selected secondary model. Continue this request in the same workdir. "
            "The primary may have done part of it. Inspect the state and do not repeat finished work. "
            "The primary session is preserved and will receive a handoff after its reset.\n\n" + prompt
        )
    log.info(
        "[%s] turn start: provider=%s model=%s session=%s workdir=%s prompt=%.160s",
        inst.name, provider_name, model_label, session_id or "new", inst.workdir, prompt,
    )
    ports_before = _listening_ports()

    buf = ""  # the text of the current reply segment (see new_segment)
    prior = ""  # the text of earlier segments of this turn, already posted
    segmented = False
    reply_done = False  # the agent ended a reply; text after this answers something new
    seg_anchors: list = []  # the steered messages the current segment answers
    seg_user = not automated  # a person started the current segment: its reply posts, except the sentinel (#2429, #3032)
    seg_started = time.time()
    waiting_shown = False  # the message of a segment with only the sentinel says that background work runs
    last_edit = 0.0
    error: str | None = None
    turn = {
        "instance": inst.name,
        "model": model_label,
        "started_at": time.time(),
        "last_event_at": time.time(),
        "tools": 0,
        # Set by /interrupt (or a "stop" message): ends the turn, keeps the session.
        "interrupt": asyncio.Event(),
        "interrupted_by": None,
        # For agents that stop gracefully: how /interrupt reaches the turn. For
        # agents that also take live input: messages sent into the running
        # turn, and the Discord message each came from (to mark it once read).
        "control": TurnControl() if provider.supports_graceful_interrupt else None,
        "live_input": provider.supports_live_input,
        "steered": {},
        # Background tasks the agent has running, and whether this turn gave its slot back while they run.
        "background": 0,
        "slot_freed": False,
        # Set after the reply while only background tasks run: no "still working" notes, idle for restarts.
        "waiting_background": False,
        # When the main agent ended its reply while background tasks run (the "idle" event), else None (#2705).
        "idle_since": None,
    }
    previous_fallback_handoff = inst.fallback_handoff if use_fallback else None

    def record_fallback(outcome: str) -> None:
        if not use_fallback or store.get(inst.channel_id) is not inst:
            return
        reply = (prior + buf).strip()[:8000]
        if not reply:
            reply = "(pending)" if outcome == "started" else "(no reply)"
        result = outcome + (f"; {turn['tools']} tool events" if turn["tools"] else "")
        entry = (f"Secondary request:\n{raw_prompt[:4000]}\n\n"
                 f"Secondary outcome: {result}\n\nSecondary reply:\n{reply}")
        inst.fallback_handoff = (
            (previous_fallback_handoff + "\n\n" if previous_fallback_handoff else "") + entry
        )[-12000:]
        store.put(inst)

    record_fallback("started")
    _active_turns[inst.channel_id] = turn
    # Kept until the turn ends, so a restart that cuts it off leaves the record (see harness/resume.py).
    running = _running_message.get(inst.channel_id)
    resume.mark(inst.channel_id, inst.name, raw_prompt, int(running[0]) if running else None,
                resumes=_resume_counts.get(inst.channel_id, 0))
    cut_off = False
    progress = asyncio.get_running_loop().create_task(
        _progress_updates(inst, status_msg.channel, turn)
    )
    stop_view = StopTurnView(inst, turn)
    try:
        await _discord_cosmetic(status_msg.edit(view=stop_view), f"stop button for {inst.name}")
    except asyncio.CancelledError:
        stop_view.stop()
        progress.cancel()
        if _active_turns.get(inst.channel_id) is turn:
            _active_turns.pop(inst.channel_id, None)
        _turn_ended[inst.channel_id] = time.time()
        raise
    if wa:
        _wa_task(wa.typing(inst))

    def display(text: str) -> str:
        text = discord_markdown.adapt(text.strip())
        if len(text) <= DISCORD_MSG_LIMIT:
            return text
        # First chunk cuts at a line break and closes any open code block.
        return discord_markdown.split_message(text, DISCORD_MSG_LIMIT - 20)[0] + "\n…(truncated)"

    def capture_session(new_session_id: str | None) -> None:
        attr = "secondary_session_id" if use_fallback else "session_id"
        if (
            new_session_id
            and new_session_id != getattr(inst, attr)
            and store.get(inst.channel_id) is inst  # not /delete'd mid-turn
        ):
            setattr(inst, attr, new_session_id)
            store.put(inst)
            log.info("[%s] %s session id captured: %s", inst.name, provider_name, new_session_id)

    async def post_reply(final_text: str, msg) -> None:
        """Post a finished reply in msg (its first part) and new messages after it (the rest).

        Renders html blocks and wide tables as images, mirrors to WhatsApp, and retries a
        delivery that Discord refused after the turn."""
        nonlocal seg_prefix
        if seg_prefix:  # the answer to a person's worklog message that the channel does not show
            final_text, seg_prefix = f"{seg_prefix}\n{final_text}", ""
        # Rich output: if the reply contains a fenced ```html block, screenshot it
        # and attach the PNG (Discord can't render HTML inline).
        image: discord.File | None = None
        source: discord.File | None = None
        png: bytes | None = None
        html_block = _extract_html_block(final_text)
        if html_block:
            try:
                png = await render_html_to_png(html_block)
                image = discord.File(io.BytesIO(png), filename=f"{_slug(inst.name)}-output.png")
                source = discord.File(
                    io.BytesIO(html_block.encode()), filename=f"{_slug(inst.name)}-output.html"
                )
                final_text = _strip_html_block(final_text) + "\n\n📎 rendered above · HTML source attached"
            except Exception:
                log.exception("HTML render failed for %s; falling back to text", inst.name)
                png = None
                final_text += "\n\n(html rendering failed — see raw source above)"

        # Discord has no tables: those too wide for a phone become images, the
        # rest code blocks or lists (as do deep headings, in Discord and WhatsApp).
        tables: list[discord_markdown.Table] = []
        adapted = discord_markdown.adapt(final_text, tables)
        table_pngs: list[bytes] = []
        if tables:
            try:
                for t in tables:
                    table_pngs.append(await render_table_png(table_html(t.header, t.align, t.rows)))
            except Exception:
                log.exception("[%s] table rendering failed; sending tables as text", inst.name)
                adapted, tables, table_pngs = discord_markdown.adapt(final_text), [], []
        final_text = adapted

        if wa:
            _wa_task(_mirror_reply(inst, final_text, png, html_block, table_pngs))

        # Split over the limit at line breaks, keeping code blocks intact.
        chunks = discord_markdown.split_message(final_text, DISCORD_MSG_LIMIT)
        # Keep raw attachment bytes so a deferred delivery can recreate File objects.
        attachment_data: dict[int, list[tuple[bytes, str]]] = {}
        if image:
            attachment_data[0] = [(png, f"{_slug(inst.name)}-output.png")]
        for n, (t, table_png) in enumerate(zip(tables, table_pngs), 1):
            k = next((i for i, c in enumerate(chunks) if t.marker in c), len(chunks) - 1)
            attachment_data.setdefault(k, []).append((table_png, f"table-{n}.png"))
        files = [
            [discord.File(io.BytesIO(data), filename=name) for data, name in attachment_data.get(i, [])]
            for i in range(len(chunks))
        ]
        first = files[0]
        source_data = (html_block.encode(), f"{_slug(inst.name)}-output.html") if source else None
        sent = 1
        deferred = False
        try:
            if first:
                await asyncio.wait_for(
                    msg.edit(content=chunks[0], attachments=first[:10], view=None),
                    DISCORD_REPLY_TIMEOUT,
                )
            else:
                await asyncio.wait_for(
                    msg.edit(content=chunks[0], view=None), DISCORD_REPLY_TIMEOUT
                )
            for chunk, chunk_files in zip(chunks[1:], files[1:]):
                await asyncio.wait_for(
                    msg.channel.send(chunk, files=chunk_files[:10]), DISCORD_REPLY_TIMEOUT
                )
                sent += 1
        except (asyncio.TimeoutError, discord.HTTPException) as e:
            deferred = True
            log.warning("[%s] reply delivery deferred after Discord failure: %s", inst.name, e)
            _schedule_reply_retry(
                msg, chunks, list(range(sent, len(chunks))), attachment_data, source_data
            )
        if source and not deferred:
            await _discord_cosmetic(
                msg.channel.send(file=source), f"HTML source attachment for {inst.name}"
            )

    async def suppress_reply(text: str) -> None:
        """Do not post a no-op reply: delete the message of its segment, log the text."""
        log.log(logging.WARNING if seg_user else logging.INFO, "[%s] no-op reply not posted (%s)%s: %r",
                inst.name, noop.why_hidden(text, seg_user),
                "; a person's message gets no answer" if seg_user else "", text.strip()[:500])
        if wa:
            _wa_task(wa.typing(inst, False))  # as _mirror_reply does for a reply that posts
        if not await _discord_cosmetic(status_msg.delete(), f"no-op reply removal for {inst.name}"):
            # Else the message shows "🤔 …" and a Stop button for good.
            await _discord_cosmetic(status_msg.edit(content="(no text reply)", view=None),
                                    f"no-op reply end for {inst.name}")

    def record_person_reply(text: str) -> None:
        """A reply to a person's worklog message also goes on the dashboard, as a worklog message
        to that person with the work item, unless the agent sent one itself (`wl send`)."""
        for anchor in seg_anchors:
            mail = _person_mail.pop(getattr(anchor, "id", None), None)
            if mail is None or not text.strip() or not worklog or not worklog.ready.is_set():
                continue
            person, task = mail
            worker = _worker(inst) or ""
            if any(m.at >= seg_started and m.to == person and m.sender.split("/")[0] == worker
                   for m in worklog.state.messages):
                continue
            argv = ["send", person, text.strip()[:PERSON_REPLY_MAX]] + (["--task", str(task)] if task else [])
            asyncio.get_running_loop().create_task(worklog.run(argv, worker))

    async def new_segment(anchor) -> None:
        """Start the next reply of this turn in a new message.

        A turn that waits for background tasks answers later messages too (#520). Each answer
        gets its own message at the end of the channel: a reply to the Discord message it
        answers, else a plain message. The current segment is posted complete first."""
        nonlocal buf, prior, status_msg, segmented, reply_done, seg_anchors, seg_started, last_edit, seg_prefix
        nonlocal seg_user, waiting_shown
        was_done, reply_done = reply_done, False
        text = buf.strip()
        if not text and not was_done:
            # Nothing in the current message yet (e.g. two messages read at once): it answers this one too.
            seg_anchors += [anchor] if anchor is not None else []
            seg_user = seg_user or _from_person(anchor)
            if anchor is not None and not seg_prefix:
                seg_prefix = _reply_context.pop(getattr(anchor, "content", None), "")
            return
        shown = noop.visible(text, seg_user)
        record_person_reply(shown)
        if noop.why_hidden(text, seg_user):
            await suppress_reply(text)
        elif shown:
            await post_reply(shown, status_msg)
        else:
            await _discord_cosmetic(status_msg.edit(content="(no text reply)", view=None),
                                    f"segment end for {inst.name}")
        prior += buf
        buf = ""
        segmented = True
        waiting_shown = False
        seg_user = _from_person(anchor)
        seg_prefix = _reply_context.pop(getattr(anchor, "content", None), "") if anchor is not None else ""
        seg_anchors, seg_started, last_edit = [anchor] if anchor is not None else [], time.time(), 0.0
        reference = anchor if anchor is not None and not isinstance(anchor, _QuietAnchor) else None
        for ref in ([reference] if reference is not None else []) + [None]:
            try:
                status_msg = await asyncio.wait_for(
                    status_msg.channel.send("🤔 …", view=stop_view, **({"reference": ref} if ref else {})),
                    DISCORD_CALL_TIMEOUT,
                )
                break
            except Exception as e:  # a deleted reference, or Discord down: the next try, else the old message
                log.warning("[%s] new reply message failed: %s", inst.name, e)
        if fallback_context is not None:
            fallback_context["status_msg"] = status_msg  # a continuation edits this message

    interrupted = False
    stalled = False
    limited = None  # the provider's "limit" event, if the usage limit stopped the turn
    disregard_note = ""
    interrupt_wait = asyncio.ensure_future(turn["interrupt"].wait())
    try:
        try:
            if disregard_note := _disregard_notes.pop(inst.channel_id, None):
                prompt = f"{disregard_note}\n\n{prompt}"
            extra = {"control": turn["control"]} if turn["control"] else {}
            _give_waiting(inst)
            # HARNESS_AGENT names the session's systemd scope (agent-<name>-<id>.scope, #1069).
            extra["env"] = {"HARNESS_AGENT": inst.name}
            await _wait_for_worklog(inst.name, interrupt_wait)
            if worklog and worklog.ready.is_set():
                worker = _worker(inst)
                extra["env"].update(worklog.env_for(worker, nonraw=nonraw.applies(provider_name)))
                asyncio.get_running_loop().create_task(worklog.register(
                    worker, inst.channel_id, session_id or "", f"{provider_name} in {inst.workdir}"
                ))
            if not use_fallback and provider_name == "claude" and session_id:
                await _guard_context(inst, provider, session_id, model, status_msg.channel)
            agen = provider.run_turn(
                inst.workdir, _with_brief(inst, prompt, use_fallback), session_id, model, **extra
            )
            while True:
                step = asyncio.ensure_future(agen.__anext__())
                timeout = coordinator.stall_wait(turn)
                done, _ = await asyncio.wait(
                    {step, interrupt_wait}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
                )
                if not done:
                    step.cancel()
                    try:
                        await step
                    except (asyncio.CancelledError, StopAsyncIteration):
                        pass
                    await agen.aclose()
                    stalled = True
                    if coordinator.too_long(turn):
                        turn["too_long"] = True
                        log.warning("[%s] %s turn stopped after %.0fs in the foreground (AGENT_TURN_MAX)",
                                    inst.name, provider_name, coordinator.foreground_seconds(turn))
                    else:
                        log.warning("[%s] %s stalled after %.0fs without an event",
                                    inst.name, provider_name, config.AGENT_STALL_AFTER)
                    break
                if not step.done():
                    # Cancelling the provider mid-await runs its cleanup, which
                    # kills the CLI and whatever it started.
                    step.cancel()
                    try:
                        await step
                    except (asyncio.CancelledError, StopAsyncIteration):
                        pass
                    await agen.aclose()
                    interrupted = True
                    break
                try:
                    event = step.result()
                except StopAsyncIteration:
                    break
                turn["last_event_at"] = time.time()
                turn["in_tool"] = event.kind == "status"  # a tool call runs until the next event
                # Main agent idle, only background tasks run: a queued update may restart now (#2705).
                turn["idle_since"] = time.time() if event.kind == "idle" else None
                if event.kind == "text":
                    if reply_done:  # e.g. a background task's result: a new reply
                        await new_segment(None)
                    buf += event.text
                elif event.kind == "status":
                    turn["tools"] += 1
                    log.info("[%s] %s", inst.name, event.text)
                elif event.kind == "session":
                    capture_session(event.session_id)
                elif event.kind == "context" and not use_fallback:
                    _context_size[inst.channel_id] = (inst.session_id or "", int(event.text or 0))
                    if provider_name == "claude" and (used := coordinator.resolve_claude(model)):
                        _session_model[inst.channel_id] = (inst.session_id or "", used, time.time())
                elif event.kind == "compacted" and not use_fallback:  # the CLI's own auto-compact
                    after = int((event.text.split() or ["0", "0"])[-1])
                    _context_size[inst.channel_id] = (inst.session_id or "", after)
                elif event.kind == "background":
                    # After the reply, only background work is left: other channels' turns may run meanwhile.
                    turn["background"] = int(event.text or 0)
                    reply_done = True
                    coordinator.set_waiting_background(turn, turn["background"] > 0)
                    if turn["waiting_background"] and not turn["slot_freed"]:
                        turn["slot_freed"] = True
                        _global_semaphore.release()
                        log.info("[%s] reply done; waiting for %d background task(s); turn slot freed",
                                 inst.name, turn["background"])
                    if (turn["background"] and not waiting_shown and buf.strip()
                            and not noop.visible(buf, seg_user)):
                        # Only the sentinel, and the turn stays open: do not look like an agent that thinks (#3032).
                        waiting_shown = True
                        await _discord_cosmetic(status_msg.edit(content="⏳ Background work runs."),
                                                f"background note for {inst.name}")
                elif event.kind == "delivered":
                    if turn["waiting_background"]:
                        # A message sent after the reply: the agent works on it now, so the turn needs its slot.
                        coordinator.set_waiting_background(turn, False)
                        if turn["slot_freed"]:
                            await _global_semaphore.acquire()
                            turn["slot_freed"] = False
                    if (msg := turn["steered"].pop(event.text, None)) is not None:
                        if isinstance(msg, discord.Message):
                            delivered.add(inst.channel_id, msg.id)  # a later catch-up skips it (#2404)
                            if _from_person(msg):
                                _move_marker(inst, msg.id)
                        _wa_task(_react(msg, "✅"))
                        await new_segment(msg)  # the answer to it goes in a message of its own
                elif event.kind == "interrupted":
                    interrupted = True
                    buf = buf if segmented else event.text or buf  # the event has the text of all segments
                    capture_session(event.session_id)
                elif event.kind == "error":
                    error = event.text
                elif event.kind == "limit":
                    limited = event
                    capture_session(event.session_id)
                elif event.kind == "done":
                    buf = buf if segmented else event.text or buf
                    capture_session(event.session_id)

                now = loop.time()
                # The live text never shows the sentinel, not even for a moment (#3032).
                if (now - last_edit >= EDIT_INTERVAL
                        and (live := noop.visible(buf, seg_user, partial=True))):
                    last_edit = now
                    if not turn.get("discord_failed"):
                        ok = await _discord_cosmetic(
                            status_msg.edit(content=display(live) or "…"), f"streaming edit for {inst.name}"
                        )
                        turn["discord_failed"] = not ok
        except Exception:
            log.exception("turn failed for %s", inst.name)
            error = "harness error while running the agent (see logs)"

        if stalled:
            overlong = bool(turn.get("too_long"))
            record_fallback("too long" if overlong else "stalled")
            if overlong:
                note = (f"⚠️ This turn worked {_fmt_duration(config.AGENT_TURN_MAX)} in the foreground "
                        "(`AGENT_TURN_MAX`). The provider process was stopped; the session is preserved.")
            else:
                note = (f"⚠️ `{provider_name}` produced no events for {_fmt_duration(config.AGENT_STALL_AFTER)}. "
                        "The provider process was stopped; the session is preserved.")
            await _discord_cosmetic(
                status_msg.edit(content=note, view=None), f"stall notice for {inst.name}"
            )
            return "too_long" if overlong else "stalled"

        if limited is not None:
            running = _running_message.get(inst.channel_id)
            request_parts = ([disregard_note] if disregard_note else []) + [raw_prompt]
            if turn["control"] and turn["control"].messages:
                request_parts.append(
                    "Additional user messages sent during the primary turn, in order:\n"
                    + "\n\n".join(turn["control"].messages.values())
                )
            continuation = "\n\n".join(request_parts)
            if fallback_context is not None:
                fallback_context["prompt"] = continuation
            turn["steered"].clear()  # the continuation includes both delivered and unread input
            record_fallback("limited")
            reset_at = limited.reset_at
            if not use_fallback and inst.provider == "claude" and coordinator.claude_chain(inst):
                # The model's own limit: continue on the next Claude model of the chain, same session.
                used = coordinator.resolve_claude(model)
                model_at = limits.hit_model(used, limited.reset_at)
                if (nxt := coordinator.claude_model(inst)) is not None:
                    log.warning("[%s] %s usage limit reached: %s; continuing on %s until %s",
                                inst.name, used, limited.text[:200], nxt,
                                time.strftime("%H:%M", time.localtime(model_at)))
                    if fallback_context is not None:
                        fallback_context["prompt"] = (
                            f"[usage limit] The {coordinator.model_label(used)} usage limit stopped the previous "
                            f"turn. This session continues on {coordinator.model_label(nxt)}. Inspect the state "
                            "and do not repeat finished work. The request was:\n" + continuation)
                    note = (f"🔀 {coordinator.model_label(used)} limit reached: using "
                            f"{coordinator.model_label(nxt)} until <t:{int(model_at)}:t>. Same session.")
                    body = display(shown) if (shown := noop.visible(buf, seg_user)) else ""
                    await _discord_cosmetic(
                        status_msg.edit(content=(f"{body}\n\n{note}" if body else note)[:DISCORD_MSG_LIMIT],
                                        view=None),
                        f"model limit notice for {inst.name}",
                    )
                    return "model_limited"
                # The whole chain is limited: the account gate ends when its first model resets.
                resets = [at for m in coordinator.claude_chain(inst) if (at := limits.model_resume_at(m))]
                if resets:
                    reset_at = min(resets) - limits.RESUME_AFTER
            # The limited provider gets its gate: Claude the account gate, others (kimi) their own.
            if provider_name == "claude":
                gate_at = limits.hit(reset_at, inst.channel_id, inst.name, continuation, record=False)
            else:
                gate_at = limits.hit_provider(provider_name, reset_at)
            can_fallback = not use_fallback and coordinator.fallback_settings(inst) is not None
            if not can_fallback:  # resume this request when the primary may run again
                limits.hold(inst.channel_id, inst.name, continuation, int(running[0]) if running else None,
                            provider=inst.provider)
            at = coordinator.primary_resume_at(inst) or gate_at
            log.warning("[%s] %s usage limit reached: %s; primary resumes at %s; fallback=%s",
                        inst.name, provider_name, limited.text[:200],
                        time.strftime("%H:%M", time.localtime(at)), can_fallback)
            when = f"<t:{int(at)}:t>" + ("" if reset_at or use_fallback else " (reset time unknown: tries again then)")
            what = ("Claude usage limit reached" if provider_name == "claude"
                    else limited.text.split(",")[0] if "limit reached" in limited.text
                    else f"{provider_name} usage limit reached")
            if use_fallback:
                what += " on the secondary too"
            if can_fallback and login_offer.would_offer(provider_name, "limit"):
                note = (f"🔑 {what}. This turn waits until <t:{int(time.time() + login_offer.grace())}:t> "
                        f"for a sign-in (see the sign-in message), then switches to `{_secondary_label(inst)}`.")
            elif can_fallback:
                note = (f"🔀 {what}. Switching to `{_secondary_label(inst)}` now. "
                        f"{limits.provider_label(inst.provider)} turns use this secondary until {when}. "
                        "Both sessions are kept.")
            elif inst.provider == "claude":
                note = (f"⏸️ {what}. This agent continues by itself at {when}, "
                        "1 minute after the limit resets. Messages sent meanwhile wait until then.")
            else:
                note = (f"⏸️ {what}; this agent waits until {when} (or switch it with `/model`). "
                        "Messages sent meanwhile wait until then. The session is kept.")
            body = display(shown) if (shown := noop.visible(buf, seg_user)) else ""
            await _discord_cosmetic(
                status_msg.edit(content=(f"{body}\n\n{note}" if body else note)[:DISCORD_MSG_LIMIT], view=None),
                f"limit notice for {inst.name}",
            )
            if wa:
                _wa_task(wa.send_text(inst, note))
            _start_limit_resumer()
            return "limited"

        if interrupted:
            who = turn["interrupted_by"] or "you"
            log.info("[%s] turn interrupted by %s after %.0fs", inst.name, who, loop.time() - started)
            record_fallback("interrupted")
            note = f"⏹️ Interrupted by {who}. The session is kept, so the agent remembers this work."
            body = display(shown) if (shown := noop.visible(buf, seg_user)) else ""
            text = f"{body}\n\n{note}" if body else note
            if len(text) > DISCORD_MSG_LIMIT:
                text = discord_markdown.split_message(body, DISCORD_MSG_LIMIT - len(note) - 30)[0] + f"\n…\n\n{note}"
            await _discord_cosmetic(status_msg.edit(content=text, view=None), f"interrupt notice for {inst.name}")
            if wa:
                _wa_task(wa.send_text(inst, note))
            return "interrupted"

        if error:
            log.warning(
                "[%s] turn failed after %.0fs: %.300s",
                inst.name, loop.time() - started, error,
            )
            if limits.is_auth_text(error):
                # Each turn fails until a person signs in again: the coordinator stops dispatches (#1371).
                if limits.hit_auth(provider_name, error):
                    log.warning("[%s] %s sign-in failed: no work is dispatched to its agents until a sign-in",
                                inst.name, provider_name)
                if fallback_context is not None:
                    fallback_context["auth"] = provider_name
            crashed = (
                not segmented
                and not buf.strip()
                and turn["tools"] == 0
                and not error.startswith("harness error")
                and not _SESSION_IN_USE_RE.search(error)
            )
            record_fallback("crashed" if crashed else "error")
            if fallback_context is not None:
                fallback_context["error"] = error
            if crashed:
                await _discord_cosmetic(
                    status_msg.edit(
                        content=display(f"⚠️ The agent's session crashed before replying: {error}"), view=None
                    ),
                    f"crash notice for {inst.name}",
                )
                return "crashed"
            if session_id and _SESSION_IN_USE_RE.search(error):
                recovery = ("Change the secondary with `/model secondary:...`, or retry once it is closed."
                            if use_fallback else "Start a fresh session, or retry once it's closed.")
                await _discord_cosmetic(
                    status_msg.edit(
                        content=display(
                            f"❌ {error}\n\nAnother `{provider_name}` process still has this session "
                            f"open, maybe a turn from this instance's old channel or a terminal on this machine. {recovery}"
                        ),
                        view=None if use_fallback else SessionInUseView(inst, raw_prompt),
                    ),
                    f"session error for {inst.name}",
                )
            else:
                await _discord_cosmetic(
                    status_msg.edit(content=f"❌ {display(error)}", view=None), f"error notice for {inst.name}"
                )
            if wa:
                _wa_task(wa.send_text(inst, f"❌ {error}"))
            return "error"

        record_fallback("done")
        if limits.clear_auth(provider_name):
            log.info("[%s] %s sign-in works again: its agents get work again", inst.name, provider_name)
        if handoff:
            inst.fallback_handoff = None
            store.put(inst)
        log.info(
            "[%s] turn done in %.0fs, %d chars of reply",
            inst.name, loop.time() - started, len(buf.strip()),
        )
        shown = noop.visible(buf, seg_user)
        record_person_reply(shown)
        # Live web servers: if the turn started listening on new ports, post links.
        urls = _new_server_urls(inst, ports_before, _listening_ports())
        why = noop.why_hidden(buf, seg_user)
        if why and not urls:
            await suppress_reply(buf)
            return "done"
        final_text = shown or ("(no further reply)" if segmented else "(no reply)")
        if urls:
            live_note = "🌐 live:" + "".join(f"\n<{u}>" for u in urls)
            if why == "sentinel":  # the links post, the sentinel does not
                log.log(logging.WARNING if seg_user else logging.INFO,
                        "[%s] no-op reply not posted (sentinel), only the live links: %r",
                        inst.name, buf.strip()[:500])
                final_text = live_note
            else:
                final_text += "\n\n" + live_note

        await post_reply(final_text, status_msg)
        return "done"
    except asyncio.CancelledError:
        cut_off = True  # the harness is shutting down: keep the record for the resume
        record_fallback("interrupted by harness restart")
        raise
    finally:
        try:
            if turn["slot_freed"] and not cut_off:
                await _global_semaphore.acquire()  # the caller's `async with` gives it back
        finally:
            if not cut_off:
                resume.clear(inst.channel_id)
            stop_view.stop()
            interrupt_wait.cancel()
            if _active_turns.get(inst.channel_id) is turn:
                _active_turns.pop(inst.channel_id, None)
            _turn_ended[inst.channel_id] = time.time()
            progress.cancel()
            # Messages sent into the turn that the agent never read: after an
            # interrupt they're dropped like the rest of the queue; otherwise they
            # get a turn of their own.
            if interrupted:
                for msg in turn["steered"].values():
                    log.info("[%s] message %s sent into the turn was dropped by the interrupt",
                             inst.name, msg.id)
            elif store.get(inst.channel_id) is inst:
                _requeue_unread(inst, turn)


# The start of a correction (_edit_steered): the agent already had the message.
_EDIT_NOTE = "[The user edited their message above. It now reads:]\n"


def _requeue_unread(inst: Instance, turn: dict) -> None:
    """Queue the messages that an ended turn did not read: persons first, then one turn for all automated
    worklog prompts. The first becomes the next turn and the others go into it (_channel_turn)."""
    create_task = asyncio.get_running_loop().create_task
    texts: dict[int, tuple[discord.Message, list[str]]] = {}  # a message and its corrections are one entry
    for sent_id, msg in turn["steered"].items():
        text = turn["control"].messages.get(sent_id) if turn["control"] else None
        texts.setdefault(msg.id, (msg, []))[1].append(text or str(getattr(msg, "content", "")))
    prompts: list[str] = []
    for msg, sent in sorted(texts.values(), key=lambda e: not _from_person(e[0])):
        if sent[0].startswith(update_queue.DRAIN_TAG):
            # The turn ended anyway: that is what the drain prompt asks for. No new turn.
            log.info("[%s] update drain prompt not read before the turn ended; dropped", inst.name)
        elif not isinstance(msg, _QuietAnchor):
            log.info("[%s] message %s wasn't read before the turn ended; queued", inst.name, msg.id)
            # Registered now, with the newest text, so an edit or a delete finds it at any time.
            corrected = sent[0].startswith(_EDIT_NOTE)
            text = sent[0] if len(sent) == 1 and not corrected else (
                pending.last_text(msg.id) or sent[-1].removeprefix(_EDIT_NOTE))
            create_task(_process_user_message(inst, msg, pending.add(
                msg.id, text, edit_of="(your session has it)" if corrected else None, channel_id=inst.channel_id)))
        elif _from_person(msg):
            log.info("[%s] worklog message of a person wasn't read before the turn ended; queued", inst.name)
            create_task(on_message_simple(msg.channel, msg.content, anchor=msg))
        elif stale := _idlemon_stale(msg.content):
            log.info("[%s] unread worklog prompt dropped: %s", inst.name, stale)
        else:
            prompts.append(msg.content)
            channel = msg.channel
    if prompts:
        log.info("[%s] %d worklog prompt(s) weren't read before the turn ended; queued as one", inst.name, len(prompts))
        prompt = prompts[0] if len(prompts) == 1 else (
            f"[{len(prompts)} worklog prompts that the previous turn did not read, oldest first]\n\n"
            + "\n\n".join(prompts))
        create_task(on_message_simple(
            channel, prompt, automated=True, anchor=_QuietAnchor(channel, prompt),
            skip_if=lambda: "; ".join(why) if all(why := [_idlemon_stale(p) for p in prompts]) else None))


@client.event
async def on_ready() -> None:
    guild = discord.Object(id=config.GUILD_ID)
    tree.copy_global_to(guild=guild)
    await tree.sync(guild=guild)
    log.info("logged in as %s", client.user)
    if config.IGNORED_API_KEYS:
        log.warning("ignoring agent API keys (subscription logins are used instead): %s",
                    ", ".join(config.IGNORED_API_KEYS))
    asyncio.get_running_loop().create_task(_announce_update())
    global _resumed
    if not _resumed:  # once per process: on_ready also runs after a reconnect
        _resumed = True
        _resume_cut_off_turns()
        _update_queue_startup()
        asyncio.get_running_loop().create_task(_focus_loop())
        asyncio.get_running_loop().create_task(_health_loop())
        asyncio.get_running_loop().create_task(_digest_loop())
        asyncio.get_running_loop().create_task(_shared_ff_loop())
        if limits.pending():
            _start_limit_resumer()  # turns cut off by a usage limit before the restart
    for inst in store.all():
        asyncio.get_running_loop().create_task(_catch_up(inst))
    global worklog
    if config.WORKLOG_ENABLED and worklog is None and (g := client.get_guild(config.GUILD_ID)):
        worklog = WorklogService(
            client, _worklog_deliver, _worklog_notify, _worklog_idle_for, _worklog_active,
            on_update=_worklog_update, activity=_worklog_activity, usage=_dashboard_usage,
            agents=_agent_statuses, report=_coordinator_report,
            hold_work=lambda: update_queue.active() is not None,
            on_update_cancel=_cancel_queued_update,
            on_focus=_on_focus, on_interrupt=_wl_interrupt, on_done=_on_wl_done,
            **({"hub_worker": whatsapp_hub.HUB_WORKER, "on_hub_message": _hub_forward} if wa is not None else {}),
        )
        if wa is not None:
            wa.on_hub = _hub_command
        asyncio.get_running_loop().create_task(_start_worklog(g))
    elif worklog is None and _worklog_tried is not None:
        _worklog_tried.set()  # no guild: the worklog does not start, no turn waits for it
    elif worklog is not None and worklog.ready.is_set():
        asyncio.get_running_loop().create_task(worklog.resync())  # after a reconnect
    global _gdoc_checked
    if not _gdoc_checked:
        _gdoc_checked = True
        asyncio.get_running_loop().create_task(_check_gdoc())


_gdoc_checked = False
_resumed = False


def _resume_cut_off_turns() -> None:
    """Give each channel whose turn the last restart cut off a resume turn."""
    records = resume.take()
    for channel_id, record in records.items():
        inst = store.get(channel_id)
        channel = client.get_channel(channel_id)
        if inst is None or inst.stopped or not isinstance(channel, discord.TextChannel):
            continue
        # The catch-up would run the cut-off message again as if it were new; the resume turn replaces it.
        message_id = record.get("message_id")
        if message_id and (not inst.last_message_id or int(inst.last_message_id) < int(message_id)):
            inst.last_message_id = str(message_id)
            store.put(inst)
        if not config.AUTO_RESUME:
            continue
        count = int(record.get("resumes") or 0) + 1
        if count > resume.MAX_RESUMES:
            log.warning("[%s] cut off by %d restarts in a row; not resumed again", inst.name, count)
            asyncio.get_running_loop().create_task(channel.send(
                f"⚠️ The harness restarted during this agent's turn {count} times in a row, so it is not "
                "resumed again. Send a message to continue."))
            continue
        log.info("[%s] resuming a turn cut off by the restart (resume %d)", inst.name, count)
        asyncio.get_running_loop().create_task(_run_resume(inst, channel, record, count))


async def _run_resume(inst: Instance, channel: discord.TextChannel, record: dict, count: int) -> None:
    await channel.send("♻️ The harness restarted while this agent was working. It continues now.")
    _resume_counts[channel.id] = count
    try:
        await on_message_simple(channel, resume.prompt(record))
    except Exception:
        log.exception("resume turn failed for %s", inst.name)
    finally:
        _resume_counts.pop(channel.id, None)


async def _check_gdoc() -> None:
    """Say at startup what is missing for publishing reports as Google Docs."""
    try:
        from . import gdoc
        problems = await asyncio.to_thread(gdoc.check)
    except Exception as e:  # e.g. markdown or Pillow not installed
        problems = [f"the gdoc tool can't load: {e}"]
    for p in problems:
        log.warning("reports as Google Docs (gdoc): %s", p)
    if not problems:
        log.info("reports as Google Docs (gdoc): Drive and the Docs API work")


# The worklog start (#2709). The service reads #worklog first: 48 s after the restart of 12-30 04:04, on a slow
# disk. An agent process that starts before that gets no WORKLOG_WORKER, WORKLOG_URL and token, for all its life,
# and `wl` finds no server. So a turn waits before it starts the process: until the service answers, until its
# first start failed, or at most WORKLOG_WAIT. None: no wait (the worklog is off, or a test).
WORKLOG_WAIT = 180.0
_worklog_tried: asyncio.Event | None = None


async def _wait_for_worklog(name: str, interrupt: asyncio.Future | None = None) -> None:
    """Wait until the worklog service runs (see WORKLOG_WAIT), or the user interrupts the turn."""
    if _worklog_tried is None or _worklog_tried.is_set():
        return
    started = time.monotonic()
    log.info("[%s] the turn waits for the worklog service", name)
    tried = asyncio.ensure_future(_worklog_tried.wait())
    try:
        await asyncio.wait({tried, interrupt} if interrupt is not None else {tried}, timeout=WORKLOG_WAIT,
                           return_when=asyncio.FIRST_COMPLETED)
    finally:
        tried.cancel()
    up = worklog is not None and worklog.ready.is_set()
    log.log(logging.INFO if up else logging.WARNING, "[%s] waited %.0f s for the worklog service: %s", name,
            time.monotonic() - started, "it runs" if up else "it does not run; the agent starts without `wl`")


async def _start_worklog(guild: discord.Guild) -> None:
    delay = 60
    while True:
        try:
            await worklog.start(guild)
            if _worklog_tried is not None:
                _worklog_tried.set()  # the local API answers too: the waiting turns start their agents
            break
        except Exception:
            if worklog.ready.is_set():  # failed after starting (the local API): no retry
                log.exception("worklog failed to start; agents run without it")
                if _worklog_tried is not None:
                    _worklog_tried.set()
                return
            log.exception("worklog failed to start; retrying in %ds (agents run without it "
                          "until then)", delay)
            if _worklog_tried is not None:
                _worklog_tried.set()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 900)
    for inst in store.all():  # register agents that exist already
        if not inst.stopped:
            await worklog.register(_worker(inst), inst.channel_id, inst.session_id or "",
                                   f"{inst.provider} in {inst.workdir}")


async def _hub_command(text: str) -> str:
    """A command typed in the WhatsApp hub group (#1588): its reply."""
    if worklog is None or not worklog.ready.is_set():
        return "⏳ the worklog is still starting; try again in a minute."
    return await whatsapp_hub.handle(text, worklog.state, worklog.run)


async def _hub_forward(sender: str, text: str, task: int | None) -> None:
    """A worklog message to the hub (`wl send whatsapp-hub ...`): into the hub group."""
    if wa is not None:
        await wa.forward_to_hub(sender, text, task)


async def _worklog_notify(worker: str, text: str) -> None:
    inst = _instance_for_worker(worker)
    channel = client.get_channel(inst.channel_id) if inst else None
    if isinstance(channel, discord.TextChannel):
        await channel.send(text[:DISCORD_MSG_LIMIT])


_limit_task: asyncio.Task | None = None


def _start_limit_resumer() -> None:
    global _limit_task
    if _limit_task is None or _limit_task.done():
        _limit_task = asyncio.get_running_loop().create_task(_limit_resumer())


async def _limit_resumer() -> None:
    """Resume the turns a usage limit cut off, RESUME_AFTER seconds after their provider's reset."""
    while limits.pending():
        for channel_id, record in limits.due().items():
            inst = store.get(channel_id)
            channel = client.get_channel(channel_id)
            if inst is None or inst.stopped or not isinstance(channel, discord.TextChannel) or record is None:
                continue
            log.info("[%s] usage limit reset: resuming", inst.name)
            await channel.send(f"▶️ The {limits.provider_label(record.get('provider'))} usage limit has reset. "
                               "This agent continues now.")
            asyncio.get_running_loop().create_task(on_message_simple(channel, limits.prompt(record)))
        if not limits.pending():
            return
        at = limits.next_due() or time.time()
        _limit_wake.clear()
        try:
            await asyncio.wait_for(_limit_wake.wait(), min(300.0, max(1.0, at - time.time())))
        except asyncio.TimeoutError:
            pass


_limit_wake = asyncio.Event()


def _wake_limit_resumer() -> None:
    """A sign-in cleared a gate: the resumer checks the cut-off turns now."""
    if limits.pending():
        _limit_wake.set()
        _start_limit_resumer()


def _health_agent() -> Instance | None:
    """The instance told to prevent crashes: HEALTH_AGENT, else the one working in the harness repo."""
    live = [i for i in store.all() if not i.stopped]
    if config.HEALTH_AGENT:
        return next((i for i in live if i.name == config.HEALTH_AGENT or _slug(i.name) == config.HEALTH_AGENT), None)
    base = os.path.realpath(config.BASE_DIR)
    return next((i for i in live if os.path.realpath(os.path.expanduser(i.workdir)) == base), None)


_HEALTH_ORDERS = """\
Take preventive measures now, so this machine does not run out of memory and freeze (a hard crash
stops every agent and every job). Work quickly:
1. Find what uses and grows the memory. Each top process above names its owner (an agent, a unit,
   cron, a container or a heavy job); `wl status` shows what each agent works on. More detail:
   `ps -eo pid,user,rss,etime,args --sort=-rss | head -15`, the per-minute record in {mem_dir}.
2. Ask each owner to pause or reduce its job now: `wl send <worker> "..."`. Ask for fewer parallel
   workers, smaller batches, or a memory limit (`systemd-run --user -p MemoryMax=8G ...`).
3. If memory keeps falling and the owner does not act within a few minutes, stop or restart the job
   yourself. Prefer jobs that can restart (`docker restart`, `systemctl --user restart`). Never stop the
   harness, its agents, the desktop, sshd or the databases. Do not start heavy work yourself.
4. When it is safe, find the cause, and prevent a repeat (a memory limit, fewer workers, a fix).
5. Report in one short message what you did and what the owners must change.
At `critical`, the monitor already stops the biggest process that is safe to stop; check its actions."""


_IO_ORDERS = """\
This is a disk stall, not a lack of memory: a disk is saturated, so tasks wait for IO (also in
page-cache reclaim, which raises the memory pressure). Plenty of RAM is available. Do not stop,
restart or limit anything for memory, and do not restart containers: Docker is slow while the disk
is saturated, and a restart can leave a container stopped. Work quickly:
1. The top IO users above name their owners (an agent, a unit, a container or a heavy job);
   `wl status` shows what each agent works on. `heavy status` shows the disk budget: the heavy disk jobs
   (`--disk`) on each disk and their measured MB/s. More detail: `cat /proc/pressure/io`. Do not scan the
   busy disk (no du or find on it): that adds more IO.
2. Ask the owner of the biggest reader or writer to stop or limit it now: `wl send <worker> "..."`.
   {advice}
3. If the stall continues and the owner does not act within a few minutes, pause the job yourself
   (`kill -STOP <pid>` for your own processes, then `kill -CONT <pid>` later), and tell the owner.
4. When the disk is free again, find the cause. Then prevent a repeat (heavy, fewer parallel reads, or
   an IO limit that works on this disk; for a container, also a small `--memory` limit).
5. Report in one short message what you did and what the owners must change."""


_DISK_ORDERS = """\
Take preventive measures now, so the main disk does not fill up (a full disk stops every agent, the logs
and the harness). The monitor already cleaned safe caches{moved}. Work quickly:
1. Find what grew: `du -x -d2 -h ~ | sort -h | tail -20`, `docker system df`, and the jobs that write the
   most (`wl status`; ask agents what they write).
2. Ask owners to delete or shrink their data: `wl send <worker> "..."` (old builds, frame dumps, logs, temp
   folders, unused Docker images and volumes).
3. Move data that is not used to the secondary drive: `python -m harness.diskcare offload <folder>` (it
   leaves a symlink, so paths keep working; `restore <folder>` moves it back). Cold candidates:
{cands}
   Never move git repos, virtual environments, config folders, or data a running job uses.
4. Report in one short message what you did, how much space is free, and what owners must change."""


_TMP_ORDERS = """\
/tmp is a RAM disk (tmpfs): each GB in it takes a GB of RAM or swap. The rule: git worktrees, clones, builds,
APKs and other large output go on the SSD (`~/github/<repo>-wt-<name>`, a scratch folder under the home folder),
never in /tmp. The timer `discord-agent-tmpcare` already removed what was safe to remove (unused folders of done
work items, and unused folders unchanged for 24 h). Work quickly:
1. For each big entry above, find its owner: the work item number in its name (`wl show N`), the process that
   uses it (`fuser -v <path>`), or `ls -la <path>`.
2. Ask the owner to move it to the SSD or delete it now: `wl send <worker> "..."`. A git worktree with changes:
   the owner commits and pushes, or moves it (`git worktree move <path> ~/github/<repo>-wt-<name>`).
3. Never delete a folder that a process uses or a worktree with uncommitted or unpushed changes yourself.
4. Report in one short message what you did and what is left (`python -m harness.tmpcare status`)."""


async def _health_loop() -> None:
    """Tell the health agent to act when system health is warn or critical (harness/health.py)."""
    from . import diskcare, health, idlemon, idlewatch, iomon, memmon, tmpcare
    last_level, last_cause, last_sent = "ok", "memory", 0.0
    tmp_level, tmp_sent = "ok", 0.0
    warn_snap, held = None, 0  # what the last WARN turn saw; repeat WARNs held back since then
    cap_told: dict[str, float] = {}  # cgroup -> when its heavy job's owner was told it stalls at its cap (#1530)
    disk_level, disk_sent = "ok", 0.0
    watcher, idle_next = idlewatch.Watcher(), 0.0
    monitor = idlemon.Monitor()
    while True:
        await asyncio.sleep(20)
        if time.time() >= idle_next:
            idle_next = time.time() + idlewatch.EVERY
            try:
                await _idlewatch_tick(watcher, monitor)
            except Exception:
                log.exception("idle check failed")
        try:
            dstate = diskcare.read_state()
            if dstate and time.time() - dstate.get("ts", 0) < 1800:
                dl = dstate.get("level", "ok")
                rose = disk.LEVELS.index(dl) > disk.LEVELS.index(disk_level)
                again = dl != "ok" and time.time() - disk_sent > 3600
                disk_level = dl
                inst = _health_agent() if (rose or again) else None
                channel = client.get_channel(inst.channel_id) if inst else None
                if isinstance(channel, discord.TextChannel):
                    disk_sent = time.time()
                    cands = "\n".join(f"   - {c['gb']} GB, unchanged {c['days']} days: {c['path']}"
                                       for c in dstate.get("candidates", [])[:8]) or "   (none found)"
                    moved = [a["text"] for a in dstate.get("actions", []) if time.time() - a["ts"] < 3600
                             and a["text"].startswith("moved")]
                    prompt = (f"[System health: DISK {dl.upper()}] {dstate.get('path')} is {dstate.get('pct')}% "
                              f"used, {disk.fmt_bytes(dstate.get('free', 0))} free.\n"
                              + _DISK_ORDERS.format(cands=cands, moved=(" and moved: " + "; ".join(moved)) if moved else ""))
                    anchor = await channel.send(f"💾 **disk {dl}**: {dstate.get('pct')}% used, "
                                                f"{disk.fmt_bytes(dstate.get('free', 0))} free — taking preventive measures")
                    log.warning("[%s] disk %s: health agent told", inst.name, dl)
                    if not _steer(inst, anchor, prompt):
                        asyncio.get_running_loop().create_task(on_message_simple(channel, prompt, automated=True))
            tstate = tmpcare.read_state()
            if tstate and time.time() - tstate.get("ts", 0) < 1800:
                tl = tstate.get("level", "ok")
                tell = tl == "warn" and (tmp_level != "warn" or time.time() - tmp_sent > 3 * 3600)
                tmp_level = tl
                inst = _health_agent() if tell else None
                channel = client.get_channel(inst.channel_id) if inst else None
                if isinstance(channel, discord.TextChannel):
                    tmp_sent = time.time()
                    gb = 2**30
                    big = "\n".join(f"- {e['bytes'] / gb:.2f} GB {e['path']}" + (f" ({e['why']})" if e.get("why") else "")
                                    for e in tstate.get("top", []))
                    prompt = (f"[System health: /tmp WARN] /tmp holds {tstate['used'] / gb:.1f} GB "
                              f"(over {tstate['warn_bytes'] / gb:.0f} GB). Biggest entries:\n{big}\n" + _TMP_ORDERS)
                    anchor = await channel.send(f"🟠 **/tmp {tstate['used'] / gb:.1f} GB** (RAM disk; over "
                                                f"{tstate['warn_bytes'] / gb:.0f} GB) — asking the owners to move it")
                    log.warning("[%s] /tmp %.1f GB: health agent told", inst.name, tstate["used"] / gb)
                    if not _steer(inst, anchor, prompt):
                        asyncio.get_running_loop().create_task(on_message_simple(channel, prompt, automated=True))
            state = health.read_state()
            if not state or time.time() - state.get("ts", 0) > 120:
                continue
            quiet = state.get("quiet") or {}
            if quiet.get("near_cap") and quiet.get("worker") and worklog is not None \
                    and time.time() - cap_told.get(quiet["cg"], 0) > 3 * 3600:
                cap_told[quiet["cg"]] = time.time()
                text = (f"Health monitor: your {quiet.get('owner', 'job')} stalls at its own memory cap "
                        f"({quiet.get('current')} of {quiet.get('limit')} MiB, own memory pressure "
                        f"{quiet.get('some', 0):.0f}%). The machine has RAM free, so this is no system warning. "
                        "The job runs slowly: give it a higher --mem, or use less memory (smaller batches).")
                try:
                    await worklog.post({"op": "send", "by": f"harness@{_machine()}", "to": quiet["worker"],
                                        "text": text}, settle=0)
                    log.info("system health: told %s that its job stalls at its cap", quiet["worker"])
                except Exception:
                    log.exception("could not tell %s about its job at its memory cap", quiet["worker"])
            level, cause = state.get("level", "ok"), state.get("cause") or "memory"
            rose = health.LEVELS.index(level) > health.LEVELS.index(last_level) or (
                level != "ok" and cause != last_cause)
            again = level != "ok" and time.time() - last_sent > (600 if level == "critical" else 1800)
            last_level, last_cause = level, cause
            if not (rose or again):
                continue
            why = health.repeat_hold(state, warn_snap, time.time(), config.HEALTH_WARN_REPEAT_MIN * 60) \
                if cause == "memory" else None
            if why:
                last_sent, held = time.time(), held + 1
                log.info("system health warn: repeat WARN turn held back (%s)", why)
                continue
            inst = _health_agent()
            channel = client.get_channel(inst.channel_id) if inst else None
            if not isinstance(channel, discord.TextChannel):
                log.warning("system health %s, but no health agent to tell (set HEALTH_AGENT)", level)
                continue
            last_sent = time.time()
            note = (f"({held} repeat WARN{'s' if held != 1 else ''} held back since the last one: the same capped "
                    f"top user, steady RAM.)\n") if held and level == "warn" else ""
            warn_snap, held = (health.warn_snapshot(state), 0) if level == "warn" else (None, 0)
            top = "\n".join(f"- {(p['rss_mib'] + p['swap_mib']) / 1024:.1f} GB pid {p['pid']} [owner: {p.get('owner', '?')}]: "
                             f"{p['cmd'][:150]}" for p in state.get("top_mem", []))
            cpu = "\n".join(f"- {p['cpu_pct']}% pid {p['pid']} [owner: {p.get('owner', '?')}]: {p['cmd'][:120]}"
                             for p in state.get("top_cpu", [])[:3])
            acts = "\n".join(f"- {a['text']}" for a in state.get("actions", []) if time.time() - a["ts"] < 900)
            if cause == "io":
                users = "\n".join(f"- {line}" for line in iomon.fmt_users(state.get("top_io", []), 5, 150)) \
                    or "- (none over 1 MB/s in the last seconds)"
                kern = iomon.fmt_kernel(state.get("kernel_io", {}), state.get("disks", []))
                prompt = (f"[System health: {level.upper()} — DISK STALL] {'; '.join(state.get('reasons', []))}.\n"
                          f"Disks: {iomon.fmt_disks(state.get('disks', [])) or '?'}.\n"
                          + (f"{kern}\n" if kern else "")
                          + f"Top IO users:\n{users}\n"
                          + (f"Actions the monitor took:\n{acts}\n" if acts else "")
                          + _IO_ORDERS.format(advice=iomon.io_advice(iomon.stall_devices(state))))
            else:
                prompt = (f"[System health: {level.upper()}] {'; '.join(state.get('reasons', []))}. "
                          f"Swap {state.get('swap_used_pct')}% used.\n{note}Top memory:\n{top}\nTop CPU:\n{cpu}\n"
                          + (f"Actions the monitor took:\n{acts}\n" if acts else "")
                          + _HEALTH_ORDERS.format(mem_dir=memmon.DIR))
            shown = f"{'🔴' if level == 'critical' else '🟠'} **system health {level}" \
                    f"{' (disk stall)' if cause == 'io' else ''}**: " \
                    f"{'; '.join(state.get('reasons', []))} — taking preventive measures"
            anchor = await channel.send(shown[:DISCORD_MSG_LIMIT])
            log.warning("[%s] system health %s: health agent told", inst.name, level)
            if not _steer(inst, anchor, prompt):
                asyncio.get_running_loop().create_task(on_message_simple(channel, prompt, automated=True))
        except Exception:
            log.exception("health loop failed")


def _agent_status(inst: Instance) -> coordinator.AgentStatus:
    """The coordinator's view of one instance (harness/coordinator.py)."""
    lock = _channel_locks.get(inst.channel_id)
    state, idle = coordinator.agent_state(
        inst, _active_turns.get(inst.channel_id), lock is not None and lock.locked(),
        _snowflake_time(inst.last_message_id), _turn_ended.get(inst.channel_id, 0), _BOOT)
    provider = coordinator.next_provider(inst)
    return coordinator.AgentStatus(_worker(inst) or "", state, idle, provider,
                                   coordinator.background_ok(provider))


def _agent_statuses() -> list[coordinator.AgentStatus]:
    """The coordinator's view of each agent this bot runs."""
    return [_agent_status(inst) for inst in store.all() if _worker(inst)]


def _idlewatch_agents() -> list[dict]:
    """The state of each agent this bot runs, for the idle checker (harness/idlewatch.py) and the idle
    monitor (harness/idlemon.py): also the last provider output of a foreground turn, the end of the
    last turn, the session (its Claude task output files) and if its provider runs subagents."""
    out = []
    for inst in store.all():
        if not _worker(inst):
            continue
        a = _agent_status(inst)
        turn = _active_turns.get(inst.channel_id)
        out.append({"worker": a.worker, "state": a.state, "idle": a.idle, "bg_ok": a.background_ok,
                    "last_event": turn.get("last_event_at") if turn and not turn.get("waiting_background") else None,
                    "turn_end": _turn_ended.get(inst.channel_id, 0.0), "session": inst.session_id or ""})
    return out


async def _coordinator_report(text: str) -> None:
    """Tell the health agent about ready work items the assignment rule could not place."""
    inst = _health_agent()
    channel = client.get_channel(inst.channel_id) if inst else None
    if not isinstance(channel, discord.TextChannel):
        log.warning("assignment rule findings, but no health agent to tell (set HEALTH_AGENT)")
        return
    anchor = await _worklog_anchor(channel, ("🧭 " + text.splitlines()[0])[:DISCORD_MSG_LIMIT], text)
    if not _steer(inst, anchor, text):
        asyncio.get_running_loop().create_task(on_message_simple(channel, text, automated=True))


async def _idlewatch_tick(watcher, monitor=None) -> None:
    """Sample the agents and the worklog; every 30 min log notable findings.
    Then the idle monitor (harness/idlemon.py) measures and acts. Findings and alerts go to the log
    only, not to Discord: the user found those posts noise."""
    if worklog is None or not worklog.ready.is_set():
        return
    agents = _idlewatch_agents()
    message = watcher.tick(worklog, agents)  # it also writes the report and acts
    alerts: list[str] = []
    if monitor is not None:
        try:
            alerts = await monitor.tick(worklog, agents, cancel_update=_cancel_queued_update,
                                        update_rec=update_queue.active())
        except Exception:
            log.exception("idle monitor failed")
    for a in alerts:  # the log only: the user found these posts noise (the agents get their own prompts)
        log.info("idle monitor alert: %s", a)
    if message:  # the log only: the user found the idle check posts noise
        log.info("idle check findings: %s", message[:2000])


def _worklog_active(worker: str) -> bool:
    inst = _instance_for_worker(worker)
    return bool(inst and inst.channel_id in _active_turns)


def _worklog_activity(worker: str) -> str | None:
    """A short description of the worker's active turn for `wl status`."""
    inst = _instance_for_worker(worker)
    if inst is None:
        return None
    turn = _active_turns.get(inst.channel_id)
    if turn is None:
        lock = _channel_locks.get(inst.channel_id)
        return "channel busy between turns" if lock is not None and lock.locked() else None
    if turn.get("waiting_background"):
        return None  # work can be offered into the running session
    return (f"turn running {_fmt_duration(time.time() - turn['started_at'])}, "
            f"last output {_fmt_duration(time.time() - turn['last_event_at'])} ago, "
            f"{turn['tools']} tools")


def _worklog_idle_for(worker: str) -> float | None:
    """Seconds this worker's agent has been idle; None if it is busy, stopped, or unused lately."""
    inst = _instance_for_worker(worker)
    return _agent_status(inst).idle if inst is not None else None


def _snowflake_time(message_id: str | int | None) -> float | None:
    try:
        return ((int(message_id) >> 22) + 1420070400000) / 1000
    except (TypeError, ValueError):
        return None


_BOOT = time.time()


# A check-in reminder queued as its own turn is re-checked when that turn
# starts: the item may be done or checked in on while the reminder waited.
_CHECKIN_REMINDER = re.compile(r"Check in on #(\d+)")


def _checkin_reminder_stale(worker: str, num: int, now: float | None = None) -> str | None:
    """Why a queued check-in reminder no longer needs a turn; None if it still does."""
    if worklog is None or not worklog.ready.is_set():
        return None
    now = time.time() if now is None else now
    task = worklog.state.tasks.get(num)
    if task is None or task.owner != worker or task.status != "claimed":
        return f"#{num} is no longer claimed by {worker}"
    if now - task.checkin_at < REMIND_AT:
        return f"#{num} was checked in on meanwhile"
    return None


# An idle monitor prompt (harness/idlemon.py) about claims is re-checked when its queued turn
# starts. While the agent's turn runs and the prompt cannot be steered in (a long turn, a
# provider with no steering), the prompt waits for the channel lock; on 12-09 such prompts
# waited 2-6 h and then ran for items that were done or released long before.
_IDLEMON_KIND = re.compile(r"^(?:\[Worklog reminder\] )?\[Idle monitor: ([^\]]+)\]")
_IDLEMON_CLAIM = re.compile(r"#(\d+) \(([^()\s]+)\)")
# Prompts about live claims: obsolete when no named claim is still held by its owner.
_IDLEMON_CLAIM_KINDS = ("claims with no progress", "linked job stalled", "linked job not found",
                        "linked job ended")


def _idlemon_stale(text: str) -> str | None:
    """Why a queued idle monitor prompt no longer needs a turn; None if it still does (or is no
    claim prompt). "#N (owner)" names each claim. A claim prompt is obsolete when none of its
    claims is still held by the owner it names; a "claims released" prompt is obsolete when none
    of its work items is still open."""
    kind = _IDLEMON_KIND.match(text)
    if kind is None or worklog is None or not worklog.ready.is_set():
        return None
    kind = kind.group(1)
    named = [(int(n), owner) for n, owner in _IDLEMON_CLAIM.findall(text)]
    if not named:
        return None
    tasks = worklog.state.tasks
    if kind in _IDLEMON_CLAIM_KINDS:
        for num, owner in named:
            task = tasks.get(num)
            if task is not None and task.status == "claimed" and task.owner == owner:
                return None
        return f"idle monitor ({kind}): {', '.join(f'#{n}' for n, _ in named)} no longer claimed as named"
    if kind == "claims released":
        for num, _ in named:
            task = tasks.get(num)
            if task is not None and task.status == "open":
                return None
        return f"idle monitor ({kind}): {', '.join(f'#{n}' for n, _ in named)} no longer open"
    return None


async def _reminder_turn(
    worker: str, num: int, channel: discord.TextChannel, prompt: str, anchor: discord.Message
) -> None:
    ran = await on_message_simple(channel, prompt, skip_if=lambda: _checkin_reminder_stale(worker, num),
                                  automated=True, anchor=anchor)
    if not ran:
        await _discord_cosmetic(
            anchor.edit(content=f"{anchor.content} — obsolete, no turn needed"),
            f"obsolete check-in reminder for #{num}",
        )


# A dispatched work item starts "Work item #N ... is claimed for you". A queued
# dispatch turn is re-checked when it starts: the claim may be gone by then.
_DISPATCHED_ITEM = re.compile(r"Work item #(\d+) .*is claimed for you")


def _dispatch_stale(worker: str, num: int) -> str | None:
    """Why a queued dispatch turn no longer needs to run; None if the claim still holds."""
    if worklog is None or not worklog.ready.is_set():
        return None
    task = worklog.state.tasks.get(num)
    if task is None or task.status != "claimed" \
            or not (task.owner == worker or task.owner.startswith(worker + "/")):
        return f"#{num} is no longer claimed by {worker}"
    return None


async def _dispatch_turn(
    worker: str, num: int, channel: discord.TextChannel, prompt: str, anchor: discord.Message,
    held: tuple[str, str, str] | None = None,
) -> None:
    ran = await on_message_simple(
        channel, prompt,
        skip_if=lambda: (held and _held_for_update(*held)) or _dispatch_stale(worker, num), automated=True,
        anchor=anchor)
    if not ran:
        await _discord_cosmetic(
            anchor.edit(content=f"{anchor.content} — obsolete, no turn needed"),
            f"obsolete dispatch of #{num}",
        )


# An offer says "... and #N (p2, topic) is open". A queued offer turn is re-checked
# when it starts: the work item may be claimed, done or dropped by then.
_OFFERED_ITEM = re.compile(r"You have no claimed work item, and #(\d+) ")


def _offer_stale(worker: str, num: int) -> str | None:
    """Why a queued offer no longer needs a turn; None if the work item is still open."""
    if worklog is None or not worklog.ready.is_set():
        return None
    task = worklog.state.tasks.get(num)
    if task is None or task.status != "open":
        return f"#{num} is no longer open"
    return None


async def _offer_turn(
    worker: str, num: int, channel: discord.TextChannel, prompt: str, anchor: discord.Message,
    held: tuple[str, str, str] | None = None,
) -> None:
    ran = await on_message_simple(
        channel, prompt,
        skip_if=lambda: (held and _held_for_update(*held)) or _offer_stale(worker, num), automated=True,
        anchor=anchor)
    if not ran:
        await _discord_cosmetic(
            anchor.edit(content=f"{anchor.content} — obsolete, no turn needed"),
            f"obsolete offer of #{num}",
        )


class _QuietAnchor:
    """Stands in for the channel post of a worklog delivery when WORKLOG_CHANNEL_ECHO is off.

    The agent gets the prompt as before (steered into the running turn, or as a turn of its
    own); the channel shows nothing. Reactions and the "obsolete" edit do nothing. A prompt
    that was steered but not read when the turn ended gets a turn of its own (see _run_turn).
    """

    _last_id = 0

    def __init__(self, channel: discord.TextChannel, content: str):
        _QuietAnchor._last_id -= 1
        self.id = _QuietAnchor._last_id  # negative: never the id of a Discord message
        self.channel = channel
        self.content = content

    async def add_reaction(self, emoji: str) -> None:
        return None

    async def edit(self, **kwargs) -> None:
        return None


async def _worklog_anchor(channel: discord.TextChannel, shown: str, prompt: str, echo: bool = False):
    """The anchor of a worklog delivery: a post in the channel when echoed, else a _QuietAnchor."""
    if echo or config.WORKLOG_CHANNEL_ECHO:
        return await channel.send(shown)
    return _QuietAnchor(channel, prompt)


async def _worklog_deliver(worker: str, sender: str, text: str) -> None:
    """Hand a worklog message to the agent: into its running turn, or as a new turn.

    The channel shows it only with WORKLOG_CHANNEL_ECHO, or when a person sent it (their own
    words give the agent's reply its context)."""
    inst = _instance_for_worker(worker)
    channel = client.get_channel(inst.channel_id) if inst else None
    if inst is None or inst.stopped or not isinstance(channel, discord.TextChannel):
        return
    if update_queue.holds(sender):
        update_queue.hold(worker, sender, text)
        log.info("[%s] worklog message from %s held until the pending harness update", inst.name, sender)
        return
    focus = _focus(inst)
    if focus and focus_mod.holds(sender):
        focus_mod.hold(worker, sender, text)
        log.info("[%s] worklog message from %s held until the focus on #%d ends", inst.name, sender, focus["task"])
        return
    if config.DIGEST_MIN > 0 and (why := mailbatch.low_value(sender, text)):
        turn = _active_turns.get(inst.channel_id)
        if not (_can_steer(inst) and turn is not None and not turn.get("waiting_background")):
            # No turn works now: this message alone would start one (a full context read). It waits.
            mailbatch.hold(worker, sender, text)
            log.info("[%s] worklog message from %s held for the next turn (%s)", inst.name, sender, why)
            return
    if sender == "harness":
        prompt, shown = f"[Worklog reminder] {text}", f"⏰ {text}"
    elif sender == "harness:offer":
        prompt, shown = f"[Worklog: open work item for you]\n{text}", f"📥 **worklog**: {text.splitlines()[0]}"
    elif sender == "harness:dispatch":
        prompt = f"[Worklog: work item claimed for you — do it now]\n{text}"
        shown = f"🛠️ **worklog**: {text.splitlines()[0]}"
    else:
        prompt = (f"[Worklog message from {sender}]\n{text}\n"
                  f'(If the message needs an answer, reply with `wl send {sender} "..."`. '
                  'Do not reply to acknowledgements.)')
        if focus and PERSON_RE.match(sender):
            prompt = f"{focus_mod.priority_tag(focus['task'])}\n{prompt}"
        shown = f"✉️ **worklog** from `{sender}`: {text}"
    if len(shown) > DISCORD_MSG_LIMIT:  # the agent gets all of a long message; the channel shows its start
        shown = shown[:DISCORD_MSG_LIMIT - 60] + f"… ({len(text)} characters; the agent has all of it)"
    # A person's mail (a dashboard reply, OK or Done) is not posted either: the agent's answer
    # starts with a short context line instead (_reply_context).
    anchor = await _worklog_anchor(channel, shown, prompt)
    if PERSON_RE.match(sender):
        item = _RE_ITEM.match(text)
        if isinstance(anchor, _QuietAnchor):
            _reply_context[prompt] = _reply_line(text)
            while len(_reply_context) > 200:  # answers that never came
                _reply_context.pop(next(iter(_reply_context)))
        _person_mail[anchor.id] = (sender, int(item.group(1)) if item else None)
        while len(_person_mail) > 200:  # answers that never came
            _person_mail.pop(next(iter(_person_mail)))
    log.info("[%s] worklog message from %s delivered", inst.name, sender)
    if _steer(inst, anchor, prompt):
        return
    held = (worker, sender, text)
    if sender == "harness" and (match := _CHECKIN_REMINDER.match(text)):
        asyncio.get_running_loop().create_task(
            _reminder_turn(worker, int(match.group(1)), channel, prompt, anchor))
    elif sender == "harness:dispatch" and (match := _DISPATCHED_ITEM.match(text)):
        asyncio.get_running_loop().create_task(
            _dispatch_turn(worker, int(match.group(1)), channel, prompt, anchor, held))
    elif sender == "harness:offer" and (match := _OFFERED_ITEM.match(text)):
        asyncio.get_running_loop().create_task(
            _offer_turn(worker, int(match.group(1)), channel, prompt, anchor, held))
    else:
        asyncio.get_running_loop().create_task(
            on_message_simple(channel, prompt,
                              skip_if=lambda: _held_for_update(*held) or _idlemon_stale(prompt),
                              automated=not PERSON_RE.match(sender), anchor=anchor))


def _reply_line(text: str) -> str:
    """The first line of an agent's answer to a person's worklog message that the channel did not show."""
    item = _RE_ITEM.match(text)
    body = " ".join(text[item.end() if item else 0:].split())
    snippet = body[:80] + ("…" if len(body) > 80 else "")
    return f"-# ↩️ re {f'#{item.group(1)} ' if item else ''}(your dashboard message): {snippet}"


async def _digest_loop() -> None:
    """Deliver held no-answer worklog mail (harness/mailbatch.py) when the oldest waited
    DIGEST_MIN minutes and the agent has no turn that would take it first."""
    while True:
        await asyncio.sleep(60)
        try:
            for worker in mailbatch.due():
                inst = _instance_for_worker(worker)
                channel = client.get_channel(inst.channel_id) if inst else None
                if inst is None or inst.stopped or not isinstance(channel, discord.TextChannel):
                    continue
                lock = _channel_locks.get(inst.channel_id)
                if inst.channel_id in _active_turns or (lock is not None and lock.locked()):
                    continue  # the turn that runs or waits takes the mail at its start
                items = mailbatch.take(worker)
                if not items:
                    continue
                log.info("[%s] digest of %d held worklog message(s)", inst.name, len(items))
                asyncio.get_running_loop().create_task(
                    on_message_simple(channel, mailbatch.digest(items), automated=True))
        except Exception:
            log.exception("worklog digest loop failed")


def _held_for_update(worker: str, sender: str, text: str) -> str | None:
    """skip_if for a queued worklog turn: while a harness update is pending, it does not start;
    the update keeps it and delivers it afterwards."""
    if not update_queue.holds(sender):
        return None
    update_queue.hold(worker, sender, text)
    return "held until the pending harness update"


def _channel_allowed(channel) -> bool:
    return guard.channel_allowed(
        channel,
        category_id=config.CATEGORY_ID,
        shared=config.SHARED_CHANNELS,
        instance_channel_ids={i.channel_id for i in store.all()},
    )


@client.event
async def on_guild_role_create(role: discord.Role) -> None:
    # A bot joined the server: let its role into the (hidden) #worklog.
    if worklog and worklog.ready.is_set() and role.is_bot_managed():
        await worklog.lock(role.guild)


@client.event
async def on_message(message: discord.Message) -> None:
    if worklog and worklog.channel and message.channel.id == worklog.channel.id:
        await worklog.ingest(message)
        return
    if message.author.bot or not message.guild:
        return
    inst = store.get(message.channel.id)
    if inst is None or inst.stopped:
        return
    log.info(
        "[%s] message from %s in #%s: %.160s",
        inst.name, message.author, message.channel.name, message.content,
    )
    if _is_stop_word(message.content) and _interrupt(inst, message.author.display_name, drop_queue=True):
        await _react(message, "⏹️")
        return
    if (match := _FOCUS_TEXT.match(message.content.strip())):
        await message.channel.send(await _focus_command(inst, message.author, match[1], match[2]))
        return
    if (redirect := _redirect_text(message.content)) and _interrupt(
        inst, message.author.display_name, drop_queue=True
    ):
        await _react(message, "⏹️")
        turn = pending.add(message.id, redirect, channel_id=message.channel.id)
        await _process_user_message(inst, message, turn)
        return
    if focus := _focus(inst):
        # The person talks to the agent in focus: their message goes first, and the focus stays on.
        _renew_focus(inst, focus)
        text = f"{focus_mod.priority_tag(focus['task'])}\n{message.content}"
        if _steer(inst, message, text):
            return
        await _process_user_message(inst, message, pending.add(message.id, text, channel_id=message.channel.id))
        return
    if _steer(inst, message):
        if notice := _busy_notice(inst, steered=True):
            await message.channel.send(notice)
        if wa:
            _wa_task(wa.send_text(inst, f"💬 *{message.author.display_name}* (Discord):\n{message.content}"))
        return
    await _process_user_message(inst, message)


async def _hard_stop_after(inst: Instance, turn: dict, grace: float) -> None:
    """Kill the CLI if a graceful interrupt hasn't ended the turn in time."""
    await asyncio.sleep(grace)
    if _active_turns.get(inst.channel_id) is turn and not turn["interrupt"].is_set():
        log.warning("[%s] still running %.0fs after the interrupt; killing it", inst.name, grace)
        turn["interrupt"].set()


def _can_steer(inst: Instance) -> bool:
    """The instance has a running turn that takes input now."""
    turn = _active_turns.get(inst.channel_id)
    return not (
        not config.STEER_RUNNING_TURNS
        or turn is None
        or turn["control"] is None
        or not turn["live_input"]
        or turn["interrupted_by"]
        or turn["interrupt"].is_set()
    )


def _steer(inst: Instance, message: discord.Message, text: str | None = None) -> bool:
    """Send a message straight into the running turn, if the agent can take it.

    Returns False when it should be queued as a turn of its own instead.
    """
    turn = _active_turns.get(inst.channel_id)
    if not _can_steer(inst):
        return False
    text = text if text is not None else message.content
    turn["steered"][turn["control"].send(text, person=_from_person(message))] = message
    pending.remember(message.id, text)
    log.info("[%s] message %s sent into the running turn", inst.name, message.id)
    _wa_task(_react(message, "⏩"))
    return True


# A message that's only one of these, sent while a turn runs, interrupts it.
_STOP_WORDS = {"stop", "!stop", "⏹️", "⏹"}


def _redirect_text(text: str) -> str | None:
    """For "! new instructions": the instructions; None for anything else.

    Sent while a turn runs, such a message interrupts it and becomes the next turn.
    """
    text = text.strip()
    if not text.startswith("!") or _is_stop_word(text):
        return None
    return text[1:].strip() or None


def _is_stop_word(text: str) -> bool:
    return text.strip().lower().rstrip(".!") in _STOP_WORDS or text.strip() in _STOP_WORDS


def _interrupt(inst: Instance, by: str, *, drop_queue: bool) -> tuple[bool, int] | None:
    """Stop the turn running in the instance's channel; returns (stopped, dropped).

    None when no turn is running, so a plain "stop" with nothing to stop is sent
    to the agent as an ordinary message.
    """
    turn = _active_turns.get(inst.channel_id)
    if turn is None or turn["interrupt"].is_set() or turn["interrupted_by"]:
        return None
    turn["interrupted_by"] = by
    if turn["control"] is not None:
        # Like pressing Esc in the CLI: the agent stops at once and stays usable.
        turn["control"].interrupt()
        asyncio.get_running_loop().create_task(_hard_stop_after(inst, turn, config.INTERRUPT_GRACE))
    else:
        turn["interrupt"].set()  # no live input: the CLI is killed
    dropped = pending.drop_channel(inst.channel_id) if drop_queue else 0
    log.info("[%s] interrupted by %s (%d queued message(s) dropped)", inst.name, by, dropped)
    return True, dropped


async def _mirror_reply(
    inst: Instance, text: str, png: bytes | None, html_block: str | None,
    table_pngs: list[bytes] = (),
) -> None:
    """Echo a finished agent reply into the instance's WhatsApp group, in order."""
    assert wa is not None
    await wa.typing(inst, False)
    await wa.send_text(inst, text)
    for n, table_png in enumerate(table_pngs, 1):
        await wa.send_image(inst, table_png, caption=f"table {n}")
    if png:
        await wa.send_image(inst, png, caption=f"{inst.name} output")
        await wa.send_document(
            inst, html_block.encode(), f"{_slug(inst.name)}-output.html", "text/html"
        )


async def _react(message: discord.Message, emoji: str) -> None:
    await _discord_cosmetic(message.add_reaction(emoji), f"reaction {emoji}")


async def _process_user_message(
    inst: Instance, message: discord.Message, turn: PendingTurn | None = None,
    *, catch_up: bool = False,
) -> None:
    """Run a turn for a Discord message (or for an edit of one, when turn is given).

    Registered before the first await, so an edit or delete that arrives while
    the message waits for the channel is applied to it. A catch-up message that
    the agent got while it waited (e.g. in the turn it waited for) is skipped.
    When a turn that takes input runs, or starts first, the message goes into it.
    """
    global _last_channel_id
    fresh = turn is None
    turn = turn or pending.add(message.id, message.content, channel_id=message.channel.id)
    _last_channel_id = message.channel.id

    def obsolete() -> bool:
        if turn.deleted:
            log.info("[%s] message %s deleted before its turn; skipped", inst.name, message.id)
            return True
        if catch_up and delivered.seen(message.channel.id, message.id):
            log.info("[%s] catch-up message %s was already given to the agent; skipped", inst.name, message.id)
            return True
        return False

    def give() -> bool:
        if obsolete():
            return True
        if not _steer(inst, message, turn.prompt()):
            return False
        # Finished at once: from now on, _edit_steered and _drop_deleted handle an edit or a delete.
        turn.started = True
        pending.finish(turn)
        return True

    if not _can_steer(inst) and (notice := _busy_notice(inst, steered=False)):
        await message.channel.send(notice)
    if wa:
        verb = "edited" if turn.edit_of is not None else "(Discord)"
        _wa_task(wa.send_text(inst, f"💬 *{message.author.display_name}* {verb}:\n{turn.content}"))
    try:
        if fresh and config.SEND_DELAY > 0 and inst.channel_id not in _active_turns:
            # Give a just-sent message a moment, so deleting it (wrong channel) or
            # fixing a typo happens before the agent ever sees it.
            async with message.channel.typing():
                await asyncio.sleep(config.SEND_DELAY)
        async with _channel_turn(inst, give, person=_from_person(message)) as mine:
            if not mine or obsolete():
                return
            turn.started = True
            delivered.add(message.channel.id, message.id)
            _running_message[message.channel.id] = (message.id, turn.content)
            try:
                async with message.channel.typing():
                    status_msg = await asyncio.wait_for(
                        message.channel.send("🤔 …"), DISCORD_REPLY_TIMEOUT
                    )
                    await _run_turn_recovering(inst, turn.prompt(), status_msg)
            finally:
                if _running_message.get(message.channel.id, (None,))[0] == message.id:
                    _running_message.pop(message.channel.id, None)
        _move_marker(inst, message.id)
        await _react(message, "✅")
    except Exception:
        log.exception("message turn failed for %s", inst.name)
        await _react(message, "❌")
    finally:
        if pending.holds(turn):  # not when give() finished it: an edit since then is newer
            pending.finish(turn)


def _move_marker(inst: Instance, message_id: int) -> None:
    """Move the catch-up marker to a message that the agent got: only forward, and not past an older
    message that still waits (a catch-up after a restart must find that one)."""
    turn = _active_turns.get(inst.channel_id)
    steered = turn["steered"].values() if turn else ()
    if (store.get(inst.channel_id) is not inst  # /delete'd mid-turn
            or int(inst.last_message_id or 0) >= message_id
            or pending.older_waits(inst.channel_id, message_id)
            or any(0 < m.id < message_id and _from_person(m) for m in steered)):
        return
    inst.last_message_id = str(message_id)
    store.put(inst)


@client.event
async def on_raw_message_edit(payload: discord.RawMessageUpdateEvent) -> None:
    data = payload.data
    if "content" not in data or (data.get("author") or {}).get("bot"):
        return
    inst = store.get(payload.channel_id)
    if inst is None or inst.stopped:
        return
    if await _edit_steered(inst, payload.message_id, data["content"], payload.message):
        return
    outcome, turn = pending.edit(payload.message_id, data["content"], channel_id=payload.channel_id)
    if outcome == "updated":
        log.info("[%s] queued message %s edited before its turn", inst.name, payload.message_id)
        await _react(payload.message, "✏️")
    elif outcome == "followup":
        log.info("[%s] message %s edited after the agent saw it; follow-up queued",
                 inst.name, payload.message_id)
        asyncio.get_running_loop().create_task(
            _process_user_message(inst, payload.message, turn)
        )


def _steered_entry(inst: Instance, message_id: int) -> tuple[dict, str] | None:
    """(running turn, id in it) for a Discord message that was sent into that turn."""
    turn = _active_turns.get(inst.channel_id)
    if turn is None or turn["control"] is None:
        return None
    for sent_id, msg in turn["steered"].items():
        if msg.id == message_id:
            return turn, sent_id
    return None


async def _edit_steered(inst: Instance, message_id: int, text: str, message) -> bool:
    """Apply an edit to a message sent into the running turn; False if it wasn't."""
    found = _steered_entry(inst, message_id)
    if found is None:
        return False
    turn, sent_id = found
    old = pending.last_text(message_id)
    if text == old:
        return True  # nothing changed (Discord sends an edit when adding a link preview)
    pending.remember(message_id, text)
    control = turn["control"]
    if control.edit(sent_id, text):
        log.info("[%s] message %s edited while held; the agent gets the new text", inst.name, message_id)
    else:
        # Already handed over: tell the agent within the same turn.
        turn["steered"][control.send(
            _EDIT_NOTE + text, person=True
        )] = message
        log.info("[%s] message %s edited after the agent got it; correction sent", inst.name, message_id)
    await _react(message, "✏️")
    return True


def _drop_deleted(channel_id: int, message_ids) -> None:
    inst = store.get(channel_id)
    if inst is None:
        return
    for message_id in message_ids:
        if (found := _steered_entry(inst, message_id)) is not None:
            turn, sent_id = found
            turn["steered"].pop(sent_id)
            if turn["control"].withdraw(sent_id):
                log.info("[%s] message %s deleted while held; the agent never sees it", inst.name, message_id)
            else:
                old = pending.last_text(message_id) or ""
                turn["control"].send(
                    "[The user deleted one of their messages, so disregard it:]\n" + old
                )
                log.info("[%s] message %s deleted after the agent got it; retraction sent",
                         inst.name, message_id)
            pending.delete(message_id)
            continue
        running = _running_message.get(channel_id)
        if running and running[0] == message_id and _interrupt(
            inst, "the message being deleted", drop_queue=False
        ):
            _disregard_notes[channel_id] = (
                "[The user deleted the message you were just working on, so disregard it and "
                "anything you did for it, unless they ask again. It said:]\n" + running[1][:500]
            )
            log.info("[%s] message %s deleted while its turn ran; stopped the turn", inst.name, message_id)
            pending.delete(message_id)
            continue
        if pending.delete(message_id):
            log.info("[%s] message %s deleted while queued; dropped", inst.name, message_id)
            if wa:
                _wa_task(wa.send_text(inst, "🗑️ a queued Discord message was deleted before the agent saw it"))


@client.event
async def on_raw_message_delete(payload: discord.RawMessageDeleteEvent) -> None:
    _drop_deleted(payload.channel_id, [payload.message_id])


@client.event
async def on_raw_bulk_message_delete(payload: discord.RawBulkMessageDeleteEvent) -> None:
    _drop_deleted(payload.channel_id, payload.message_ids)


async def _process_whatsapp_message(inst: Instance, text: str, sender: str) -> None:
    """A turn typed in the instance's WhatsApp group: echo to Discord, then run it."""
    global _last_channel_id
    assert wa is not None
    # WhatsApp connects (and replays queued messages) before Discord is ready.
    await client.wait_until_ready()
    if whatsapp_hub.is_help(text):
        await wa.send_text(inst, whatsapp_hub.group_help(inst.name, _worker(inst) or inst.name))
        return
    if inst.stopped:
        await wa.send_text(inst, f"⏸️ {inst.name} is stopped — `/resume name:{inst.name}` in Discord.")
        return
    channel = client.get_channel(inst.channel_id)
    if not isinstance(channel, discord.TextChannel):
        await wa.send_text(inst, f"⚠️ {inst.name}'s Discord channel is gone — `/resume` it there first.")
        return
    if _is_stop_word(text) and _interrupt(inst, sender, drop_queue=True):
        await channel.send(f"⏹️ **{sender}** interrupted the agent from WhatsApp.")
        return
    if (redirect := _redirect_text(text)) and _interrupt(inst, sender, drop_queue=True):
        await channel.send(f"⏹️ **{sender}** interrupted the agent from WhatsApp.")
        text = redirect
    _last_channel_id = channel.id
    echo = f"📱 **{sender}** (WhatsApp):\n{text}"
    try:
        mirror = await channel.send(echo[:DISCORD_MSG_LIMIT])
    except discord.HTTPException:
        log.exception("[%s] could not mirror whatsapp message to Discord", inst.name)
        mirror = None
    if mirror is not None and _steer(inst, mirror, text):
        return
    if notice := _busy_notice(inst, steered=False):
        await channel.send(notice)
    try:
        give = (lambda: _steer(inst, mirror, text)) if mirror is not None else None
        async with _channel_turn(inst, give, person=True) as mine:
            if not mine:
                return
            async with channel.typing():
                status_msg = await asyncio.wait_for(channel.send("🤔 …"), DISCORD_REPLY_TIMEOUT)
                await _run_turn_recovering(inst, text, status_msg)
        if mirror:
            await mirror.add_reaction("✅")
    except Exception:
        log.exception("whatsapp turn failed for %s", inst.name)
        if mirror:
            await mirror.add_reaction("❌")
        await wa.send_text(inst, "❌ harness error while running the agent (see logs)")


def _already_taken(inst: Instance, message_id: int) -> bool:
    """The harness already has this Discord message: given to the agent (now or before a
    restart), queued for a turn, running as the current turn, or sent into the running turn.

    The catch-up marker (last_message_id) can be behind these messages, so a catch-up after a
    gateway reconnect during a long turn sees them again (#2404)."""
    running = _running_message.get(inst.channel_id)
    return bool(
        delivered.seen(inst.channel_id, message_id)
        or pending.queued(message_id)
        or (running and running[0] == message_id)
        or _steered_entry(inst, message_id)
    )


CATCH_UP_MAX_AGE = 24 * 3600  # seconds


async def _catch_up(inst: Instance) -> None:
    """Process user messages that arrived while the harness was offline.

    Uses the per-channel last-processed message id as a persistent marker, so
    a restart after a crash or a long downtime still answers everything sent
    to managed channels in the meantime. A message older than CATCH_UP_MAX_AGE
    is skipped when the agent already got a newer one: it was not missed in a
    downtime, the record of delivered messages just doesn't have it (#2956).
    """
    if not inst.last_message_id or inst.stopped:
        return
    channel = client.get_channel(inst.channel_id)
    if not isinstance(channel, discord.TextChannel):
        log.warning("catch-up: channel %s for %s not in cache", inst.channel_id, inst.name)
        return
    log.info("catching up in #%s since message %s", channel.name, inst.last_message_id)
    newest = delivered.newest(inst.channel_id)
    tasks = []
    try:
        async for msg in channel.history(
            after=discord.Object(id=int(inst.last_message_id)), oldest_first=True, limit=None
        ):
            if msg.type is not discord.MessageType.default or msg.author.bot:
                continue
            if _already_taken(inst, msg.id):
                log.info("[%s] catch-up: message %s was already given to the agent; skipped",
                         inst.name, msg.id)
                continue
            if msg.id < newest and time.time() - (_snowflake_time(msg.id) or 0) > CATCH_UP_MAX_AGE:
                log.info("[%s] catch-up: message %s is older than 24 h and than the newest delivered message; "
                         "skipped", inst.name, msg.id)
                continue
            # All at once, in order: the first becomes a turn and the others go into it.
            turn = pending.add(msg.id, msg.content, channel_id=inst.channel_id)
            tasks.append(asyncio.ensure_future(_process_user_message(inst, msg, turn, catch_up=True)))
    except discord.Forbidden:
        log.warning(
            "catch-up skipped for %s: bot lacks 'Read Message History' in that channel — "
            "grant it to the bot's role (Server Settings → Roles → bot role)",
            inst.name,
        )
    except Exception:
        log.exception("catch-up failed for %s", inst.name)
    for failed in await asyncio.gather(*tasks, return_exceptions=True):
        if isinstance(failed, Exception):
            log.error("catch-up message failed for %s: %r", inst.name, failed)


def _model_label(inst: Instance) -> str:
    return get_provider(inst.provider).resolve_model(inst.model) or "CLI default"


async def _workdir_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[discord.app_commands.Choice[str]]:
    """Browse folders one level at a time, starting from the home directory."""
    recent = sorted({i.workdir for i in store.all()})
    return [
        discord.app_commands.Choice(name=name, value=value)
        for name, value in workdirs.suggest(current, Path.home(), recent)
    ]


async def _model_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[discord.app_commands.Choice[str]]:
    """Suggest "provider:alias" for every provider's models.

    The current channel's provider is listed first; a provider already picked in
    the command narrows the list to that provider.
    """
    inst = store.get(interaction.channel_id) if interaction.channel_id else None
    picked = getattr(interaction.namespace, "provider", None)
    first = picked or (inst.provider if inst else config.DEFAULT_PROVIDER)
    names = [picked] if picked else sorted(provider_names(), key=lambda p: p != first)
    needle = current.lower()
    choices = []
    for pname in names:
        for alias, model_id in get_provider(pname).models.items():
            value = f"{pname}:{alias}"
            if needle in value.lower() or needle in model_id.lower():
                choices.append(
                    discord.app_commands.Choice(name=f"{value} ({model_id})", value=value)
                )
    return choices[:25]


def _split_model(provider: str | None, model: str | None) -> tuple[str | None, str | None]:
    """Split a "provider:model" autocomplete value into its parts.

    A bare model is returned unchanged. Raises ValueError when the prefix
    contradicts an explicitly chosen provider.
    """
    if model and ":" in model:
        prefix, rest = model.split(":", 1)
        if prefix in provider_names():
            if provider and provider != prefix:
                raise ValueError(
                    f"model `{model}` belongs to `{prefix}`, but provider `{provider}` was chosen"
                )
            return prefix, rest or None
    return provider, model


async def _secondary_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[discord.app_commands.Choice[str]]:
    inst = store.get(interaction.channel_id) if interaction.channel_id else None
    first = ((inst.secondary_provider or config.SECONDARY_PROVIDER)
             if inst is not None else config.SECONDARY_PROVIDER)
    needle = current.lower()
    choices = [discord.app_commands.Choice(name="off (disable fallback)", value="off")] if "off" in needle else []
    for pname in sorted(provider_names(), key=lambda p: p != first):
        for alias, model_id in get_provider(pname).models.items():
            value = f"{pname}:{alias}"
            if needle in value.lower() or needle in model_id.lower():
                choices.append(discord.app_commands.Choice(name=f"{value} ({model_id})", value=value))
    return choices[:25]


def _parse_secondary(primary: str, current: str | None, value: str) -> tuple[str, str | None]:
    if value.lower() == "off":
        return "", None
    if value.lower() == "on":
        provider, model = config.SECONDARY_PROVIDER, config.SECONDARY_MODEL
    else:
        provider, model = _split_model(None, value)
        provider = provider or current or config.SECONDARY_PROVIDER
    if not provider:
        raise ValueError("secondary fallback is not configured")
    if provider == primary:
        raise ValueError("primary and secondary providers must differ")
    return provider, model


def _set_secondary(inst: Instance, selection: tuple[str, str | None]) -> None:
    provider, model = selection
    old_provider = config.SECONDARY_PROVIDER if inst.secondary_provider is None else inst.secondary_provider
    if provider != old_provider:
        inst.secondary_session_id = None
        inst.secondary_brief_version = 0
        inst.secondary_worklog_briefed = False
    inst.secondary_provider = provider
    inst.secondary_model = model


@tree.command(name="new", description="Create a new agent instance channel")
@discord.app_commands.describe(
    name="Instance name (becomes the channel name)",
    workdir="Folder to work in: pick folders one level at a time (default: DEFAULT_WORKDIR)",
    prompt="Optional first prompt to start the agent with",
    provider="Agent CLI to use (default: DEFAULT_PROVIDER)",
    model="provider:model from the list, or a bare alias/ID (default: the provider's default)",
    secondary="Fallback provider:model, on for the configured default, or off",
)
@discord.app_commands.choices(
    provider=[discord.app_commands.Choice(name=p, value=p) for p in provider_names()]
)
@discord.app_commands.autocomplete(
    model=_model_autocomplete, secondary=_secondary_autocomplete, workdir=_workdir_autocomplete
)
async def cmd_new(
    interaction: discord.Interaction,
    name: str,
    workdir: str | None = None,
    prompt: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    secondary: str | None = None,
) -> None:
    existing = store.by_name(name)
    primary = provider or (existing.provider if existing else config.DEFAULT_PROVIDER)
    try:
        provider, model = _split_model(provider, model)
        primary = provider or primary
        secondary_selection = (_parse_secondary(primary, config.SECONDARY_PROVIDER, secondary)
                               if secondary is not None else None)
    except ValueError as e:
        await interaction.response.send_message(f"❌ {e}")
        return
    await interaction.response.defer()

    guild = interaction.guild
    assert guild is not None

    if existing is not None:
        options = dict(provider=provider, model=model, secondary=secondary_selection,
                       workdir=workdir, prompt=prompt)
        switching = provider is not None and provider != existing.provider
        if existing.session_id is None or switching:
            # Nothing to resume (session ids are provider-specific): just reopen.
            channel, msg = await _reopen_instance(guild, existing, fresh=True, **options)
            await interaction.followup.send(msg)
            if prompt:
                await on_message_simple(channel, prompt)
            return
        view = ReopenView(existing, owner_id=interaction.user.id, **options)
        view.message = await interaction.followup.send(view.question(), view=view, wait=True)
        return

    channel = await guild.create_text_channel(
        name=_slug(name), category=discord.Object(id=config.CATEGORY_ID)
    )
    inst = Instance(
        channel_id=channel.id,
        name=name,
        provider=primary,
        workdir=workdirs.clean(workdir) if workdir else config.DEFAULT_WORKDIR,
        model=model,
    )
    if secondary_selection is not None:
        _set_secondary(inst, secondary_selection)
    inst.ensure_web_token()
    inst.ensure_port_token()
    store.put(inst)
    if wa:
        await wa.ensure_group(inst)  # before the first prompt, so its reply is mirrored
    await interaction.followup.send(
        f"✅ created {channel.mention} — just chat in it. "
        f"Provider: `{inst.provider}`, model: `{_model_label(inst)}`, secondary: `{_secondary_label(inst)}`, "
        f"workdir: `{inst.workdir}`"
    )
    if prompt:
        await on_message_simple(channel, prompt)


def _instance_turn_running(inst: Instance) -> bool:
    """A turn for this instance is running, possibly in a channel it has since left."""
    return any(t["instance"] == inst.name for t in _active_turns.values())


async def _reopen_instance(
    guild: discord.Guild,
    inst: Instance,
    *,
    fresh: bool,
    provider: str | None = None,
    model: str | None = None,
    secondary: tuple[str, str | None] | None = None,
    workdir: str | None = None,
    prompt: str | None = None,
) -> tuple[discord.TextChannel, str]:
    """Give an existing instance a new channel, resuming its session or starting fresh."""
    channel = await guild.create_text_channel(
        name=_slug(inst.name), category=discord.Object(id=config.CATEGORY_ID)
    )
    inst.channel_id = channel.id
    inst.stopped = False
    if provider and provider != inst.provider:
        inst.provider = provider
        inst.model = model
        fresh = True  # session ids are provider-specific
    elif model:
        inst.model = model
    note = ""
    if fresh:
        inst.session_id = None
        inst.secondary_session_id = None
        inst.fallback_handoff = None
        if workdir:
            inst.workdir = normalize_workdir(workdirs.clean(workdir))
    elif workdir:
        note = " The folder is unchanged: a resumed session keeps its own."
    if secondary is not None:
        _set_secondary(inst, secondary)
    store.put(inst)
    if wa:
        _wa_task(wa.ensure_group(inst))
    how = (f"resuming `{inst.provider}` session `{inst.session_id}`" if inst.session_id
           else f"fresh `{inst.provider}` session")
    log.info("[%s] reopened in #%s: %s", inst.name, channel.name, how)
    return channel, (
        f"✅ reopened {channel.mention}: {how} on the next message "
        f"(model `{_model_label(inst)}`, workdir `{inst.workdir}`).{note}"
    )


class ReopenView(discord.ui.View):
    """Resume / Start fresh / Cancel, for /new with a name that already exists."""

    def __init__(self, inst: Instance, *, owner_id: int, **options):
        super().__init__(timeout=600)
        self.inst = inst
        self.owner_id = owner_id
        self.options = options
        self.message: discord.Message | None = None
        self._done = False

    def question(self) -> str:
        text = (
            f"**{self.inst.name}** already exists: `{self.inst.provider}` session "
            f"`{self.inst.session_id}` in `{self.inst.workdir}`. Resume that conversation in "
            "the new channel, or start a fresh session?"
        )
        if _instance_turn_running(self.inst):
            text += ("\n⏳ A turn for it is still running in its old channel. Resume becomes "
                     "possible once it finishes; Start fresh works now.")
        return text

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only whoever ran `/new` can choose.", ephemeral=True)
            return False
        return True

    async def _choose(self, interaction: discord.Interaction, fresh: bool) -> None:
        if self._done:
            await interaction.response.send_message("Already chosen.", ephemeral=True)
            return
        if store.by_name(self.inst.name) is not self.inst:
            self._done = True
            await interaction.response.edit_message(
                content=f"**{self.inst.name}** was deleted in the meantime; run `/new` again.", view=None
            )
            return
        if not fresh and _instance_turn_running(self.inst):
            # Two turns on one session is exactly what makes the CLI refuse it.
            await interaction.response.send_message(
                "⏳ Its old channel still has a turn running on that session. Wait for it to "
                "finish and press Resume again, or Start fresh now.",
                ephemeral=True,
            )
            return
        self._done = True
        self.stop()
        await interaction.response.edit_message(
            content="✨ Starting fresh…" if fresh else "▶️ Resuming…", view=None
        )
        prompt = self.options.pop("prompt", None)
        channel, msg = await _reopen_instance(interaction.guild, self.inst, fresh=fresh, **self.options)
        await interaction.edit_original_response(content=msg)
        if prompt:
            await on_message_simple(channel, prompt)

    @discord.ui.button(label="Resume", emoji="▶️", style=discord.ButtonStyle.primary)
    async def resume(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._choose(interaction, fresh=False)

    @discord.ui.button(label="Start fresh", emoji="✨", style=discord.ButtonStyle.secondary)
    async def start_fresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._choose(interaction, fresh=True)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self._done = True
        self.stop()
        await interaction.response.edit_message(content="Cancelled; nothing changed.", view=None)

    async def on_timeout(self) -> None:
        if self.message is not None and not self._done:
            try:
                await self.message.edit(content="Timed out; nothing changed. Run `/new` again.", view=None)
            except discord.HTTPException:
                pass


# Agent CLIs refuse a session another process still has open (kimi says "in use
# by another Kimi Code CLI instance").
_SESSION_IN_USE_RE = re.compile(r"in use by another|session (is )?(already )?in use", re.IGNORECASE)


class StopTurnView(discord.ui.View):
    """⏹️ Stop on the "working…" message: the same graceful stop as `stop`."""

    def __init__(self, inst: Instance, turn: dict):
        super().__init__(timeout=None)  # removed by the turn's final edit
        self.inst = inst
        self.turn = turn

    @discord.ui.button(label="Stop", emoji="⏹️", style=discord.ButtonStyle.danger)
    async def stop_turn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        # Only this message's turn: an old button mustn't stop a newer turn.
        if _active_turns.get(self.inst.channel_id) is not self.turn:
            await interaction.response.send_message("That turn has already finished.", ephemeral=True)
            return
        if _interrupt(self.inst, interaction.user.display_name, drop_queue=True) is None:
            await interaction.response.send_message("It's already stopping.", ephemeral=True)
            return
        button.disabled = True
        button.label = "Stopping…"
        await interaction.response.edit_message(view=self)


class SessionInUseView(discord.ui.View):
    """Recovery buttons on a turn that failed because its session is locked elsewhere."""

    def __init__(self, inst: Instance, prompt: str):
        super().__init__(timeout=3600)
        self.inst = inst
        self.prompt = prompt
        self._done = False

    async def _retry(self, interaction: discord.Interaction, fresh: bool) -> None:
        if self._done:
            await interaction.response.send_message("Already handled.", ephemeral=True)
            return
        self._done = True
        self.stop()
        if fresh and store.get(self.inst.channel_id) is self.inst:
            self.inst.session_id = None
            self.inst.fallback_handoff = None
            store.put(self.inst)
            log.info("[%s] session in use elsewhere; starting fresh", self.inst.name)
        await interaction.response.edit_message(
            content=interaction.message.content + ("\n✨ Started a fresh session." if fresh else "\n🔁 Retrying."),
            view=None,
        )
        asyncio.get_running_loop().create_task(on_message_simple(interaction.channel, self.prompt))

    @discord.ui.button(label="Start fresh & retry", emoji="✨", style=discord.ButtonStyle.primary)
    async def fresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._retry(interaction, fresh=True)

    @discord.ui.button(label="Retry", emoji="🔁", style=discord.ButtonStyle.secondary)
    async def retry(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._retry(interaction, fresh=False)


def _signed_out_text(provider: str, error: str) -> str:
    """The notice for a turn that failed because the provider CLI is not signed in (#1371)."""
    label = logins.LABELS.get(provider, provider)
    how = (f"`/login provider:{provider}` in Discord, or `claude auth login` on {_machine()}"
           if provider == "claude" else f"`/login provider:{provider}` in Discord")
    return (f"🔑 **{label}** is not signed in on this machine: {error[:300]}\n"
            f"Each turn of its agents fails until a person signs in again: {how}. Until then (at most "
            f"{limits.AUTH_RETRY // 3600} h, then one turn tries again) the harness gives its agents no work items.")


def _login_offer_text(inst: Instance, offer: login_offer.Offer) -> str:
    """The sign-in offer (#1779): the provider, why, and how to sign in from Discord."""
    provider = offer.provider
    label = logins.LABELS.get(provider, provider)
    if offer.kind == "auth":
        why = "is signed out"
    else:
        at = limits.provider_resume_at(provider)
        why = "reached its usage limit" + (f" (resets <t:{int(at)}:t>)" if at else "")
    secondary = coordinator.fallback_settings(inst) if provider == inst.provider else None
    if offer.kind == "auth":
        then = "stay stopped until a sign-in"
    elif secondary is not None:
        then = f"switch to `{_secondary_label(inst)}` until the reset"
    else:
        then = "wait for the reset"
    return (f"🔑 **{label}** on {_machine()} {why}. To keep its agents on {label}, sign in with a "
            f"subscription (the same account or another one): press **Sign in**, or use "
            f"`/login provider:{provider} again:True`. Usage already reset, or signed in on the machine? "
            f"Press **Retry now**. Without that by <t:{int(offer.deadline)}:t>, its agents {then}.")


class LoginOfferView(discord.ui.View):
    """Buttons of a sign-in offer: start the provider's /login flow, or check and retry now."""

    def __init__(self, provider: str):
        super().__init__(timeout=None)
        self.provider = provider

    @staticmethod
    async def _admin(interaction: discord.Interaction) -> bool:
        perms = getattr(interaction.user, "guild_permissions", None)
        if perms and perms.administrator:
            return True
        await interaction.response.send_message("❌ Sign-in is for server admins only.", ephemeral=True)
        return False

    @discord.ui.button(label="Sign in", emoji="🔑", style=discord.ButtonStyle.primary)
    async def sign_in(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await self._admin(interaction):
            await _start_login(interaction, self.provider, again=True)

    @discord.ui.button(label="Retry now", emoji="🔁", style=discord.ButtonStyle.secondary)
    async def retry(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._admin(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        st = await logins.status(self.provider)
        label = logins.LABELS.get(self.provider, self.provider)
        if not st.logged_in:
            await interaction.followup.send(f"❌ **{label}** is not signed in ({st.detail}). Press **Sign in**.",
                                            ephemeral=True)
            return
        log.info("sign-in offer %s: retry now by %s", self.provider, interaction.user)
        await _after_sign_in(self.provider)
        await interaction.followup.send(f"✅ **{label}** is signed in ({st.detail}). Its agents retry it now.",
                                        ephemeral=True)


async def _after_sign_in(provider: str) -> None:
    """A sign-in worked: clear the provider's gates, wake the waiting turns, close the offer message."""
    offer = login_offer.signed_in(provider)
    _wake_limit_resumer()
    if offer is not None:
        await _close_login_offer(offer)


async def _close_login_offer(offer: login_offer.Offer) -> None:
    """Show the offer's outcome in its message, once. After a timeout the buttons stay: a later
    sign-in still returns the agents to the provider at once."""
    if offer.closed or offer.message is None:
        return
    offer.closed = True
    label = logins.LABELS.get(offer.provider, offer.provider)
    if offer.signed_in:
        await _discord_cosmetic(offer.message.edit(content=f"✅ **{label}** is signed in again: its agents use it.",
                                                   view=None), f"sign-in offer result for {offer.provider}")
    else:
        await _discord_cosmetic(offer.message.edit(
            content=f"🔑 **{label}**: no sign-in in time, so its agents fell back. A sign-in here still returns "
                    "them at once."), f"sign-in offer result for {offer.provider}")


async def _await_sign_in(inst: Instance, provider: str, kind: str, status_msg: discord.Message) -> bool:
    """Offer a sign-in for the provider (one message per event) and wait for it without holding a
    turn slot. True if a sign-in worked: the turn runs on the provider again (#1779)."""
    channel = status_msg.channel

    async def post(offer: login_offer.Offer):
        return await channel.send(_login_offer_text(inst, offer), view=LoginOfferView(provider))

    offer = await login_offer.offer(provider, kind, post)
    if offer is None:
        return False
    label = logins.LABELS.get(provider, provider)
    await _discord_cosmetic(
        status_msg.edit(content=f"🔑 Waiting until <t:{int(offer.deadline)}:t> for a **{label}** sign-in "
                                "(see the sign-in message). Your message is kept.", view=None),
        f"sign-in wait notice for {inst.name}",
    )
    _global_semaphore.release()
    try:
        ok = await login_offer.wait(offer)
    finally:
        await _global_semaphore.acquire()
    if ok:
        await _discord_cosmetic(status_msg.edit(content=f"🔑 **{label}** is signed in. Running on it again…"),
                                f"sign-in done notice for {inst.name}")
    else:
        await _close_login_offer(offer)
    return ok


async def _run_turn_recovering(inst: Instance, prompt: str, status_msg: discord.Message,
                               automated: bool = False) -> None:
    """Run a turn with usage-limit failover, stall continuation, and crash recovery.

    automated: an automated input started the turn (see _run_turn)."""
    use_fallback = False
    label = limits.provider_label(inst.provider)
    if (coordinator.primary_resume_at(inst) and login_offer.open_offer(inst.provider)
            and coordinator.fallback_settings(inst) is not None):
        await _await_sign_in(inst, inst.provider, "limit", status_msg)  # another channel's offer: wait for it too
    if at := coordinator.primary_resume_at(inst):
        if coordinator.fallback_settings(inst) is not None:
            use_fallback = True
            await _discord_cosmetic(
                status_msg.edit(
                    content=f"🔀 Using secondary `{_secondary_label(inst)}` until {label}'s expected reset at <t:{int(at)}:t>."
                ),
                f"fallback notice for {inst.name}",
            )
            cut = limits.take(inst.channel_id, clear_gate=False)
            if cut:
                prompt = (f"[usage limit] An earlier {label} turn was cut off. Its request was:\n"
                          + (cut[inst.channel_id].get("prompt") or "")
                          + "\n\nThe user's newer message:\n" + prompt)
        else:
            # Without a usable secondary, wait for the reset without holding a turn slot.
            # The session is kept; the turn runs on it after the reset.
            await _discord_cosmetic(
                status_msg.edit(content=f"⏸️ Waiting for the {label} usage limit to reset; this runs at "
                                        f"<t:{int(at)}:t> (or switch the agent with `/model`)."),
                f"limit wait notice for {inst.name}",
            )
            _global_semaphore.release()
            try:
                while (at := coordinator.primary_resume_at(inst)):
                    await asyncio.sleep(min(60.0, max(1.0, at - time.time())))
            finally:
                await _global_semaphore.acquire()
            # This message continues the cut-off work too. Only Claude's own wait clears its gate.
            cut = limits.take(inst.channel_id, clear_gate=inst.provider == "claude")
            if cut:
                prompt = limits.prompt(cut[inst.channel_id]) + "\n\nThe user's newer message:\n" + prompt
            await _discord_cosmetic(status_msg.edit(content="🤔 …"), f"resume status for {inst.name}")
    elif inst.provider == "claude" and (alt := _primary_model(inst)) != inst.model:
        own = coordinator.claude_chain(inst)[0]
        at = limits.model_resume_at(own)
        note = (f"🔀 {coordinator.model_label(own)} limit: using {coordinator.model_label(alt)}"
                + (f" until <t:{int(at)}:t>." if at else "."))
        if at is None and _held_model(inst, coordinator.claude_model(inst) or own, coordinator.claude_chain(inst)):
            note = (f"🔀 {coordinator.model_label(own)} is available again; this session stays on "
                    f"{coordinator.model_label(alt)} while its cache is warm (a switch rewrites the context).")
        await _discord_cosmetic(
            status_msg.edit(content=note),
            f"model fallback notice for {inst.name}",
        )
    elif inst.fallback_handoff and coordinator.secondary_settings(inst) is not None:
        await _discord_cosmetic(
            status_msg.edit(content=f"🔀 {label} is available again. Returning to the primary session."),
            f"primary return notice for {inst.name}",
        )
    stall_continued = False
    crash_retries = 0
    channel = status_msg.channel
    while True:
        if use_fallback and not coordinator.use_secondary(inst):
            # A continuation or retry that starts after the reset goes back to the primary.
            # _run_turn gives it the secondary's handoff.
            use_fallback = False
            log.info("[%s] %s limit ended; the next turn runs on the primary", inst.name, label)
            await _discord_cosmetic(
                status_msg.edit(content=f"🔀 {label} is available again. Returning to the primary session."),
                f"primary return notice for {inst.name}",
            )
        fallback_context: dict = {}
        result = await _run_turn(inst, prompt, status_msg, use_fallback, fallback_context, automated=automated)
        status_msg = fallback_context.pop("status_msg", status_msg)  # the turn's last reply message
        if result == "model_limited":
            prompt = fallback_context.get("prompt", prompt)  # the next Claude model of the chain
            continue
        if result == "limited" and not use_fallback and coordinator.fallback_settings(inst) is not None:
            prompt = fallback_context.get("prompt", prompt)
            if await _await_sign_in(inst, inst.provider, "limit", status_msg):
                prompt = (f"[sign-in] The {label} usage limit stopped the previous turn; a new sign-in ended it. "
                          "Inspect the state and do not repeat finished work. The request was:\n" + prompt)
                continue
            use_fallback = True
            if login_offer.grace() > 0:
                await _discord_cosmetic(
                    status_msg.edit(content=f"🔀 No {label} sign-in: switching to `{_secondary_label(inst)}`."),
                    f"fallback after sign-in wait for {inst.name}",
                )
            cut = limits.take(inst.channel_id, clear_gate=False)
            if cut and (old_prompt := cut[inst.channel_id].get("prompt")) and old_prompt != prompt:
                prompt = (f"[usage limit] An earlier {label} turn was also cut off. Its request was:\n"
                          + old_prompt + "\n\nThe current request:\n" + prompt)
            continue
        if result in ("stalled", "too_long"):
            provider_name, _, stalled_session = _turn_settings(inst, use_fallback)
            if not stall_continued:
                stall_continued = True
                if result == "too_long":
                    prompt = (
                        f"[turn limit] The previous {provider_name} turn worked {_fmt_duration(config.AGENT_TURN_MAX)} "
                        "in the foreground and was stopped. Do not wait for or poll long jobs inside a turn: "
                        "start them as detached jobs (`heavy`, `systemd-run --user`) or give them to a background "
                        "subagent, then end the turn; check them in a later turn. Inspect the saved session and "
                        "work state, then continue the request without repeating finished work.\n\n" + prompt
                    )
                else:
                    prompt = (
                        f"[provider stall] The previous {provider_name} turn produced no events for "
                        f"{int(config.AGENT_STALL_AFTER)} seconds and was stopped. The provider process was cleaned up. "
                        "Inspect the saved session and work state, then continue the request without repeating finished work.\n\n"
                        + prompt
                    )
                status_msg = await _recovery_status(
                    channel, "🔄 The provider stalled. Continuing once on the saved session…", status_msg
                )
                continue
            if result == "too_long":
                help_text = (
                    f"🆘 `{provider_name}` hit the turn limit (`AGENT_TURN_MAX`, {_fmt_duration(config.AGENT_TURN_MAX)}) "
                    f"again. No more automatic retries will run for this request. Session `{stalled_session or 'new'}` "
                    "is preserved. Send new instructions, or raise `AGENT_TURN_MAX` for legitimate long turns."
                )
                await _discord_cosmetic(
                    status_msg.edit(content=help_text, view=None), f"turn limit help for {inst.name}"
                )
                return
            help_text = (
                f"🆘 `{provider_name}` stalled twice without producing events. No more automatic retries "
                f"will run for this request. Session `{stalled_session or 'new'}` is preserved. "
                "Check the provider login and CLI processes, then retry or send new instructions. "
                f"Raise `AGENT_STALL_AFTER` (currently {int(config.AGENT_STALL_AFTER)} seconds) for legitimate long tools."
            )
            await _discord_cosmetic(
                status_msg.edit(content=help_text, view=None), f"second stall help for {inst.name}"
            )
            return
        if result == "limited" and not use_fallback and login_offer.would_offer(inst.provider, "limit"):
            # No secondary: the turn is held until the reset. A sign-in ends the wait now (the resumer runs it).
            async def post(offer: login_offer.Offer, inst=inst, channel=channel):
                return await channel.send(_login_offer_text(inst, offer), view=LoginOfferView(inst.provider))

            await login_offer.offer(inst.provider, "limit", post)
            return
        if result != "crashed":
            return
        if (auth := fallback_context.get("auth")) and await _await_sign_in(inst, auth, "auth", status_msg):
            continue  # signed in again: the same request runs again
        if auth:
            # A retry or a fresh session fails the same way: only a new sign-in helps (#1371).
            await _discord_cosmetic(
                status_msg.edit(content=display_crash(_signed_out_text(auth, fallback_context.get("error") or "")),
                                view=None),
                f"sign-in notice for {inst.name}",
            )
            return
        if crash_retries == 0:
            crash_retries = 1
            log.warning("[%s] agent crashed before replying; retrying the same session", inst.name)
            status_msg = await _recovery_status(
                channel, "🔄 Restarting the session and resending your message…", status_msg
            )
            continue
        if crash_retries == 1:
            session_attr = "secondary_session_id" if use_fallback else "session_id"
            old = getattr(inst, session_attr)
            if not old or store.get(inst.channel_id) is not inst:
                return
            crash_retries = 2
            error = fallback_context.get("error") or ""
            if not _BROKEN_SESSION_RE.search(error):
                # The error does not say the session is broken (an outage, a quota, a bad CLI update):
                # a fresh session would only lose the context. Keep it; the user decides.
                log.warning("[%s] session %s crashed twice; session kept: %.200s", inst.name, old, error)
                await _discord_cosmetic(
                    status_msg.edit(
                        content=display_crash(
                            f"🆘 The agent failed twice before replying: {error or 'no error text'}\n\n"
                            f"Session `{old}` is kept, because the error does not say the session is broken. "
                            "Check the provider (`/usage`, `/login`), then retry"
                            + (" or start a fresh session." if not use_fallback else ".")),
                        view=None if use_fallback else SessionInUseView(inst, prompt),
                    ),
                    f"second crash notice for {inst.name}",
                )
                return
            setattr(inst, session_attr, None)
            if not use_fallback:
                inst.fallback_handoff = None
            store.put(inst)
            log.warning("[%s] session %s crashed twice (%.200s); starting a fresh session", inst.name, old, error)
            await _discord_cosmetic(
                channel.send(
                    f"⚠️ Session `{old}` is broken ({error[:300]}), so your message goes to a **fresh session**. "
                    "The old one isn't deleted."
                ),
                f"fresh session notice for {inst.name}",
            )
            status_msg = await _recovery_status(channel, "🤔 …", status_msg)
            continue
        return


def display_crash(text: str) -> str:
    return discord_markdown.split_message(discord_markdown.adapt(text), DISCORD_MSG_LIMIT - 20)[0]


# A crash whose error says the session itself is broken: only then does a second crash
# start a fresh session (any other crash keeps the session and its context).
_BROKEN_SESSION_RE = re.compile(
    r"(session|conversation)[^\n]{0,80}(not found|corrupt|invalid|broken|malformed|missing|does not exist"
    r"|could not be (loaded|resumed|restored|parsed)|failed to (load|resume|restore|parse))"
    r"|(no|unknown|invalid) (conversation|session)\b"
    r"|(could not|failed to|unable to|cannot) (load|resume|restore|parse)[^\n]{0,60}(session|conversation|history)"
    r"|prompt is too long|context (length|window)[^\n]{0,40}(exceed|too long|overflow)",
    re.IGNORECASE,
)


def _busy_notice(inst: Instance, *, steered: bool) -> str | None:
    """A one-per-turn note when a message has to wait for (or went into) a busy turn."""
    turn = _active_turns.get(inst.channel_id)
    if turn is None or turn.get("notified") or turn.get("waiting_background"):
        return None  # after the reply, only background tasks run: the message goes straight to the agent
    silent = time.time() - turn["last_event_at"]
    if steered and silent < STUCK_AFTER:
        return None  # ⏩ says enough while the agent is visibly working
    turn["notified"] = True
    elapsed = _fmt_duration(time.time() - turn["started_at"])
    how = "press ⏹️ Stop on its message, or send `! <your message>` to stop it and run yours"
    if steered:
        return (f"⏳ **{inst.name}** hasn't produced output for {_fmt_duration(silent)} "
                f"({elapsed} into this turn), so it may be stuck. Your message was passed to "
                f"it (⏩). To restart with your message, {how}.")
    stuck = " It may be stuck." if silent >= STUCK_AFTER else ""
    return (f"⏳ **{inst.name}** is still on the previous message ({elapsed} so far, last "
            f"output {_fmt_duration(silent)} ago).{stuck} Yours will run when it finishes; "
            f"to go now, {how}.")


async def on_message_simple(
    channel: discord.TextChannel,
    prompt: str,
    *,
    skip_if: Callable[[], str | None] | None = None,
    automated: bool = False,
    anchor=None,
) -> bool:
    """Run one turn for a prompt. False when skip_if found the turn obsolete.

    skip_if runs after the channel lock and a global slot are held — the moment
    the turn would really start — and returns why the turn is no longer needed.
    automated: an automated input (not a person) gave the prompt. Its no-op reply is not
    posted (harness/noop.py, #2429; `[noop]` never posts, #3032). Keep it False for any prompt that a person gave.
    anchor: the message (or _QuietAnchor) of the prompt. With it, the prompt goes into a turn that
    takes input, if one runs or starts first; without it, the prompt always gets its own turn.
    """
    global _last_channel_id
    inst = store.get(channel.id)
    if inst is None:
        return False
    _last_channel_id = channel.id
    if wa:
        _wa_task(wa.send_text(inst, f"💬 (Discord prompt):\n{prompt}"))
    skipped = False

    def obsolete() -> bool:
        nonlocal skipped
        if skip_if is not None and (why := skip_if()):
            log.info("[%s] turn skipped: %s", inst.name, why)
            skipped = True
        return skipped

    give = (lambda: obsolete() or _steer(inst, anchor, prompt)) if anchor is not None else None
    async with _channel_turn(inst, give, person=not automated) as mine:
        if mine and not obsolete():
            async with channel.typing():
                status_msg = await asyncio.wait_for(channel.send("🤔 …"), DISCORD_REPLY_TIMEOUT)
                await _run_turn_recovering(inst, prompt, status_msg, automated=automated)
    return not skipped


async def fire_trigger(trig: triggers.Trigger, event: dict) -> dict:
    """Run an external trigger's event as a turn (see harness/triggers.py).

    Same lifecycle as /new and /resume: an existing live instance gets the
    event as its next turn; a missing instance gets a new channel and session;
    a deleted channel is recreated; a /stop'ped instance is skipped unless the
    trigger says if_stopped=resume.
    """
    guild = client.get_guild(config.GUILD_ID)
    if guild is None:
        return {"status": "error", "reason": "guild not available"}
    name = triggers.instance_name(trig, event)
    inst = store.by_name(name) or next(
        (i for i in store.all() if i.name.lower() == name.lower()), None
    )
    if inst is not None:
        name = inst.name
    created = recreated = was_stopped = False
    if inst is not None and inst.stopped:
        if trig.if_stopped != "resume":
            return {"status": "skipped", "reason": f"instance '{name}' is stopped", "instance": name}
        inst.stopped = False
        was_stopped = True
    channel = guild.get_channel(inst.channel_id) if inst else None
    if inst is None:
        channel = await guild.create_text_channel(
            name=_slug(name), category=discord.Object(id=config.CATEGORY_ID),
            reason=f"trigger {trig.name}",
        )
        inst = Instance(
            channel_id=channel.id, name=name,
            provider=trig.provider or config.DEFAULT_PROVIDER,
            workdir=trig.workdir or config.DEFAULT_WORKDIR,
            model=trig.model, origin=f"trigger:{trig.name}",
        )
        inst.ensure_web_token()
        inst.ensure_port_token()
        created = True
    elif not isinstance(channel, discord.TextChannel):
        channel = await guild.create_text_channel(
            name=_slug(name), category=discord.Object(id=config.CATEGORY_ID),
            reason=f"trigger {trig.name}",
        )
        inst.channel_id = channel.id
        recreated = True
    elif was_stopped:
        try:  # resumed after /stop: unlock like /resume does
            await channel.set_permissions(guild.default_role, send_messages=None)
        except discord.Forbidden:
            log.warning("no permission to unlock channel for %s", inst.name)
    store.put(inst)
    summary = ", ".join(f"{k}={triggers.clean_value(v)[:80]}" for k, v in list(event.items())[:6])
    await channel.send(
        f"⚡ trigger `{trig.name}` fired"
        + (" — new instance" if created else " — channel recreated" if recreated else "")
        + (f"\n> {summary}" if summary else "")
    )
    prompt = triggers.build_prompt(trig, event)
    asyncio.get_running_loop().create_task(_run_trigger_turn(channel, prompt, trig.name))
    return {"status": "started", "instance": name, "channel_id": str(channel.id),
            "created": created, "recreated": recreated}


async def _run_trigger_turn(channel: discord.TextChannel, prompt: str, trig_name: str) -> None:
    try:
        await on_message_simple(channel, prompt)
    except Exception:
        log.exception("trigger %s turn failed", trig_name)


@tree.command(name="triggers", description="List external triggers (manage them with python -m harness.triggers)")
async def cmd_triggers(interaction: discord.Interaction) -> None:
    items = triggers.TriggerStore().all()
    if not items:
        await interaction.response.send_message(
            "No triggers. Add one on the host: `.venv/bin/python -m harness.triggers add <name> ...`"
        )
        return
    lines = [
        f"• `{t.name}` → instance `{t.instance}` ({t.provider or config.DEFAULT_PROVIDER}"
        f"{'/' + t.model if t.model else ''}), if stopped: {t.if_stopped}, "
        f"{len(t.fired_at)}/{t.max_per_hour} in the last hour"
        for t in items
    ]
    url = f"{config.PUBLIC_BASE_URL}/agents/_triggers/<name>" if config.PUBLIC_BASE_URL else "(PUBLIC_BASE_URL not set)"
    await interaction.response.send_message("\n".join(lines) + f"\nEndpoint: `POST {url}`")


@tree.command(name="files", description="List this channel's shared files (charts, logs, reports) with links")
@discord.app_commands.describe(folder="Only this subfolder (e.g. charts)")
async def cmd_files(interaction: discord.Interaction, folder: str | None = None) -> None:
    inst = store.get(interaction.channel_id) if interaction.channel_id else None
    if inst is None:
        await interaction.response.send_message("❌ run this inside an agent channel")
        return
    slug = _slug(inst.name)
    token = inst.ensure_web_token()
    store.put(inst)
    base, _ = files.link_base(slug, token)
    entries = files.listing(slug, folder or "")
    head = f"📁 `{files.files_dir(slug)}`" + (f" — index: {base}" if base else "")
    if not entries:
        await interaction.response.send_message(head + "\n(no files yet)")
        return
    msg, shown = head, 0
    for e in entries:  # newest first, until the message is full
        line = (f"\n• [{e.path}](<{base}{e.path}>) · {files.human_size(e.size)}" if base
                else f"\n• `{e.path}` · {files.human_size(e.size)}")
        if len(msg) + len(line) > DISCORD_MSG_LIMIT - 60:
            break
        msg, shown = msg + line, shown + 1
    if shown < len(entries):
        msg += f"\n…and {len(entries) - shown} older (see the index)"
    await interaction.response.send_message(msg)


def _channel_alive(inst: Instance) -> bool:
    return isinstance(client.get_channel(inst.channel_id), discord.TextChannel)


def _name_choices(names: list[str], current: str) -> list[discord.app_commands.Choice[str]]:
    return [
        discord.app_commands.Choice(name=n, value=n)
        for n in names
        if current.lower() in n.lower()
    ][:25]


async def _live_name_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[discord.app_commands.Choice[str]]:
    """Instance names that are active with an existing channel (for /stop, /delete)."""
    return _name_choices(
        [i.name for i in store.all() if not i.stopped and _channel_alive(i)], current
    )


async def _resumable_name_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[discord.app_commands.Choice[str]]:
    """Tracked instances needing a resume: stopped, or their channel was deleted."""
    return _name_choices(
        [i.name for i in store.all() if i.stopped or not _channel_alive(i)], current
    )


@tree.command(name="stop", description="Close an agent channel (session is kept for resume)")
@discord.app_commands.describe(name="Instance name to stop")
@discord.app_commands.autocomplete(name=_live_name_autocomplete)
async def cmd_stop(interaction: discord.Interaction, name: str) -> None:
    await interaction.response.defer()
    inst = store.by_name(name)
    if not inst:
        await interaction.followup.send(f"❌ no instance named '{name}'")
        return
    channel = interaction.guild.get_channel(inst.channel_id) if interaction.guild else None
    inst.stopped = True
    store.put(inst)
    log.info("[%s] instance stopped by %s", inst.name, interaction.user)
    if wa:
        _wa_task(wa.send_text(inst, f"⏸️ {name} stopped — session kept; `/resume name:{name}` in Discord."))
    if isinstance(channel, discord.TextChannel):
        try:
            await channel.set_permissions(interaction.guild.default_role, send_messages=False)
        except discord.Forbidden:
            await interaction.followup.send(
                f"⚠️ stopped '{name}' (it will no longer respond or appear active in "
                f"`/list`), but couldn't lock the channel — the bot lacks the "
                f"**Manage Roles** permission. Session retained; `/resume name:{name}` reopens."
            )
            return
    await interaction.followup.send(
        f"✅ stopped '{name}' — channel locked, session retained. "
        f"Use `/resume name:{name}` to bring it back."
    )


@tree.command(name="resume", description="Bring back a stopped instance, recreating its channel if deleted")
@discord.app_commands.describe(name="Tracked instance name (stopped or channel deleted)")
@discord.app_commands.autocomplete(name=_resumable_name_autocomplete)
async def cmd_resume(interaction: discord.Interaction, name: str) -> None:
    await interaction.response.defer()
    inst = store.by_name(name)
    if not inst:
        await interaction.followup.send(f"❌ no tracked instance named '{name}'")
        return
    guild = interaction.guild
    assert guild is not None
    channel = guild.get_channel(inst.channel_id)
    if isinstance(channel, discord.TextChannel) and not inst.stopped:
        await interaction.followup.send(f"ℹ️ '{name}' is already live in {channel.mention}")
        return
    recreated = False
    if isinstance(channel, discord.TextChannel):
        # Channel exists but the instance was stopped: unlock it.
        try:
            await channel.set_permissions(guild.default_role, send_messages=None)
        except discord.Forbidden:
            log.warning("no permission to unlock channel for %s", inst.name)
    else:
        # Channel was deleted in Discord; recreate it for the tracked instance.
        channel = await guild.create_text_channel(
            name=_slug(name), category=discord.Object(id=config.CATEGORY_ID)
        )
        inst.channel_id = channel.id
        recreated = True
    inst.stopped = False
    store.put(inst)
    if wa:
        if inst.wa_group:
            _wa_task(wa.send_text(inst, f"▶️ {name} resumed."))
        else:
            _wa_task(wa.ensure_group(inst))
    log.info(
        "[%s] instance resumed by %s (channel %s)",
        inst.name, interaction.user, "recreated" if recreated else "unlocked",
    )
    await interaction.followup.send(
        f"✅ resumed '{name}' in {channel.mention} — session `{inst.session_id}` "
        "resumes on the next message."
    )


@tree.command(name="delete", description="Stop and permanently delete an instance (channel, store entry)")
@discord.app_commands.describe(name="Instance name to delete (auto-stops it first if active)")
@discord.app_commands.autocomplete(name=_live_name_autocomplete)
async def cmd_delete(interaction: discord.Interaction, name: str) -> None:
    await interaction.response.defer()
    inst = store.by_name(name)
    if not inst:
        await interaction.followup.send(f"❌ no instance named '{name}'")
        return
    was_active = not inst.stopped
    inst.stopped = True
    log.info("[%s] instance deleted by %s (auto-stopped: %s)", inst.name, interaction.user, was_active)
    channel = interaction.guild.get_channel(inst.channel_id) if interaction.guild else None
    if isinstance(channel, discord.TextChannel):
        try:
            await channel.delete(reason=f"/delete {name}")
        except discord.Forbidden:
            log.warning("no permission to delete channel for %s", inst.name)
    store.remove(inst.channel_id)
    if wa and inst.wa_group:
        await wa.send_text(inst, f"🗑️ {name} deleted — this group is no longer connected.")
        await wa.leave_group(inst)
    note = " (auto-stopped first)" if was_active else ""
    await interaction.followup.send(
        f"🗑️ deleted '{name}'{note} — channel removed and instance forgotten. "
        "(The provider's own session files are not touched.)"
    )


@tree.command(name="interrupt", description="Stop the agent's current turn (session kept), optionally with new instructions")
@discord.app_commands.describe(
    message="What to do instead: sent to the agent as soon as the turn has stopped",
    keep_queue="Keep messages already waiting behind the turn (default: drop them)",
)
async def cmd_interrupt(
    interaction: discord.Interaction, message: str | None = None, keep_queue: bool = False
) -> None:
    inst = store.get(interaction.channel_id) if interaction.channel_id else None
    if inst is None:
        await interaction.response.send_message("❌ run this inside an agent channel", ephemeral=True)
        return
    result = _interrupt(inst, interaction.user.display_name, drop_queue=not keep_queue)
    if result is None and not message:
        await interaction.response.send_message("Nothing is running in this channel.", ephemeral=True)
        return
    lines = []
    if result is not None:
        _, dropped = result
        lines.append(f"⏹️ **{interaction.user.display_name}** stopped the current turn; the session is kept.")
        if dropped:
            lines.append(f"🗑️ Dropped {dropped} queued message{'s' if dropped != 1 else ''}.")
    if message:
        lines.append(f"➡️ Next: {message}")
    await interaction.response.send_message(discord_markdown.split_message("\n".join(lines), DISCORD_MSG_LIMIT)[0])
    if message:
        asyncio.get_running_loop().create_task(on_message_simple(interaction.channel, message))


# ------------------------------------------------------------------ focus (#571, harness/focus.py)

_FOCUS_TEXT = re.compile(r"^/focus(?:\s+#?(\d+|off|end|stop))?(?:\s+(\d+))?\s*$", re.IGNORECASE)


def _focus(inst: Instance) -> dict | None:
    """The focus of this instance's agent now, or None."""
    worker = _worker(inst)
    if not worker or worklog is None or not worklog.ready.is_set():
        return None
    return worklog.focus_of(worker)


def _renew_focus(inst: Instance, focus: dict) -> None:
    """A message of the person in the channel keeps the focus on (as a dashboard message does)."""
    if worklog is None or focus["until"] - time.time() > focus["minutes"] * 30:
        return  # more than half of the idle time is left: no event needed yet
    asyncio.get_running_loop().create_task(worklog.run(
        ["focus", _worker(inst), str(focus["task"]), "--minutes", str(focus["minutes"])], focus["by"]))


async def _focus_command(inst: Instance, user, item: str | None, minutes: str | None,
                         other: bool = False) -> str:
    """`/focus N [minutes]`, `/focus off` or `/focus` (show) for an agent.

    `other`: the user named the agent instead of running the command in its
    channel; the hints then carry the `agent` option."""
    worker = _worker(inst)
    if worklog is None or not worklog.ready.is_set() or not worker:
        return "❌ The worklog is not running, so focus is not available."
    hint = f" agent:{inst.name}" if other else ""
    if not item:
        focus = _focus(inst)
        if focus is None:
            return (f"**{inst.name}** has no focus. " if other else "No focus. ") + \
                f"Start one with `/focus <work item> [minutes]{hint}`."
        return (f"🎯 focus on #{focus['task']} for {focus['by']} until "
                f"{time.strftime('%H:%M', time.localtime(focus['until']))}. End it with `/focus off{hint}`.")
    who = f"human:{getattr(user, 'name', None) or user}"
    argv = ["focus", worker, "off" if not item.isdigit() else item]
    if minutes and item.isdigit():
        argv += ["--minutes", minutes]
    ok, text = await worklog.run(argv, who)
    return text if ok else f"❌ {text}"


@tree.command(name="focus", description="This agent answers you first about one work item (`off` ends it)")
@discord.app_commands.describe(
    item="The work item number, or off",
    minutes="End the focus this long after your last message (default 30)",
    agent="The agent to focus (default: this channel's agent)",
)
@discord.app_commands.autocomplete(agent=_live_name_autocomplete)
async def cmd_focus(interaction: discord.Interaction, item: str | None = None,
                    minutes: int | None = None, agent: str | None = None) -> None:
    inst = store.get(interaction.channel_id) if interaction.channel_id else None
    if agent:
        inst = next((i for i in store.all()
                     if not i.stopped and (i.name == agent or _slug(i.name) == agent)), None)
        if inst is None:
            await interaction.response.send_message(f"❌ no live instance named '{agent}'", ephemeral=True)
            return
    if inst is None:
        await interaction.response.send_message(
            "❌ run this inside an agent channel, or name an agent", ephemeral=True)
        return
    await interaction.response.defer()
    item = item.strip().lstrip("#").lower() if item else None
    text = await _focus_command(inst, interaction.user, item, str(minutes) if minutes else None,
                                other=agent is not None)
    await interaction.followup.send(text[:DISCORD_MSG_LIMIT])


async def _on_focus(ev: dict) -> None:
    """A new "focus" event: for this bot's agent, post one line and give the focus prompt once;
    at the end, deliver the worklog messages that waited."""
    agent = str(ev.get("agent", "")).split("/")[0]
    inst = _instance_for_worker(agent)
    channel = client.get_channel(inst.channel_id) if inst else None
    if inst is None or worklog is None or not isinstance(channel, discord.TextChannel):
        return
    focus = worklog.focus_of(agent)
    if focus is None:
        _focus_seen.pop(agent, None)
        await _discord_cosmetic(channel.send(f"🎯 focus ended (by {ev.get('by')})"), "focus end line")
        await _release_focus_hold(agent)
        return
    if time.time() - focus["since"] > 10:
        return  # a renewal: the agent has the prompt already
    task = worklog.state.tasks.get(focus["task"])
    until = time.strftime("%H:%M", time.localtime(focus["until"]))
    await _discord_cosmetic(channel.send(f"🎯 focus on #{focus['task']} for {focus['by']} until {until}"),
                            "focus line")
    prompt = focus_mod.focus_prompt(focus["task"], task.title if task else "", focus["by"], focus["until"])
    anchor = await _worklog_anchor(channel, prompt, prompt)
    if not _steer(inst, anchor, prompt):
        asyncio.get_running_loop().create_task(on_message_simple(channel, prompt))


async def _release_focus_hold(worker: str) -> None:
    held = focus_mod.take_held(worker)
    if held:
        log.info("focus of %s ended; delivering %d held worklog message(s)", worker, len(held))
    for sender, text in held:
        try:
            await _worklog_deliver(worker, sender, text)
        except Exception:
            log.exception("could not deliver a held worklog message to %s", worker)


def _wl_interrupt(agent: str, by: str) -> str:
    """`wl interrupt AGENT` and the dashboard "Interrupt and answer": stop its running turn."""
    inst = _instance_for_worker(agent.split("/")[0])
    if inst is None:
        return f"{agent} does not run on {_machine()}"
    result = _interrupt(inst, by, drop_queue=False)
    if result is None:
        return f"{agent} runs no turn now"
    channel = client.get_channel(inst.channel_id)
    if isinstance(channel, discord.TextChannel):
        asyncio.get_running_loop().create_task(_discord_cosmetic(
            channel.send(f"⏹️ **{by}** interrupted the agent from the dashboard."), "interrupt line"))
    return f"{agent}: turn interrupted; the session is kept"


def _focus_activity() -> dict[str, dict]:
    """For the dashboard: per agent, since when its turn runs and since when it is in a tool call."""
    out = {}
    for channel_id, turn in list(_active_turns.items()):
        inst = store.get(channel_id)
        worker = _worker(inst) if inst else None
        if worker:
            out[worker] = {"turn_since": turn["started_at"], "background": bool(turn.get("waiting_background")),
                           "tool_since": turn["last_event_at"] if turn.get("in_tool") else None}
    return out


_focus_seen: dict[str, int] = {}  # agent -> work item, while in focus (to post the end line once)


async def _focus_loop() -> None:
    """Every 15 s: deliver held messages of agents whose focus ended; write the activity file."""
    while True:
        await asyncio.sleep(15)
        try:
            focus_mod.write_activity(_focus_activity())
            if worklog is None or not worklog.ready.is_set():
                continue
            for inst in store.all():
                worker = _worker(inst)
                if not worker:
                    continue
                if focus := worklog.focus_of(worker):
                    _focus_seen[worker] = focus["task"]
                elif (num := _focus_seen.pop(worker, None)) is not None:
                    channel = client.get_channel(inst.channel_id)
                    if isinstance(channel, discord.TextChannel):
                        await _discord_cosmetic(channel.send(
                            f"🎯 focus on #{num} ended: no message from the user for a while"), "focus end line")
            for worker in focus_mod.held_workers():
                if worklog.focus_of(worker) is None:
                    await _release_focus_hold(worker)
        except Exception:
            log.exception("focus check failed")


@tree.command(name="model", description="Show or change the primary and secondary models for this channel")
@discord.app_commands.describe(
    provider="Switch primary agent CLI (starts a fresh session; omit to keep it)",
    model="Primary provider:model or bare alias/ID (omit to keep it)",
    secondary="Fallback provider:model, on for the configured default, or off",
)
@discord.app_commands.choices(
    provider=[discord.app_commands.Choice(name=p, value=p) for p in provider_names()]
)
@discord.app_commands.autocomplete(model=_model_autocomplete, secondary=_secondary_autocomplete)
async def cmd_model(
    interaction: discord.Interaction,
    provider: str | None = None,
    model: str | None = None,
    secondary: str | None = None,
) -> None:
    inst = store.get(interaction.channel_id) if interaction.channel_id else None
    if inst is None:
        await interaction.response.send_message("❌ run this inside an agent channel")
        return
    try:
        provider, model = _split_model(provider, model)
        primary = provider or inst.provider
        current_secondary = config.SECONDARY_PROVIDER if inst.secondary_provider is None else inst.secondary_provider
        secondary_selection = (_parse_secondary(primary, current_secondary, secondary)
                               if secondary is not None else None)
    except ValueError as e:
        await interaction.response.send_message(f"❌ {e}")
        return
    log.info(
        "[%s] /model by %s: current=%s/%s secondary=%s requested=%s/%s secondary=%s",
        inst.name, interaction.user, inst.provider, _model_label(inst), _secondary_label(inst),
        provider, model, secondary,
    )
    switching = provider is not None and provider != inst.provider
    if model is None and not switching and secondary_selection is None:
        active = (f" Active during the current limit: `{_secondary_label(inst)}`."
                  if coordinator.use_secondary(inst) else "")
        await interaction.response.send_message(
            f"**{inst.name}**: primary `{inst.provider}` / `{_model_label(inst)}`, "
            f"secondary `{_secondary_label(inst)}`.{active}"
        )
        return
    old = f"{inst.provider}/{_model_label(inst)}; secondary {_secondary_label(inst)}"
    if switching:
        # Session ids are provider-specific, so a provider switch starts over.
        inst.provider = provider
        inst.session_id = None
        inst.fallback_handoff = None
    if model is not None or switching:
        inst.model = model
    if secondary_selection is not None:
        _set_secondary(inst, secondary_selection)
    store.put(inst)
    log.info("[%s] models changed: %s -> %s/%s; secondary %s",
             inst.name, old, inst.provider, _model_label(inst), _secondary_label(inst))
    await interaction.response.send_message(
        f"✅ **{inst.name}**: primary `{inst.provider}` / `{_model_label(inst)}`, "
        f"secondary `{_secondary_label(inst)}`. Changes apply from the next message. "
        + ("The primary starts a **new session**." if switching else "Existing sessions are kept.")
    )


def _session_label(info: SessionInfo) -> str:
    title = info.title or "(untitled)"
    return f"{title[:50]} · {_display_path(info.workdir)}"[:100]


def _display_path(path: str) -> str:
    home = os.path.expanduser("~")
    return "~" + path[len(home):].replace("\\", "/") if path.startswith(home) else path


async def _session_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[discord.app_commands.Choice[str]]:
    """This channel's provider sessions, newest first, filtered by id/title/folder."""
    inst = store.get(interaction.channel_id) if interaction.channel_id else None
    if inst is None:
        return []
    needle = current.lower()
    choices = []
    for info in await asyncio.to_thread(get_provider(inst.provider).sessions):
        if needle in f"{info.id} {info.title} {info.workdir}".lower():
            mark = "▶ " if info.id == inst.session_id else ""
            choices.append(discord.app_commands.Choice(name=mark + _session_label(info), value=info.id))
        if len(choices) == 25:
            break
    return choices


@tree.command(
    name="session",
    description="Show this channel's agent session, or continue an existing one (e.g. from a terminal)",
)
@discord.app_commands.describe(
    session="Session to continue here (its folder becomes the workdir); omit to show the current one",
)
@discord.app_commands.autocomplete(session=_session_autocomplete)
async def cmd_session(interaction: discord.Interaction, session: str | None = None) -> None:
    inst = store.get(interaction.channel_id) if interaction.channel_id else None
    if inst is None:
        await interaction.response.send_message("❌ run this inside an agent channel")
        return
    if session is None:
        await interaction.response.send_message(
            f"**{inst.name}**: `{inst.provider}` session `{inst.session_id or 'new'}` in `{inst.workdir}`"
        )
        return
    session = session.strip()
    if inst.channel_id in _active_turns:
        await interaction.response.send_message(
            "❌ a turn is running in this channel — wait for it to finish first"
        )
        return
    other = next(
        (i for i in store.all() if i.session_id == session and i.channel_id != inst.channel_id), None
    )
    if other is not None:
        await interaction.response.send_message(
            f"❌ `{session}` is already used by instance **{other.name}** — "
            "two channels driving one session would collide"
        )
        return
    provider = get_provider(inst.provider)
    info = await asyncio.to_thread(provider.find_session, session)
    if info is None:
        await interaction.response.send_message(
            f"❌ no `{inst.provider}` session `{session}` found — pick one from the list "
            "(`/model provider:` first if it belongs to another CLI)"
        )
        return
    old = (inst.session_id, inst.workdir)
    inst.session_id = info.id
    inst.workdir = info.workdir
    inst.__post_init__()  # normalize workdir the same way loading does
    store.put(inst)
    log.info(
        "[%s] /session by %s: %s in %s -> %s in %s",
        inst.name, interaction.user, old[0], old[1], inst.session_id, inst.workdir,
    )
    await interaction.response.send_message(
        f"✅ **{inst.name}** continues `{inst.provider}` session `{info.id}`"
        + (f" ({info.title})" if info.title else "")
        + f" in `{inst.workdir}` from the next message. "
        "Close that session anywhere else it's open (e.g. a terminal) first."
    )


async def _provider_usage(name: str) -> str:
    try:
        text = await get_provider(name).usage()
    except Exception as e:
        log.warning("usage for %s failed: %s", name, e)
        text = f"❌ {e}"
    return f"**{name}**\n```\n{text[:1700]}\n```"


# Sign-ins in progress, one per CLI (a new /login for the same CLI replaces it).
_logins: dict[str, logins.LoginSession] = {}


async def _login_result(name: str, st: logins.Status, ok: bool, session: logins.LoginSession) -> str:
    if ok and st.logged_in:  # the live status check: a stale usage gate or sign-in failure ends now (#1779)
        log.info("%s signed in by /login: its agents use it again", name)
        await _after_sign_in(name)
    if st.logged_in and st.subscription:
        return f"✅ **{logins.LABELS[name]}** is signed in: {st.detail}."
    if st.logged_in:
        return f"⚠️ **{logins.LABELS[name]}** is signed in, but with {st.detail}, not a subscription."
    why = session.result_text() or ("timed out" if not ok else "unknown")
    return f"❌ **{logins.LABELS[name]}** sign-in didn't complete: {why}"


async def _finish_login(interaction: discord.Interaction, session: logins.LoginSession) -> None:
    """For device-code logins: report once you've approved in the browser."""
    ok = await session.wait()
    if _logins.get(session.name) is session:
        _logins.pop(session.name)
    msg = await _login_result(session.name, await logins.status(session.name), ok, session)
    try:
        await interaction.followup.send(msg, ephemeral=True)
    except discord.HTTPException:  # interaction token expired (15 min)
        channel = client.get_channel(interaction.channel_id)
        if channel is not None:
            await channel.send(msg)


@tree.command(name="login", description="Agent sign-in: show status, or log in with your subscription")
@discord.app_commands.describe(
    provider="CLI to sign in (omit to see every CLI's status)",
    code="Claude only: the code the sign-in page shows after you approve",
    again="Sign in again even if already signed in with a subscription",
)
@discord.app_commands.choices(
    provider=[discord.app_commands.Choice(name=logins.LABELS[p], value=p) for p in logins.PROVIDERS]
)
@discord.app_commands.default_permissions(administrator=True)
async def cmd_login(
    interaction: discord.Interaction,
    provider: str | None = None,
    code: str | None = None,
    again: bool = False,
) -> None:
    await interaction.response.defer(ephemeral=True)
    if provider is None:
        statuses = await asyncio.gather(*(logins.status(p) for p in logins.PROVIDERS))
        lines = [
            f"{'✅' if st.subscription else '⚠️' if st.logged_in else '❌' if st.installed else '➖'} "
            f"**{logins.LABELS[p]}**: {st.detail}"
            for p, st in zip(logins.PROVIDERS, statuses)
        ]
        if config.IGNORED_API_KEYS:
            lines.append(f"🔑 ignoring API keys set on this machine: {', '.join(config.IGNORED_API_KEYS)}")
        elif config.ALLOW_AGENT_API_KEYS:
            lines.append("🔑 `ALLOW_AGENT_API_KEYS` is on: API keys in the environment are used")
        lines.append("Sign in with `/login provider:<name>`.")
        await interaction.followup.send("\n".join(lines), ephemeral=True)
        return

    label = logins.LABELS[provider]
    if code:
        session = _logins.get(provider)
        if session is None or not session.needs_code or session.done:
            await interaction.followup.send(
                f"No {label} sign-in is waiting for a code. Start one with `/login provider:{provider}`.",
                ephemeral=True,
            )
            return
        log.info("/login %s: code submitted by %s", provider, interaction.user)
        await session.submit_code(code)
        ok = await session.wait(timeout=90)
        _logins.pop(provider, None)
        st = await logins.status(provider)
        await interaction.followup.send(await _login_result(provider, st, ok, session), ephemeral=True)
        return

    await _start_login(interaction, provider, again, deferred=True)


async def _start_login(interaction: discord.Interaction, provider: str, again: bool, deferred: bool = False) -> None:
    """Start the provider's sign-in (/login, or the Sign in button of a sign-in offer)."""
    if not deferred:
        await interaction.response.defer(ephemeral=True)
    label = logins.LABELS[provider]
    st = await logins.status(provider)
    if not st.installed:
        await interaction.followup.send(
            f"❌ {st.detail} Or rerun the setup script to install {label}.",
            ephemeral=True,
        )
        return
    if st.subscription and not again:
        await _after_sign_in(provider)  # signed in: a stale usage gate ends now (#1779)
        await interaction.followup.send(
            f"✅ {label} is already signed in: {st.detail}. Its agents use it now. "
            "Use `again:True` to sign in again (e.g. with another account).",
            ephemeral=True,
        )
        return
    if (old := _logins.pop(provider, None)) is not None:
        old.cancel()
    session = logins.LoginSession(provider)
    log.info("/login %s started by %s", provider, interaction.user)
    try:
        await session.start()
    except (logins.LoginError, OSError) as e:
        await interaction.followup.send(f"❌ {e}", ephemeral=True)
        return
    _logins[provider] = session
    steps = [f"1. Open <{session.url}> and sign in with the account that has your {label} subscription."]
    if session.confirm_code:
        steps.append(f"2. Check the page shows the code **{session.confirm_code}**, then approve.")
    if session.needs_code:
        steps.append(
            f"2. After you approve, the page shows a code. Send it with "
            f"`/login provider:{provider} code:<the code>`."
        )
    else:
        steps.append("3. I'll confirm here once it completes.")
        asyncio.get_running_loop().create_task(_finish_login(interaction, session))
    await interaction.followup.send("\n".join(steps), ephemeral=True)


@tree.command(name="usage", description="Show plan usage / remaining quota as the agent CLI reports it")
@discord.app_commands.describe(
    provider="Which CLI to ask (default: this channel's provider, or all outside agent channels)"
)
@discord.app_commands.choices(
    provider=[discord.app_commands.Choice(name=p, value=p) for p in [*provider_names(), "all"]]
)
async def cmd_usage(interaction: discord.Interaction, provider: str | None = None) -> None:
    await interaction.response.defer()
    inst = store.get(interaction.channel_id) if interaction.channel_id else None
    if provider is None:
        provider = inst.provider if inst else "all"
    names = provider_names() if provider == "all" else [provider]
    log.info("/usage by %s: %s", interaction.user, ", ".join(names))
    for block in await asyncio.gather(*(_provider_usage(n) for n in names)):
        await interaction.followup.send(block)


QR_HELP = (
    "Scan with the **bot** phone (WhatsApp → Linked devices → Link a device). "
    "QR codes rotate quickly — rerun `/whatsapp qr:True` if it expires."
)


def _wa_qr_file() -> discord.File | None:
    png = wa.qr_png() if wa is not None else None
    return discord.File(io.BytesIO(png), filename="whatsapp-qr.png") if png else None


@tree.command(name="whatsapp", description="WhatsApp mirror status, or link the bot account")
@discord.app_commands.describe(
    phone="Bot account's number (with country code); default WHATSAPP_BOT_NUMBER, else a QR",
    qr="Show the pairing QR code even if WHATSAPP_BOT_NUMBER is set",
    reset="Move the stored WhatsApp session to a backup and pair from scratch (admin)",
    hub="Create the Agents hub group (all machines' agents) if missing, and show its invite link",
)
@discord.app_commands.default_permissions(administrator=True)
async def cmd_whatsapp(
    interaction: discord.Interaction,
    phone: str | None = None,
    qr: bool = False,
    reset: bool = False,
    hub: bool = False,
) -> None:
    if not config.WHATSAPP_ENABLED:
        await interaction.response.send_message(
            "WhatsApp mirror is off — set `WHATSAPP_OWNER` in `.env` and restart."
        )
        return
    if wa is None:
        await interaction.response.send_message("❌ WhatsApp bridge failed to start (see logs).")
        return
    if reset:
        perms = getattr(interaction.user, "guild_permissions", None)
        if not (perms and perms.administrator):
            await interaction.response.send_message("❌ `reset` is for server admins only.", ephemeral=True)
            return
        await interaction.response.defer()
        log.warning("/whatsapp reset by %s", interaction.user)
        try:
            backup = await wa.reset()
        except Exception as e:
            log.exception("whatsapp: reset failed")
            await interaction.followup.send(f"❌ reset failed: {e}")
            return
        await wa.ensure_pairing_window()
        await interaction.followup.send(
            f"♻️ WhatsApp session moved to `data/{backup.name}`; the bridge restarted. "
            "Run `/whatsapp` (code) or `/whatsapp qr:True` to pair."
        )
        return
    if hub:
        if not wa.linked:
            await interaction.response.send_message("❌ link WhatsApp first: `/whatsapp`.")
            return
        await interaction.response.defer()
        created = await wa.ensure_hub()
        if not wa.hub_jid:
            await interaction.followup.send("❌ could not create the hub group (see logs).")
            return
        link = await wa.hub_invite_link()
        state = "created; its first message lists the commands" if created else "exists"
        await interaction.followup.send(
            f"✅ WhatsApp **{whatsapp_hub.HUB_NAME}** {state}. Send `help` there for the commands."
            + (f"\nInvite link (to rejoin): <{link}>" if link else ""))
        return
    if wa.linked:
        groups = [i for i in store.all() if i.wa_group]
        hub_line = (f" Hub: **{whatsapp_hub.HUB_NAME}**." if wa.hub_jid
                    else " No hub group: `/whatsapp hub:True`.")
        await interaction.response.send_message(
            f"✅ WhatsApp linked — {len(groups)} group(s) mirrored to owner `{config.WHATSAPP_OWNER}`."
            + hub_line
        )
        return
    await interaction.response.defer()
    phone = None if qr else (phone or config.WHATSAPP_BOT_NUMBER)
    if phone:
        try:
            code = await wa.pair_code(phone)
        except Exception as e:
            log.exception("whatsapp: pairing code failed")
            file = _wa_qr_file()
            msg = f"❌ pairing code failed: {e}"
            if file:
                await interaction.followup.send(f"{msg}\nScan this QR instead. {QR_HELP}", file=file)
            else:
                await interaction.followup.send(f"{msg}\nTry `/whatsapp qr:True` for a QR code.")
            return
        await interaction.followup.send(
            f"On the **bot** phone: WhatsApp → Linked devices → Link a device → "
            f"*Link with phone number instead* → enter **`{code}`**"
        )
        return
    try:
        await wa.ensure_pairing_window()
    except Exception:
        log.exception("whatsapp: could not reopen the pairing window")
    file = _wa_qr_file()
    if file is None:
        await interaction.followup.send("⏳ still connecting to WhatsApp — try again in a few seconds.")
        return
    await interaction.followup.send(QR_HELP, file=file)


@tree.command(name="logs", description="Post this machine's recent harness logs as a file (secrets removed)")
@discord.app_commands.describe(lines="How many recent lines from each log (default 3000)")
@discord.app_commands.default_permissions(administrator=True)
async def cmd_logs(interaction: discord.Interaction, lines: int = 3000) -> None:
    await interaction.response.defer()
    header = [f"bot {client.user} · {len(_active_turns)} turn(s) running"] + [
        f"instance {i.name}: {i.provider}/{_model_label(i)} session={i.session_id} "
        f"workdir={i.workdir}{' (stopped)' if i.stopped else ''}"
        for i in store.all()
    ]
    text = await asyncio.to_thread(logfile.export, max(100, min(lines, 20000)), header)
    data, name = text.encode(), f"logs-{_slug(socket.gethostname())}-{time.strftime('%Y%m%d-%H%M%S')}.txt"
    if len(data) > 7_000_000:  # under Discord's upload limit
        data, name = gzip.compress(data), name + ".gz"
    log.info("/logs by %s: %d bytes", interaction.user, len(data))
    await interaction.followup.send(
        f"📄 Logs from **{socket.gethostname()}** ({client.user.name}), secrets removed. "
        "Hand this to whoever is debugging, or tell the agent on another machine where it is.",
        file=discord.File(io.BytesIO(data), filename=name),
    )


@tree.command(name="worklog", description="Open the agents' shared worklog dashboard, or run a wl command")
@discord.app_commands.describe(
    command='A wl command, e.g. "list --all", "show 8", "log" (default: dashboard link)'
)
async def cmd_worklog(interaction: discord.Interaction, command: str | None = None) -> None:
    if worklog is None or not worklog.ready.is_set():
        await interaction.response.send_message("The worklog isn't running on this machine.", ephemeral=True)
        return
    if command is None:
        await interaction.response.send_message(f"[Open the worklog dashboard]({worklog.dashboard_url()})")
        return
    await interaction.response.defer()
    try:
        argv = shlex.split(command)
    except ValueError as e:
        await interaction.followup.send(f"❌ {e}")
        return
    ok, text = await worklog.run(argv, f"human:{interaction.user.name}")
    chunks = discord_markdown.split_message(("" if ok else "❌ ") + (text or "(nothing)"), DISCORD_MSG_LIMIT)
    await interaction.followup.send(chunks[0])
    for chunk in chunks[1:]:
        await interaction.channel.send(chunk)


@tree.command(name="uptime", description="Internet and system uptime: outages, availability, history")
@discord.app_commands.describe(recent="How many recent outages to list (default 5)")
async def cmd_uptime(interaction: discord.Interaction, recent: int = 5) -> None:
    text = uptime.summary(recent=max(0, min(recent, 25)))
    await interaction.response.send_message(text[:DISCORD_MSG_LIMIT])


@tree.command(name="list", description="List all agent instances")
async def cmd_list(interaction: discord.Interaction) -> None:
    active = [i for i in store.all() if not i.stopped and _channel_alive(i)]
    resumable = [i for i in store.all() if i.stopped or not _channel_alive(i)]
    lines = [
        f"• **{i.name}** — `{i.provider}` / `{_model_label(i)}` @ `{i.workdir}`"
        + (f" (session: `{i.session_id}`)" if i.session_id else " (no session yet)")
        for i in active
    ]
    if resumable:
        lines += ["", "_inactive — `/resume name:<name>` brings it back, `/delete name:<name>` removes for good:_"]
        lines += [
            f"• **{i.name}**" + ("" if i.stopped else " (channel deleted)")
            for i in resumable
        ]
    await interaction.response.send_message("\n".join(lines) or "no instances yet")


async def _run_cmd(*args: str, timeout: float = 300) -> tuple[int, str]:
    """Run a command in the repo dir; return (returncode, combined output)."""
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=config.BASE_DIR,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 1, f"`{' '.join(args)}` timed out after {timeout:.0f}s"
    return proc.returncode or 0, out.decode("utf-8", "replace").strip()


RESTART_LOG = logfile.LOG_DIR / "restart.log"
RESTART_CHECK_S = 180  # a restart that has not replaced this process by then has failed


def _restart_harness() -> None:
    """Replace the running harness with a fresh one (after a code update).

    Under systemd the unit is restarted (its watchdog unit follows through
    BindsTo/Wants). On Windows, install-windows-tasks.ps1 -Start restarts the
    scheduled tasks from outside this process tree. Otherwise the process
    re-execs itself in place. The new process logs "harness starting" with its
    PID and commit; if this process still runs after RESTART_CHECK_S, an error
    is logged.
    """
    unit = service.current_unit()
    windows = not unit and os.name == "nt" and (config.BASE_DIR / "install-windows-tasks.ps1").exists()
    how = unit or ("windows scheduled task" if windows else "exec")
    log.warning("restarting harness (%s): pid %d, commit %s", how, os.getpid(), logfile._git_head())
    if unit:
        # The uptime monitor isn't bound to the bot; restart it so it runs new code too.
        subprocess.run(
            ["systemctl", "--user", "--no-block", "try-restart", service.UPTIME_UNIT], check=False
        )
        # --no-block queues the job and returns before systemd kills this process.
        subprocess.Popen(["systemctl", "--user", "--no-block", "restart", unit])
        _watch_restart(how)
    elif windows:
        _windows_restart()
        _watch_restart(how)
    else:
        os.chdir(config.BASE_DIR)
        # config removed the bot token from os.environ (#2761): give back one that did not come from .env.
        os.execve(sys.executable, [sys.executable, "-m", "harness.bot"], {**os.environ, **config.DROPPED_REAL_ENV})


def _windows_restart() -> None:
    """Run install-windows-tasks.ps1 -Start outside this process tree (#192, #489).

    The script stops every owned process tree (this one too) and starts the
    tasks again. `start /b` runs it from cmd.exe, which exits at once, so the
    tree kill does not stop the script. Its output goes to RESTART_LOG.
    """
    RESTART_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(RESTART_LOG, "ab") as out:
        out.write(f"\n{time.strftime('%Y-%m-%d %H:%M:%S')} restart requested by pid {os.getpid()}\n".encode())
        out.flush()
        subprocess.Popen(
            _windows_restart_cmd(), cwd=config.BASE_DIR, stdin=subprocess.DEVNULL, stdout=out,
            stderr=subprocess.STDOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )


def _windows_restart_cmd() -> str:
    """The cmd.exe command line for _windows_restart, as one string.

    A string, not a list: subprocess.list2cmdline writes '""' as \\"\\", and
    `start` then takes that as the program to run, so the script never ran and
    cmd.exe hung (#489).
    """
    script = str(config.BASE_DIR / "install-windows-tasks.ps1")
    ps = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
          "-File", script, "-Start"]
    return 'cmd.exe /c start "" /b ' + subprocess.list2cmdline(ps)


def _watch_restart(how: str) -> None:
    """Log an error if this process still runs RESTART_CHECK_S after a restart request."""
    def check() -> None:
        tail = ""
        if how == "windows scheduled task":
            try:
                tail = "; restart.log ends:\n" + RESTART_LOG.read_text(errors="replace")[-1500:]
            except OSError:
                pass
        log.error("restart (%s) did not replace pid %d after %ds; restart by hand%s",
                  how, os.getpid(), RESTART_CHECK_S, tail)

    timer = threading.Timer(RESTART_CHECK_S, check)
    timer.daemon = True
    timer.start()


async def _announce_update() -> None:
    """After a /update restart, confirm in the channel that asked for it."""
    if not UPDATE_MARKER.exists():
        return
    try:
        info = json.loads(UPDATE_MARKER.read_text())
        UPDATE_MARKER.unlink()
        _, head = await _run_cmd("git", "log", "-1", "--format=%h %s")
        channel = client.get_channel(info["channel_id"])
        if channel is not None:
            await channel.send(f"✅ harness back online on `{head}` (was `{info['old']}`)")
        if channel is not None and info.get("req"):
            # An `/update all` this machine asked for: report every machine once more,
            # with the results that came in while it restarted.
            for _ in range(60):
                if worklog is not None and worklog.ready.is_set():
                    break
                await asyncio.sleep(2)
            await asyncio.sleep(30)
            await channel.send("**/update all results**\n" + _update_report(int(info["req"])))
    except Exception:
        log.exception("could not announce update")


async def _update_steps(force: bool) -> tuple[str, list[str], str, str]:
    """Pull the latest code and get it ready to run; the caller restarts.

    Returns (outcome, report lines, old commit, new commit). The outcome is
    "error" (nothing changed that needs a restart), "current" (already up to
    date, no restart) or "restart". The shared-checkout fast-forward (#872)
    does not run git in this checkout meanwhile.
    """
    async with _live_git_lock:
        return await _update_steps_locked(force)


async def _update_steps_locked(force: bool) -> tuple[str, list[str], str, str]:
    _, old = await _run_cmd("git", "rev-parse", "--short", "HEAD")
    rc, pull_out = await _run_cmd("git", "pull", "--ff-only")
    if rc != 0:
        return "error", [f"❌ `git pull` failed, not restarting:\n```\n{pull_out[-1500:]}\n```"], old, old
    _, new = await _run_cmd("git", "rev-parse", "--short", "HEAD")
    if old == new and await _running_stale():
        # The checkout is current, but this process runs older code (an agent committed
        # here and pushed, #560): restart onto it, and report from the running commit.
        _, old = await _run_cmd("git", "rev-parse", "--short", _RUNNING_HEAD)
    if old == new and not force:
        return "current", [f"✅ already up to date at `{new}` — not restarting."], old, new

    lines = [f"⬇️ `{old}` → `{new}`"]
    if old != new:
        _, log_out = await _run_cmd("git", "log", "--format=• %h %s", f"{old}..{new}")
        lines.append(log_out[:1200])
        _, changed = await _run_cmd("git", "diff", "--name-only", old, new)
        if "requirements.txt" in changed.split():
            rc, pip_out = await _run_cmd(*service.pip_install_cmd())
            if rc != 0:
                lines.append(f"❌ dependency install failed, not restarting:\n```\n{pip_out[-1200:]}\n```")
                return "error", lines, old, new
            lines.append("📦 dependencies updated")
    if os.name != "nt":
        # Unit-file sync runs from the new code, so template changes land with the pull.
        rc, units_out = await _run_cmd(sys.executable, "-m", "harness.service")
        if rc != 0:
            lines.append(f"❌ service file sync failed, not restarting:\n```\n{units_out[-1200:]}\n```")
            return "error", lines, old, new
        if units_out.startswith("updated"):
            lines.append(f"🛠️ systemd units {units_out}")
    lines.append("🔄 restarting…")
    return "restart", lines, old, new


def _busy_turns(cut_idle: bool = False, now: float | None = None) -> list[str]:
    """What a restart would stop now: running turns, turns that only wait for their background
    subagents, and turns queued in a channel. Empty: it is safe to restart.
    cut_idle: leave out the turns whose main agent is idle and only background subagents run
    (update_queue.cuttable): a late drain may stop them, and their sessions resume (#2705)."""
    out = []
    for turn in _active_turns.values():
        if cut_idle and update_queue.cuttable(turn, now):
            continue
        out.append(turn["instance"] + (" (subagents)" if turn.get("waiting_background") else ""))
    for channel_id, lock in _channel_locks.items():
        if lock.locked() and channel_id not in _active_turns:
            inst = store.get(channel_id)
            out.append(f"{inst.name if inst else channel_id} (queued)")
    return sorted(out)


# The commit this process runs (set in main). The checkout can be newer than it: agents
# commit in this repo and push, so `git pull` then brings nothing, yet a restart is due.
_RUNNING_HEAD = ""


async def _running_stale() -> bool:
    """True when the checkout's HEAD is not the commit this process started from."""
    if not _RUNNING_HEAD:
        return False
    rc, head = await _run_cmd("git", "rev-parse", "HEAD")
    return rc == 0 and head.strip() != _RUNNING_HEAD


async def _needs_update() -> bool:
    """An update would change the code this process runs: new upstream commits (or unknown),
    or a checkout newer than this process."""
    return await _upstream_ahead() != 0 or await _running_stale()


async def _upstream_ahead() -> int | None:
    """How many commits `git pull` would bring in (None: unknown, e.g. the fetch failed)."""
    rc, _ = await _run_cmd("git", "fetch", "--quiet")
    if rc != 0:
        return None
    rc, out = await _run_cmd("git", "rev-list", "--count", "HEAD..@{u}")
    return int(out) if rc == 0 and out.strip().isdigit() else None


def _machine() -> str:
    return socket.gethostname().split(".")[0]


# ------------------------------------------------------------------ shared checkouts (#872)
# Subagents in worktrees cannot run git in the shared checkouts (Claude Code's worktree guard),
# so the harness fast-forwards them (harness/sharedff.py): after a `wl done` of one of this bot's
# agents and every sharedff.EVERY seconds. The harness's own checkout moves under _live_git_lock,
# which /update also holds; the moved code runs after the next restart (`/update` sees the
# checkout newer than this process and restarts onto it).
_live_git_lock = asyncio.Lock()
_shared_ff_wake = asyncio.Event()
_shared_ff_done: list[int] = []  # work items whose `wl done` asked for a sweep


def _on_wl_done(ev: dict) -> None:
    if type(ev.get("task")) is int:
        _shared_ff_done.append(ev["task"])
    _shared_ff_wake.set()


async def _shared_ff_loop() -> None:
    from . import sharedff
    if not sharedff.ENABLED:
        return
    sweeper = sharedff.Sweeper()
    await asyncio.sleep(60)  # first sweep a minute after the start
    while True:
        try:
            await _shared_ff_sweep(sweeper)
        except Exception:
            log.exception("shared checkout fast-forward failed")
        try:
            await asyncio.wait_for(_shared_ff_wake.wait(), sharedff.EVERY)
            await asyncio.sleep(15)  # one sweep for several `wl done` in a row
        except asyncio.TimeoutError:
            pass


async def _shared_ff_sweep(sweeper) -> None:
    from . import sharedff
    _shared_ff_wake.clear()
    items = list(dict.fromkeys(_shared_ff_done))
    _shared_ff_done.clear()
    tops = await asyncio.to_thread(sharedff.checkouts, [inst.workdir for inst in store.all()])
    leases = list(worklog.state.leases) if worklog is not None else []
    own = os.path.realpath(config.BASE_DIR)
    trigger = items[-1] if items else None
    news = await asyncio.to_thread(sweeper.sweep, [t for t in tops if t != own], leases, trigger=trigger)
    if own in tops and update_queue.active() is None:
        async with _live_git_lock:
            news += await asyncio.to_thread(sweeper.sweep, [own], leases, trigger=trigger)
    if news and items and worklog is not None and worklog.ready.is_set():
        text = sharedff.note_text(news)
        for num in items:
            await worklog.post({"op": "note", "by": f"harness@{worklog.machine}", "task": num, "harness": True,
                                "text": text},
                               settle=0)


# ------------------------------------------------------------------ queued update (#524)
_drain_task: asyncio.Task | None = None


def _start_drain() -> None:
    global _drain_task
    if _drain_task is None or _drain_task.done():
        _drain_task = asyncio.get_running_loop().create_task(_drain_loop())


def _update_queue_startup() -> None:
    """At start-up: after a queued update's restart, deliver the held worklog messages and
    clear the record (so the new process does not update again); after a crash during the
    drain, drain again."""
    rec = update_queue.load()
    if rec is None:
        return
    if rec.get("phase") == "deferred":
        log.info("harness update deferred (%s)", update_queue.status_line(rec))
        _start_drain()
    elif rec.get("phase") == "restarting":
        held = update_queue.take_held()
        log.info("queued update done; %d held worklog message(s) to deliver", len(held))
        if held:
            asyncio.get_running_loop().create_task(_deliver_held(held, delay=45))
        if rec.get("notified"):
            asyncio.get_running_loop().create_task(
                _wake_drained(rec["notified"], update_queue.WAKE_DONE, delay=45))
    else:
        log.warning("harness update still pending (%s); draining", update_queue.status_line(rec))
        _start_drain()


async def _deliver_held(held: list, delay: float = 0) -> None:
    """Deliver the worklog messages a pending update held (after the resume turns started)."""
    for _ in range(90):
        if worklog is not None and worklog.ready.is_set():
            break
        await asyncio.sleep(2)
    await asyncio.sleep(delay)

    def task_state(num: int):
        task = worklog.state.tasks.get(num) if worklog is not None else None
        return (task.status, task.owner) if task else None

    held = update_queue.prepare_held(held, task_state)
    for worker, sender, text in held:
        try:
            await _worklog_deliver(worker, sender, text)
        except Exception:
            log.exception("could not deliver a held worklog message to %s", worker)


async def _wake_drained(names: list[str], text: str, delay: float = 0) -> None:
    """Tell each agent that got the drain prompt that the update is done or dropped, so it
    continues its work and does not wait for an update that does not come."""
    for _ in range(90):
        if worklog is not None and worklog.ready.is_set():
            break
        await asyncio.sleep(2)
    if worklog is None:
        return
    await asyncio.sleep(delay)
    for name in names:
        try:
            await _worklog_deliver(worklog.worker_name(name), "harness", text)
        except Exception:
            log.exception("could not wake %s after the harness update", name)


async def _drain_loop() -> None:
    """While an update is pending: prompt the agents once, and update when no turn runs. While it
    is deferred: wait for its retry time, then drain again (#2705)."""
    while True:
        try:
            if update_queue.retry_due() is not None:
                log.warning("deferred harness update: draining again (%s)", update_queue.status_line(update_queue.load()))
            if update_queue.draining() is None and update_queue.deferred() is None:
                return
            if update_queue.draining() is not None and await _drain_tick():
                if update_queue.deferred() is None:
                    return
        except Exception:
            log.exception("update drain check failed")
        await asyncio.sleep(update_queue.DRAIN_CHECK_S)


async def _send_drain_prompts(notified: set[str]) -> list[str]:
    """Send the drain prompt into each running or background turn that has not had it."""
    sent = []
    for channel_id in list(_active_turns):
        inst = store.get(channel_id)
        channel = client.get_channel(channel_id)
        if inst is None or inst.name in notified or not isinstance(channel, discord.TextChannel) \
                or not _can_steer(inst):
            continue
        prompt = update_queue.DRAIN_PROMPT
        anchor = await _worklog_anchor(channel, prompt, prompt)
        if _steer(inst, anchor, prompt):
            log.info("[%s] update drain prompt sent into the turn", inst.name)
            sent.append(inst.name)
    return sent


async def _drain_tick(now: float | None = None) -> bool:
    """One check of a pending update. True when it is over (updated, or dropped)."""
    rec = update_queue.draining()
    if rec is None:
        return True
    sent = await _send_drain_prompts(set(rec.get("notified", [])))
    waiting = _busy_turns()
    rec = update_queue.draining()  # again: held messages may have come in meanwhile
    if rec is None:
        return True
    rec["notified"] = sorted(set(rec.get("notified", [])) | set(sent))
    rec["waiting"] = waiting
    update_queue.save(rec)
    # After the soft limit, idle turns that only wait for background subagents do not block (#2705).
    blocking = _busy_turns(cut_idle=True, now=now) if waiting and update_queue.soft(rec, now) else waiting
    if blocking and update_queue.overdue(rec, now):
        await _drain_defer(rec, blocking, now)
        return True
    if blocking:
        return False
    cut = [w for w in waiting if w not in blocking]
    log.warning("queued update: no agent turn runs in the foreground now; updating"
                + (f" (stops the background subagents of: {', '.join(cut)}; their sessions resume)" if cut else ""))
    try:
        outcome, lines, old, new = await _update_steps(False)
    except Exception as e:
        log.exception("queued update failed")
        outcome, lines, old, new = "error", [f"❌ {e}"], "", ""
    channel = client.get_channel(rec.get("channel_id") or 0)
    if channel is not None:
        await channel.send("**Queued update**\n" + "\n".join(lines))
    await _finish_queued(rec, outcome, lines, old, new)
    return True


def _update_text(outcome: str, lines: list[str]) -> str:
    """The short result for an `updated` worklog event."""
    return {"restart": "pulled; restarting", "current": "already up to date"}.get(
        outcome, lines[-1].split("\n")[0].lstrip("❌ ")[:300])


async def _finish_queued(rec: dict, outcome: str, lines: list[str], old: str, new: str) -> None:
    """Report a queued update's result for each `/update all` request it holds; then restart,
    or (no restart) drop the pending update and deliver what it held."""
    asker_req = None
    for req, info in rec.get("reqs", {}).items():
        if worklog is not None:
            await worklog.report_update(int(req), outcome != "error", _update_text(outcome, lines), old, new)
            channel = client.get_channel(info.get("channel") or 0) if info.get("asker") else None
            if channel is not None:
                await channel.send("**/update all results**\n" + _update_report(int(req)))
                asker_req = (int(req), info.get("channel"))
    if outcome != "restart":
        await _deliver_held(update_queue.take_held())
        return
    if asker_req:
        UPDATE_MARKER.write_text(json.dumps({"channel_id": asker_req[1], "old": old, "req": asker_req[0]}))
    elif rec.get("channel_id"):
        UPDATE_MARKER.write_text(json.dumps({"channel_id": rec["channel_id"], "old": old}))
    update_queue.mark_restarting()
    await asyncio.sleep(1)
    _restart_harness()


def _drain_channel(rec: dict):
    """Where a notice about a queued update goes: the asker's channel, else the health agent's
    (`wl update` passes no channel, and a notice to channel 0 was lost: agent-stall fix)."""
    channel_id = rec.get("channel_id") or next(
        (info.get("channel") for info in rec.get("reqs", {}).values() if info.get("channel")), None)
    channel = client.get_channel(channel_id or 0)
    if channel is None and (inst := _health_agent()) is not None:
        channel = client.get_channel(inst.channel_id)
    return channel


DEFER_NOTICE_AT = 3  # defers in a row before the asker's channel hears of it (before that, the log only)


async def _drain_defer(rec: dict, waiting: list[str], now: float | None = None) -> None:
    """After UPDATE_DRAIN_MAX_MIN with a turn still in its foreground part: defer the update (#2705).
    A drain without a limit stops all work on the machine (no dispatch, all agent mail held), so the
    held mail goes out and dispatch starts again; the drain starts again by itself after
    UPDATE_RETRY_MIN. The drained agents get WAKE_DEFERRED. The channel hears of it only after
    DEFER_NOTICE_AT defers in a row (then a person may want `/update force:True`)."""
    held = update_queue.take_held()
    notified = list(rec.get("notified") or [])
    rec = update_queue.defer(rec, now)
    at = time.strftime("%H:%M", time.localtime(rec["retry_at"]))
    why = f"still in the foreground: {', '.join(waiting)}"
    log.warning("queued update deferred (%d): after %.0f min %s; drains again at %s",
                rec["defers"], config.UPDATE_DRAIN_MAX_MIN, why, at)
    if rec["defers"] == DEFER_NOTICE_AT and (channel := _drain_channel(rec)) is not None:
        text = (f"⏸️ The harness update on **{_machine()}** queued by {rec.get('by') or '?'} is deferred "
                f"{rec['defers']} times: each time after {config.UPDATE_DRAIN_MAX_MIN:.0f} min a turn still ran in "
                f"the foreground ({', '.join(waiting)}). It tries again at {at} by itself. "
                "`/update force:True` restarts now and stops the running turns; `/update cancel:True` drops it.")
        try:
            await channel.send(text[:DISCORD_MSG_LIMIT])
        except discord.HTTPException:
            log.exception("could not post the drain defer notice")
    await _deliver_held(held)
    if notified:
        await _wake_drained(notified, update_queue.WAKE_DEFERRED.format(
            limit=f"{config.UPDATE_DRAIN_MAX_MIN:.0f}", why=why, at=at))


async def _report_forced(rec: dict | None, old: str, new: str) -> None:
    """A forced or idle /update restarts while an update is queued: answer the queued requests."""
    if rec is None or worklog is None:
        return
    for req in rec.get("reqs", {}):
        await worklog.report_update(int(req), True, "pulled; restarting", old, new)


async def _cancel_queued_update(who: str, answer: Callable[[str], Awaitable[object]] | None = None) -> str:
    """`/update cancel:True` and `wl update --cancel`: drop this machine's queued update, answer
    its `/update all` requests, and deliver the worklog messages it held. Returns the answer
    (also given to answer() before the held messages go out)."""
    rec = update_queue.load()  # also a deferred one
    if rec is None:
        text = f"No harness update is pending on {_machine()}."
        if answer is not None:
            await answer(text)
        return text
    held = update_queue.take_held()
    log.info("/update cancel by %s (%d held messages)", who, len(held))
    notified = list(rec.get("notified") or [])
    text = (f"⏹️ The pending update on {_machine()} is dropped. Work dispatch starts again; "
            f"{len(held)} held worklog message(s) go to the agents now.")
    if answer is not None:
        await answer(text)
    if worklog is not None:
        for req in rec.get("reqs", {}):
            await worklog.report_update(int(req), False, f"queued update cancelled by {who}")
    await _deliver_held(held)
    if notified:
        await _wake_drained(notified, update_queue.WAKE_DROPPED.format(why=f"cancelled by {who}"))
    return text


@tree.command(name="update", description="Pull the latest harness code from GitHub and restart")
@discord.app_commands.describe(
    force="Restart now, even if already up to date or while agent turns are running (stops them)",
    all="Update every machine's harness (through the worklog) and report each result here",
    cancel="Drop this machine's pending (queued) update; work dispatch starts again",
)
@discord.app_commands.default_permissions(administrator=True)
async def cmd_update(interaction: discord.Interaction, force: bool = False, all: bool = False,
                     cancel: bool = False) -> None:
    if cancel:
        await _cancel_queued_update(interaction.user.name, interaction.response.send_message)
        return
    if all:
        if worklog is None or not worklog.ready.is_set():
            await interaction.response.send_message("The worklog isn't running on this machine; "
                                                    "`all:True` needs it.")
            return
        await interaction.response.defer()
        log.info("/update all by %s (force=%s)", interaction.user, force)
        ok, text = await worklog.post({
            "op": "update", "by": f"human:{interaction.user.name}", "force": force,
            "machine": worklog.machine, "channel": interaction.channel_id,
        })
        machines = sorted(worklog.bot_machines())
        await interaction.followup.send(
            (f"⬇️ Update requested on {len(machines)} machines: {', '.join(machines)}. "
             f"Each reports here when it has pulled; this machine updates last."
             + ("" if force else " A machine with agent turns running queues the update: its agents get "
                                 "a prompt to stop at a safe point, and it updates when no turn runs."))
            if ok else f"❌ The update request was refused: {text}"
        )
        return
    working = _busy_turns()
    if working and not force:
        if (rec := update_queue.active()) is not None:
            await interaction.response.send_message(
                f"⏳ Already queued: {update_queue.status_line(rec)}. "
                "`/update force:True` restarts now; `/update cancel:True` drops it.")
            return
        await interaction.response.defer()
        ahead = await _upstream_ahead()
        if ahead == 0 and not await _running_stale():
            _, head = await _run_cmd("git", "rev-parse", "--short", "HEAD")
            await interaction.followup.send(f"✅ already up to date at `{head}` — nothing to queue.")
            return
        log.info("/update by %s queued: %d turn(s) run", interaction.user, len(working))
        update_queue.queue(f"human:{interaction.user.name}", channel_id=interaction.channel_id)
        _start_drain()
        await interaction.followup.send(
            f"⏸️ Update queued ({'the running code is older than the checkout' if ahead == 0 else f'{ahead} new commit(s)' if ahead is not None else 'unknown number of new commits'}). "
            f"Still running: {', '.join(working)}. Each agent gets a prompt to reach a safe point and end "
            "its turn; no new work items start. The update runs when no turn runs (checked every "
            f"{update_queue.DRAIN_CHECK_S} s). After {config.UPDATE_DRAIN_SOFT_MIN:.0f} min, an agent that only waits "
            "for background subagents does not block it: the restart stops them and its session resumes. If a turn "
            f"still runs in the foreground after {config.UPDATE_DRAIN_MAX_MIN:.0f} min, the update is deferred and "
            f"tries again after {config.UPDATE_RETRY_MIN:.0f} min. `/update force:True` restarts now; "
            "`/update cancel:True` drops it.")
        return
    await interaction.response.defer()
    log.info("/update by %s (force=%s)", interaction.user, force)
    outcome, lines, old, new = await _update_steps(force)
    await interaction.followup.send("\n".join(lines))
    if outcome != "restart":
        return
    await _report_forced(update_queue.active(), old, new)
    UPDATE_MARKER.write_text(json.dumps({"channel_id": interaction.channel_id, "old": old}))
    update_queue.mark_restarting()  # a queued update is done with this restart
    await asyncio.sleep(1)  # let the followup flush before the process goes away
    _restart_harness()


UPDATE_HANDLED = config.DATA_DIR / "update_handled.json"
UPDATE_WAIT = 120  # the asking machine waits this long for the others before it updates itself


def _update_handled(req: int) -> bool:
    """Mark an `/update all` request as handled here; True if it already was.

    Kept on disk, so a restart (or a report that failed to post) never runs it twice.
    """
    try:
        done = set(json.loads(UPDATE_HANDLED.read_text()))
    except (OSError, ValueError):
        done = set()
    if req in done:
        return True
    UPDATE_HANDLED.write_text(json.dumps(sorted(done | {req})[-50:]))
    return False


def _update_report(req: int) -> str:
    """One line per machine for an `/update all` request, plus machines with no answer yet."""
    if worklog is None or req not in worklog.state.updates:
        return "No results for this update."
    results = worklog.state.updates[req]["results"]
    lines = []
    for machine in sorted(results):
        r = results[machine]
        move = f"`{r['old']}` → `{r['new']}`" if r["old"] and r["new"] and r["old"] != r["new"] else ""
        lines.append(f"{'✅' if r['ok'] else '❌'} **{machine}** {move} {r['text']}".replace("  ", " "))
    missing = sorted(worklog.bot_machines() - set(results))
    if missing:
        lines.append("⏳ no answer yet: " + ", ".join(missing))
    return "\n".join(lines)


async def _worklog_update(req: int, request: dict) -> None:
    """This machine's part of an `/update all` request (from the worklog)."""
    if worklog is None or _update_handled(req):
        return
    asker = request.get("machine") == worklog.machine
    force = bool(request.get("force"))
    if asker:  # update last, so this machine can report the others' results first
        deadline = time.monotonic() + UPDATE_WAIT
        while time.monotonic() < deadline:
            others = worklog.bot_machines() - {worklog.machine}
            if others <= set(worklog.state.updates[req]["results"]):
                break
            await asyncio.sleep(5)
    channel = client.get_channel(request.get("channel") or 0) if asker else None
    working = _busy_turns()
    if working and not force and await _needs_update():
        # Queue it: the agents stop at a safe point, then _drain_loop updates (#524).
        update_queue.queue(str(request.get("by") or ""), channel_id=request.get("channel"), req=req,
                           asker=asker)
        _start_drain()
        await worklog.report_update(
            req, True, f"queued: updates when no agent turn runs; still running: {', '.join(working)}")
        if channel is not None:
            await channel.send("**/update all results**\n" + _update_report(req))
        return
    try:
        outcome, lines, old, new = await _update_steps(force)
    except Exception as e:
        log.exception("/update all failed here")
        outcome, lines, old, new = "error", [f"❌ {e}"], "", ""
    await worklog.report_update(req, outcome != "error", _update_text(outcome, lines), old, new)
    if channel is not None:
        await channel.send("**/update all results**\n" + _update_report(req))
    if outcome == "restart":
        await _report_forced(update_queue.active(), old, new)
        if asker:
            UPDATE_MARKER.write_text(json.dumps({
                "channel_id": request.get("channel"), "old": old, "req": req,
            }))
        update_queue.mark_restarting()
        await asyncio.sleep(1)
        _restart_harness()


@tree.error
async def on_command_error(interaction: discord.Interaction, error: Exception) -> None:
    """Never leave a deferred interaction hanging at 'thinking...'."""
    log.exception("command failed: %s", getattr(interaction.command, "name", "?"))
    msg = f"❌ {str(error)[:500]}"
    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg)
        else:
            await interaction.response.send_message(msg)
    except discord.HTTPException:
        pass


def main() -> None:
    if not config.BOT_TOKEN:
        raise SystemExit("DISCORD_BOT_TOKEN is not set — copy .env.example to .env and fill it in")
    if not config.GUILD_ID or not config.CATEGORY_ID:
        raise SystemExit("DISCORD_GUILD_ID and DISCORD_CATEGORY_ID must be set in .env")
    global _RUNNING_HEAD
    try:
        _RUNNING_HEAD = subprocess.run(["git", "rev-parse", "HEAD"], cwd=config.BASE_DIR, capture_output=True,
                                       text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        _RUNNING_HEAD = ""
    log.warning("harness starting: pid %d (parent %d), commit %s, python %s",
                os.getpid(), os.getppid(), logfile._git_head(), sys.executable)
    # A plain `git pull` + restart (no /update) should still bring unit changes in.
    try:
        changed = service.sync()
        if changed:
            log.warning("systemd units updated: %s (env changes apply on next restart)", ", ".join(changed))
    except Exception:
        log.exception("systemd unit sync failed")
    try:
        client.run(config.BOT_TOKEN)
    except Exception:  # e.g. no network at the login after a boot: the service or run.ps1 starts the bot again
        log.exception("harness stopped by an error")
        raise


if __name__ == "__main__":
    main()
