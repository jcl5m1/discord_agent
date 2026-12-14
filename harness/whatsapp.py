"""WhatsApp bridge: one group chat per agent instance, mirrored with Discord.

The harness logs in as a linked device of a dedicated WhatsApp account (the
"bot number") via neonize/whatsmeow, creates a group "<name>-bot" per instance
with the owner (WHATSAPP_OWNER) in it, and relays traffic both ways:

- messages the owner sends in a group become turns for that instance, and are
  echoed into the Discord channel;
- messages typed in Discord, and every agent reply, are echoed into the group.

Pairing state lives in data/whatsapp.db; link once with /whatsapp in Discord.

One more group, the hub ("Agents hub", harness/whatsapp_hub.py), reaches the
agents on every machine through the worklog; its JID is in data/whatsapp_hub.json.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path
from typing import Awaitable, Callable

import segno
from neonize.aioze.client import NewAClient
from neonize.aioze.events import ConnectedEv, DisconnectedEv, LoggedOutEv, MessageEv, PairStatusEv
from neonize.utils import ChatPresence, ChatPresenceMedia, extract_text
from neonize.utils.jid import build_jid

from . import config, whatsapp_hub
from .instances import Instance, InstanceManager

log = logging.getLogger(__name__)

GROUP_SERVER = "g.us"
# Pause between group creations so a burst at startup doesn't look like spam.
GROUP_CREATE_GAP = 5.0

# (instance, text, sender display name) -> handled by the bot
MessageHandler = Callable[[Instance, str, str], Awaitable[None]]
# hub message text -> the hub's reply (whatsapp_hub.handle with the worklog)
HubHandler = Callable[[str], Awaitable[str]]


def group_name(inst: Instance) -> str:
    return f"{inst.name}-bot"


def to_whatsapp_markdown(text: str) -> str:
    """Adapt Discord markdown: **bold** -> *bold*, <url> -> url, ~~x~~ -> ~x~, # x -> *x*."""
    text = re.sub(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", r"**\1**", text, flags=re.MULTILINE)
    text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text, flags=re.DOTALL)
    text = re.sub(r"~~(.+?)~~", r"~\1~", text, flags=re.DOTALL)
    return re.sub(r"<(https?://[^>\s]+)>", r"\1", text)


