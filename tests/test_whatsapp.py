"""WhatsApp pairing: reconnect after the QR window closes, QR fallback, reset.

No network: neonize's client is replaced by a fake. Never calls PairPhone for real.

    .venv/bin/python -m unittest tests.test_whatsapp
"""

import asyncio
import inspect
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from harness import bot, config, whatsapp


class FakeClient:
    instances: list["FakeClient"] = []

    def __init__(self, name, *, pair_error=None):
        self.name = name
        self.is_connected = False
        self.pair_calls = []
        self.stopped = False
        self.pair_error = pair_error
        self._qr = None
        self._stop_finalizer = mock.Mock()
        self.connect_task = None
        FakeClient.instances.append(self)

    def qr(self, f):
        self._qr = f

    def event(self, _cls):
        return lambda f: f

    async def connect(self):
        self.is_connected = True

        async def offer_qr():
            await self._qr(self, b"2@fresh-qr")

        self.connect_task = asyncio.get_running_loop().create_task(offer_qr())
        return self.connect_task

    async def stop(self):
        self.stopped = True
        self.is_connected = False

    async def PairPhone(self, phone, show_push_notification):
        if not self.is_connected:
            raise RuntimeError("websocket is not connected")
        self.pair_calls.append((phone, show_push_notification))
        return "ABCD-1234"


class BridgeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeClient.instances = []
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patches = [
            mock.patch.object(whatsapp, "NewAClient", FakeClient),
            mock.patch.object(config, "DATA_DIR", Path(self.tmp.name)),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.wa = whatsapp.WhatsAppBridge(mock.Mock(), mock.AsyncMock())

    async def _qr_timed_out(self):
        """State 160 s after start: a stored QR, but whatsmeow dropped the socket."""
        await self.wa.start()
        await asyncio.sleep(0)
        self.assertTrue(self.wa.latest_qr)
        self.wa.client.is_connected = False

    async def test_pair_code_reconnects_after_qr_timeout(self):
        await self._qr_timed_out()
        old = self.wa.client
        code = await self.wa.pair_code("+1 (555) 000-0000")
        self.assertEqual(code, "ABCD-1234")
        self.assertIsNot(self.wa.client, old)
        self.assertTrue(old.stopped)
        old._stop_finalizer.detach.assert_called_once()
        self.assertEqual(self.wa.client.pair_calls, [("15550000000", True)])

    async def test_pair_code_keeps_open_window(self):
        await self.wa.start()
        await asyncio.sleep(0)
        client = self.wa.client
        await self.wa.pair_code("15550000000")
        self.assertIs(self.wa.client, client)
        self.assertEqual(len(FakeClient.instances), 1)

    async def test_qr_png_is_fresh_after_reconnect(self):
        await self._qr_timed_out()
        self.wa.latest_qr = b"2@stale"
        self.assertTrue(await self.wa.ensure_pairing_window())
        self.assertEqual(self.wa.latest_qr, b"2@fresh-qr")
        self.assertTrue(self.wa.qr_png().startswith(b"\x89PNG"))

    async def test_no_reconnect_when_linked(self):
        await self.wa.start()
        self.wa.ready.set()
        self.assertFalse(await self.wa.ensure_pairing_window())
        self.assertEqual(len(FakeClient.instances), 1)

    async def test_reset_moves_db_to_backup(self):
        db = Path(self.tmp.name) / "whatsapp.db"
        db.write_bytes(b"old session")
        Path(f"{db}-wal").write_bytes(b"wal")
        await self.wa.start()
        backup = await self.wa.reset()
        self.assertFalse(db.exists())
        self.assertEqual(backup.read_bytes(), b"old session")
        self.assertTrue(Path(f"{backup}-wal").exists())
        self.assertTrue(backup.name.startswith("whatsapp.db.bak-"))
        self.assertGreaterEqual(len(FakeClient.instances), 2)
        self.assertTrue(self.wa.client.is_connected)


class NeonizeSignatureTest(unittest.TestCase):
    def test_pairphone_signature(self):
        from neonize.aioze.client import NewAClient

        self.assertTrue(inspect.iscoroutinefunction(NewAClient.PairPhone))
        params = inspect.signature(NewAClient.PairPhone).parameters
        self.assertIn("phone", params)
        self.assertIn("show_push_notification", params)
        self.assertTrue(hasattr(NewAClient, "is_connected"))


class FakeInteraction:
    def __init__(self, admin=True):
        self.user = SimpleNamespace(guild_permissions=SimpleNamespace(administrator=admin))
        self.channel_id = None
        self.sent = []
        self.response = SimpleNamespace(
            send_message=mock.AsyncMock(side_effect=self._send),
            defer=mock.AsyncMock(),
        )
        self.followup = SimpleNamespace(send=mock.AsyncMock(side_effect=self._send))

    async def _send(self, content=None, **kw):
        self.sent.append((content, kw))


class CommandTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.wa = mock.Mock()
        self.wa.linked = False
        self.wa.ensure_pairing_window = mock.AsyncMock(return_value=True)
        self.wa.qr_png = mock.Mock(return_value=b"\x89PNG fake")
        for p in [
            mock.patch.object(bot, "wa", self.wa),
            mock.patch.object(config, "WHATSAPP_ENABLED", True),
            mock.patch.object(config, "WHATSAPP_BOT_NUMBER", "15550000000"),
        ]:
            p.start()
            self.addCleanup(p.stop)

    async def run_cmd(self, inter, **kw):
        await bot.cmd_whatsapp.callback(inter, **kw)

    async def test_pair_failure_logs_and_attaches_qr(self):
        self.wa.pair_code = mock.AsyncMock(side_effect=RuntimeError("websocket is not connected"))
        inter = FakeInteraction()
        with self.assertLogs(bot.log, "ERROR") as logs:
            await self.run_cmd(inter)
        self.assertIn("websocket is not connected", "\n".join(logs.output))
        content, kw = inter.sent[-1]
        self.assertIn("pairing code failed: websocket is not connected", content)
        self.assertEqual(kw["file"].filename, "whatsapp-qr.png")

    async def test_qr_option_skips_bot_number(self):
        self.wa.pair_code = mock.AsyncMock()
        inter = FakeInteraction()
        await self.run_cmd(inter, qr=True)
        self.wa.pair_code.assert_not_called()
        self.wa.ensure_pairing_window.assert_awaited()
        self.assertEqual(inter.sent[-1][1]["file"].filename, "whatsapp-qr.png")

    async def test_reset_admin_only(self):
        self.wa.reset = mock.AsyncMock()
        inter = FakeInteraction(admin=False)
        await self.run_cmd(inter, reset=True)
        self.wa.reset.assert_not_called()
        self.assertIn("admins only", inter.sent[-1][0])

    async def test_reset(self):
        self.wa.reset = mock.AsyncMock(return_value=Path("whatsapp.db.bak-20261213-000000"))
        inter = FakeInteraction()
        await self.run_cmd(inter, reset=True)
        self.wa.reset.assert_awaited_once()
        self.assertIn("whatsapp.db.bak-20261213-000000", inter.sent[-1][0])


if __name__ == "__main__":
    unittest.main()
