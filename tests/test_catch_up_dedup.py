"""The catch-up after a reconnect does not give the agent a message again (#2404).

    .venv/bin/python -m unittest tests.test_catch_up_dedup
"""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import discord

from harness import delivered
from harness.pending import PendingTurns

CH = 42


class _Record(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.patches = [
            mock.patch.object(delivered, "PATH", Path(self.dir.name) / "delivered_messages.json"),
            mock.patch.object(delivered, "_cache", None),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.dir.cleanup()


class DeliveredTests(_Record):
    def test_add_seen_and_kept_across_restarts(self):
        delivered.add(CH, 1001)
        self.assertTrue(delivered.seen(CH, 1001))
        self.assertTrue(delivered.seen(CH, "1001"))
        self.assertFalse(delivered.seen(CH, 1002))
        self.assertFalse(delivered.seen(CH + 1, 1001))
        delivered._cache = None  # as after a restart: read the file again
        self.assertTrue(delivered.seen(CH, 1001))

    def test_keeps_the_newest(self):
        with mock.patch.object(delivered, "KEEP", 3):
            for mid in range(1, 6):
                delivered.add(CH, mid)
        self.assertFalse(delivered.seen(CH, 2))
        self.assertTrue(all(delivered.seen(CH, m) for m in (3, 4, 5)))

    def test_unreadable_file_starts_empty(self):
        delivered.PATH.write_text("{not json")
        self.assertFalse(delivered.seen(CH, 1))
        delivered.add(CH, 1)
        self.assertTrue(delivered.seen(CH, 1))


class PendingQueuedTests(unittest.TestCase):
    def test_queued(self):
        p = PendingTurns()
        self.assertFalse(p.queued(5))
        t = p.add(5, "hi")
        self.assertTrue(p.queued(5))
        t.deleted = True
        self.assertFalse(p.queued(5))
        p.add(6, "new", edit_of="old")  # an edit follow-up is not the message itself
        self.assertFalse(p.queued(6))


def _msg(mid: int, content: str):
    m = mock.MagicMock(spec=discord.Message)
    m.id = mid
    m.content = content
    m.type = discord.MessageType.default
    m.author.bot = False
    return m


class CatchUpTests(_Record):
    """The ci-remotesupportlivekit case: a long turn ran while the gateway reconnected twice."""

    def setUp(self):
        super().setUp()
        from harness import bot
        self.bot = bot
        self.pending = PendingTurns()
        self.inst = mock.MagicMock(stopped=False, last_message_id="100", channel_id=CH)
        self.inst.name = "agent"
        self.history = [_msg(101, "running turn"), _msg(102, "read in the turn"),
                        _msg(103, "steered, not read yet"), _msg(104, "new while offline")]
        channel = mock.MagicMock(spec=discord.TextChannel)
        channel.name = "chan"
        history = self.history

        def fake_history(**kwargs):
            async def gen():
                for m in history:
                    yield m
            return gen()
        channel.history = fake_history
        self.channel = channel

    def _run(self, catch_ups: int = 1, *, after_restart: bool = False) -> list[int]:
        bot = self.bot
        processed: list[int] = []

        async def fake_process(inst, message, turn=None, *, catch_up=False):
            processed.append(message.id)
            self.pending.add(message.id, message.content, channel_id=CH)  # queued while it waits
            await asyncio.sleep(0.01)

        control = mock.MagicMock()
        turn = {"control": control, "steered": {} if after_restart else {"s1": self.history[2]}}
        running = {} if after_restart else {CH: (101, "running turn")}

        async def go():
            with mock.patch.object(bot, "pending", self.pending), \
                 mock.patch.object(bot, "_process_user_message", fake_process), \
                 mock.patch.object(bot.client, "get_channel", return_value=self.channel), \
                 mock.patch.dict(bot._running_message, running, clear=True), \
                 mock.patch.dict(bot._active_turns, {CH: turn}):
                await asyncio.gather(*(bot._catch_up(self.inst) for _ in range(catch_ups)))
        asyncio.run(go())
        return processed

    def test_skips_the_running_read_and_steered_messages(self):
        delivered.add(CH, 102)  # the agent read it in the running turn
        self.assertEqual(self._run(), [104])

    def test_two_reconnects_queue_each_message_once(self):
        delivered.add(CH, 102)
        self.assertEqual(self._run(catch_ups=2), [104])

    def test_after_a_restart_only_the_record_counts(self):
        delivered.add(CH, 101)
        delivered.add(CH, 102)
        delivered._cache = None
        # 103 was sent into the turn but not read before the restart: it runs again, as before.
        self.assertEqual(self._run(after_restart=True), [103, 104])


class ProcessSkipTests(_Record):
    """A catch-up message that the agent got while it waited for the channel is not run."""

    def test_skip_at_turn_start(self):
        from harness import bot
        msg = _msg(201, "hello")
        msg.channel.id = CH
        msg.channel.send = mock.AsyncMock()
        delivered.add(CH, 201)
        inst = mock.MagicMock(stopped=False, channel_id=CH)
        inst.name = "agent"

        async def go():
            with mock.patch.object(bot, "pending", PendingTurns()), \
                 mock.patch.object(bot.config, "SEND_DELAY", 0), \
                 mock.patch.object(bot, "_run_turn_recovering", mock.AsyncMock()) as run:
                await bot._process_user_message(inst, msg, catch_up=True)
                return run
        run = asyncio.run(go())
        run.assert_not_called()
        msg.channel.send.assert_not_called()

    def test_turn_start_records_the_message(self):
        from harness import bot
        msg = _msg(202, "hello")
        msg.channel.id = CH
        msg.channel.send = mock.AsyncMock()
        inst = mock.MagicMock(stopped=False, channel_id=CH)
        inst.name = "agent"

        async def go():
            with mock.patch.object(bot, "pending", PendingTurns()), \
                 mock.patch.object(bot.config, "SEND_DELAY", 0), \
                 mock.patch.object(bot.store, "get", return_value=None), \
                 mock.patch.object(bot, "_run_turn_recovering", mock.AsyncMock()) as run:
                await bot._process_user_message(inst, msg)
                return run
        run = asyncio.run(go())
        run.assert_called_once()
        self.assertTrue(delivered.seen(CH, 202))


if __name__ == "__main__":
    unittest.main()