class WhatsAppBridge:
    def __init__(self, store: InstanceManager, on_message: MessageHandler):
        self.store = store
        self.on_message = on_message
        self.db_path = config.DATA_DIR / "whatsapp.db"
        self.ready = asyncio.Event()  # connected and logged in
        self.latest_qr: bytes | None = None
        self._qr_event = asyncio.Event()  # set when a QR code arrives
        self._seen: set[str] = set()  # message ids, guards against redelivery
        self._group_lock = asyncio.Lock()
        self._restart_lock = asyncio.Lock()
        self._owner_lids: set[str] = set()  # LIDs resolved to the owner's number
        # Per-group send locks; asyncio locks are FIFO, so mirrored messages
        # land in the order they were queued even though sends are async tasks.
        self._send_locks: dict[str, asyncio.Lock] = {}
        self.hub_jid: str | None = whatsapp_hub.load_jid(config.DATA_DIR)
        self.on_hub: HubHandler | None = None  # set by the bot once the worklog runs
        self.client = self._new_client()

    def _new_client(self) -> NewAClient:
        client = NewAClient(str(self.db_path))
        client.qr(self._on_qr)
        client.event(ConnectedEv)(self._on_connected)
        client.event(PairStatusEv)(self._on_pair_status)
        client.event(LoggedOutEv)(self._on_logged_out)
        client.event(DisconnectedEv)(self._on_disconnected)
        client.event(MessageEv)(self._on_message_event)
        return client

    # --- lifecycle ---

    async def start(self) -> None:
        await self.client.connect()
        log.info("whatsapp: connecting (owner %s)", config.WHATSAPP_OWNER)

    @property
    def linked(self) -> bool:
        return self.ready.is_set()

    def qr_png(self) -> bytes | None:
        """Current pairing QR as a PNG, or None if paired / not offered yet."""
        if self.linked or not self.latest_qr:
            return None
        import io

        buf = io.BytesIO()
        segno.make_qr(self.latest_qr).save(buf, kind="png", scale=10, border=4)
        return buf.getvalue()

    def _qr_window_open(self) -> bool:
        """True if the socket is up and offering QR codes.

        whatsmeow offers QR codes for about 160 s ("Ran out of QR codes ...
        disconnecting client"), then drops the socket. After that PairPhone
        fails and the stored QR is dead until the bridge reconnects.
        """
        try:
            return bool(self.latest_qr) and self.client.is_connected
        except Exception:
            return False

    async def ensure_pairing_window(self, timeout: float = 20.0) -> bool:
        """Reconnect if the QR window has closed; True once a fresh QR is offered."""
        if self.linked:
            return False
        if self._qr_window_open():
            return True
        try:
            connected = self.client.is_connected
        except Exception:
            connected = False
        log.info("whatsapp: pairing window closed (connected=%s, qr=%s); reconnecting",
                 connected, bool(self.latest_qr))
        await self.restart()
        try:
            await asyncio.wait_for(self._qr_event.wait(), timeout)
        except asyncio.TimeoutError:
            log.warning("whatsapp: no QR code %.0f s after reconnect", timeout)
            return False
        log.info("whatsapp: reconnected, QR window open")
        return True

    async def restart(self) -> None:
        """Stop the client and connect a new one on the same database."""
        async with self._restart_lock:
            old = self.client
            log.info("whatsapp: restarting the bridge")
            try:
                await old.stop()
            except Exception:
                log.exception("whatsapp: stop failed (continuing)")
            # The old client's finalizer calls Go Stop(uuid) on GC. The new
            # client has the same uuid (the db path), so detach it.
            finalizer = getattr(old, "_stop_finalizer", None)
            if finalizer is not None:
                finalizer.detach()
            task = getattr(old, "connect_task", None)
            if isinstance(task, asyncio.Task) and not task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(task), 5)
                except Exception:  # timeout, or the old connect ended in error
                    pass
            self.ready.clear()
            self.latest_qr = None
            self._qr_event.clear()
            self.client = self._new_client()
            await self.client.connect()

    async def reset(self) -> Path:
        """Move the session db to a timestamped backup and pair from scratch."""
        async with self._restart_lock:
            try:
                await self.client.stop()
            except Exception:
                log.exception("whatsapp: stop failed (continuing)")
            finalizer = getattr(self.client, "_stop_finalizer", None)
            if finalizer is not None:
                finalizer.detach()
            stamp = time.strftime("%Y%m%d-%H%M%S")
            backup = self.db_path.with_name(f"{self.db_path.name}.bak-{stamp}")
            for suffix in ("", "-wal", "-shm", "-journal"):
                src = Path(f"{self.db_path}{suffix}")
                if src.exists():
                    src.rename(f"{backup}{suffix}")
            log.warning("whatsapp: session db moved to %s", backup.name)
        await self.restart()
        return backup

    async def pair_code(self, phone: str) -> str:
        """Pairing code for 'Link with phone number' on the bot phone.

        PairPhone works only while the QR window is open, so reopen it first.
        """
        await self.ensure_pairing_window()
        return await self.client.PairPhone(re.sub(r"\D", "", phone), show_push_notification=True)

    async def _on_qr(self, _client: NewAClient, data: bytes) -> None:
        if self.latest_qr is None:  # QR codes rotate every ~20s; say it once
            log.info("whatsapp: not linked — run /whatsapp in Discord to pair")
        self.latest_qr = data
        self._qr_event.set()

    async def _on_pair_status(self, _client: NewAClient, ev: PairStatusEv) -> None:
        log.info("whatsapp: pair status %s %s", ev.Status, ev.Error or "")

    async def _on_connected(self, _client: NewAClient, _ev: ConnectedEv) -> None:
        self.latest_qr = None
        self.ready.set()
        log.info("whatsapp: connected")
        await self.ensure_all_groups()

    async def _on_disconnected(self, _client: NewAClient, _ev: DisconnectedEv) -> None:
        # Also fires when whatsmeow runs out of QR codes (~160 s unpaired) and
        # drops the socket; it does not reconnect then. /whatsapp reconnects.
        log.warning("whatsapp: disconnected (linked=%s); /whatsapp reconnects", self.linked)

    async def _on_logged_out(self, _client: NewAClient, ev: LoggedOutEv) -> None:
        self.ready.clear()
        log.warning("whatsapp: logged out (reason %s) — re-pair with /whatsapp", ev.Reason)

    # --- groups ---

    async def ensure_all_groups(self) -> None:
        if await self.ensure_hub():
            await asyncio.sleep(GROUP_CREATE_GAP)
        for inst in self.store.all():
            if not inst.stopped and not inst.wa_group:
                if await self.ensure_group(inst):
                    await asyncio.sleep(GROUP_CREATE_GAP)

    async def ensure_group(self, inst: Instance) -> bool:
        """Create the instance's group (with the owner in it) if it has none.

        Returns True if a group was created.
        """
        if not self.linked or inst.wa_group:
            return False
        async with self._group_lock:
            if inst.wa_group:
                return False
            owner = self._owner_jid()
            try:
                info = await self.client.create_group(group_name(inst), [owner])
            except Exception:
                log.exception("whatsapp: could not create group for %s", inst.name)
                return False
            inst.wa_group = info.JID.User
            self.store.put(inst)
            log.info("whatsapp: created group %r (%s)", group_name(inst), inst.wa_group)
            await self._invite_if_missing(info, owner, group_name(inst), "to chat with that agent")
            return True

    def _owner_jid(self):
        return build_jid(re.sub(r"\D", "", config.WHATSAPP_OWNER))

    async def _invite_if_missing(self, info, owner, name: str, why: str) -> None:
        """The owner's privacy settings may block direct adds; fall back to an invite."""
        if any(p.PhoneNumber.User == owner.User or p.JID.User == owner.User
               for p in info.Participants if not p.Error):
            return
        try:
            link = await self.client.get_group_invite_link(build_jid(info.JID.User, GROUP_SERVER))
            await self.client.send_message(owner, f"Join *{name}* {why}: {link}")
            log.info("whatsapp: owner not added directly; sent invite for %s", name)
        except Exception:
            log.exception("whatsapp: could not send invite for %s", name)

    async def ensure_hub(self) -> bool:
        """Create the hub group (with the owner in it) if there is none; post the help text first.

        Returns True if the hub was created.
        """
        if not self.linked or self.hub_jid:
            return False
        async with self._group_lock:
            if self.hub_jid:
                return False
            owner = self._owner_jid()
            try:
                info = await self.client.create_group(whatsapp_hub.HUB_NAME, [owner])
            except Exception:
                log.exception("whatsapp: could not create the hub group")
                return False
            self.hub_jid = info.JID.User
            whatsapp_hub.save_jid(config.DATA_DIR, self.hub_jid)
            log.info("whatsapp: created hub group %r (%s)", whatsapp_hub.HUB_NAME, self.hub_jid)
            await self._invite_if_missing(info, owner, whatsapp_hub.HUB_NAME, "to reach agents on all machines")
        await self.send_hub(whatsapp_hub.HELP_TEXT)
        return True

    async def hub_invite_link(self) -> str | None:
        if not self.linked or not self.hub_jid:
            return None
        try:
            return await self.client.get_group_invite_link(build_jid(self.hub_jid, GROUP_SERVER))
        except Exception:
            log.exception("whatsapp: could not get the hub invite link")
            return None

    async def leave_group(self, inst: Instance) -> None:
        if not self.linked or not inst.wa_group:
            return
        try:
            await self.client.leave_group(self._jid(inst))
        except Exception:
            log.exception("whatsapp: could not leave group for %s", inst.name)

    # --- outbound ---

    def _jid(self, inst: Instance):
        return build_jid(inst.wa_group, GROUP_SERVER)

    def _send_lock(self, inst: Instance) -> asyncio.Lock:
        return self._send_locks.setdefault(inst.wa_group, asyncio.Lock())

    async def send_text(self, inst: Instance, text: str) -> None:
        if not self.linked or not inst.wa_group or not text.strip():
            return
        try:
            async with self._send_lock(inst):
                await self.client.send_message(self._jid(inst), to_whatsapp_markdown(text))
        except Exception:
            log.exception("whatsapp: send failed for %s", inst.name)

    async def send_hub(self, text: str) -> None:
        """Post in the hub group."""
        if not self.linked or not self.hub_jid or not text.strip():
            return
        try:
            async with self._send_locks.setdefault(self.hub_jid, asyncio.Lock()):
                await self.client.send_message(build_jid(self.hub_jid, GROUP_SERVER), to_whatsapp_markdown(text))
        except Exception:
            log.exception("whatsapp: send to the hub failed")

    async def send_image(self, inst: Instance, png: bytes, caption: str) -> None:
        if not self.linked or not inst.wa_group:
            return
        try:
            async with self._send_lock(inst):
                await self.client.send_image(
                    self._jid(inst), png, caption=to_whatsapp_markdown(caption)
                )
        except Exception:
            log.exception("whatsapp: image send failed for %s", inst.name)

    async def send_document(self, inst: Instance, data: bytes, filename: str, mimetype: str) -> None:
        if not self.linked or not inst.wa_group:
            return
        try:
            async with self._send_lock(inst):
                await self.client.send_document(
                    self._jid(inst), data, filename=filename, title=filename, mimetype=mimetype
                )
        except Exception:
            log.exception("whatsapp: document send failed for %s", inst.name)

    async def typing(self, inst: Instance, on: bool = True) -> None:
        if not self.linked or not inst.wa_group:
            return
        state = ChatPresence.CHAT_PRESENCE_COMPOSING if on else ChatPresence.CHAT_PRESENCE_PAUSED
        try:
            await self.client.send_chat_presence(
                self._jid(inst), state, ChatPresenceMedia.CHAT_PRESENCE_MEDIA_TEXT
            )
        except Exception:
            log.debug("whatsapp: presence failed for %s", inst.name, exc_info=True)

    # --- inbound ---

    async def _is_owner(self, src) -> bool:
        owner = re.sub(r"\D", "", config.WHATSAPP_OWNER)
        if owner in (src.Sender.User, src.SenderAlt.User):
            return True
        if src.Sender.Server != "lid":
            return False
        if src.Sender.User in self._owner_lids:
            return True
        try:
            pn = await self.client.get_pn_from_lid(src.Sender)
        except Exception:
            log.debug("whatsapp: LID lookup failed for %s", src.Sender.User, exc_info=True)
            return False
        if pn.User == owner:
            self._owner_lids.add(src.Sender.User)
            return True
        return False

    async def _on_message_event(self, _client: NewAClient, ev: MessageEv) -> None:
        src = ev.Info.MessageSource
        # Our own sends (including mirrored Discord traffic) come back as IsFromMe.
        if src.IsFromMe or not src.IsGroup or ev.Info.ID in self._seen:
            return
        if self.hub_jid and src.Chat.User == self.hub_jid:
            await self._on_hub_event(ev)
            return
        inst = next((i for i in self.store.all() if i.wa_group == src.Chat.User), None)
        if inst is None:
            return
        if not await self._is_owner(src):
            # Agents run with full tool access, so only the owner may drive them.
            log.warning("[%s] ignoring whatsapp message from non-owner %s", inst.name, src.Sender.User)
            return
        text = extract_text(ev.Message).strip()
        if not text:
            await self.send_text(inst, "⚠️ only text messages are forwarded to the agent")
            return
        self._seen.add(ev.Info.ID)
        sender = ev.Info.Pushname or "WhatsApp"
        log.info("[%s] whatsapp message from %s: %.160s", inst.name, sender, text)
        # Handle off the event callback so a long turn doesn't stall other events.
        asyncio.get_running_loop().create_task(self.on_message(inst, text, sender))

    async def _on_hub_event(self, ev: MessageEv) -> None:
        src = ev.Info.MessageSource
        if not await self._is_owner(src):
            # Hub commands send work to agents with full tool access: the owner only.
            log.warning("[hub] ignoring whatsapp message from non-owner %s", src.Sender.User)
            return
        self._seen.add(ev.Info.ID)
        text = extract_text(ev.Message).strip()
        if not text:
            await self.send_hub("⚠️ only text works here. Send *help* for the commands.")
            return
        log.info("[hub] whatsapp message: %.160s", text)
        asyncio.get_running_loop().create_task(self._hub_turn(text))

    async def _hub_turn(self, text: str) -> None:
        if self.on_hub is None:
            await self.send_hub("⏳ the worklog is not ready yet; try again in a minute.")
            return
        try:
            reply = await self.on_hub(text)
        except Exception:
            log.exception("[hub] command failed: %.160s", text)
            reply = "❌ harness error (see logs)"
        await self.send_hub(reply)

    async def forward_to_hub(self, sender: str, text: str, task: int | None = None) -> None:
        """An agent's `wl send whatsapp-hub` message, into the hub group."""
        if not self.hub_jid:
            log.warning("[hub] message from %s for the hub, but there is no hub group", sender)
            return
        await self.send_hub(whatsapp_hub.forward_text(sender, text, task))
