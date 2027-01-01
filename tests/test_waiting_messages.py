"""Messages that wait for a channel go into the turn that runs, and the catch-up marker follows them (#2956).

    .venv/bin/python -m unittest tests.test_waiting_messages
"""

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import discord

from harness import bot, config, delivered, limits, resume
from harness.instances import Instance, InstanceManager
from harness.pending import PendingTurns
from harness.providers.base import StreamEvent
from tests.test_discord_recovery import RecoveryChannel
from tests.test_fallback import ScriptedProvider

CH = 17


def snowflake(age: float, n: int = 0) -> int:
    """A Discord message id of `age` seconds ago."""
    return (int((time.time() - age) * 1000 - 1420070400000) << 22) + n


class LiveProvider(ScriptedProvider):
    """Each turn waits for its gate. Then it reads the messages sent into it, or ends without them."""

    supports_graceful_interrupt = True
    supports_live_input = True

    def __init__(self, *reads):
        super().__init__()
        self.reads = list(reads)  # per turn: does it read the live messages?
        self.turns_seen = []  # per turn: [prompt, live message, ...]
        self.gates = [asyncio.Event() for _ in reads]

    async def run_turn(self, workdir, prompt, session_id=None, model=None, control=None, env=None):
        n = len(self.turns_seen)
        seen = [prompt.removeprefix("[test brief]\n").lstrip()]
        self.turns_seen.append(seen)
        yield StreamEvent("session", session_id="s")
        await self.gates[n].wait()
        while self.reads[n] and control.held:
            for sent_id, text in control.take_held():
                seen.append(text)
                control.unread.discard(sent_id)
                yield StreamEvent("delivered", text=sent_id)
        yield StreamEvent("text", text="reply")
        yield StreamEvent("done", text="reply", session_id="s")


class WaitingBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for patch in (
            mock.patch.object(bot, "store", InstanceManager(root / "instances.json")),
            mock.patch.object(bot, "pending", PendingTurns()),
            mock.patch.object(bot, "_global_semaphore", asyncio.Semaphore(1)),
            mock.patch.object(delivered, "PATH", root / "delivered.json"),
            mock.patch.object(delivered, "_cache", None),
            mock.patch.object(limits, "PATH", root / "usage_limit.json"),
            mock.patch.object(resume, "PATH", root / "interrupted_turns.json"),
            mock.patch.object(config, "AUTO_FALLBACK", False),
            mock.patch.object(config, "PUBLIC_BASE_URL", None),
            mock.patch.object(config, "SEND_DELAY", 0),
            mock.patch.object(bot, "worklog", None),
            mock.patch.object(bot, "wa", None),
            mock.patch.object(bot, "_harness_brief", return_value="[test brief]\n"),
            mock.patch.object(bot, "_listening_ports", return_value=set()),
            *(mock.patch.dict(d, {}, clear=True) for d in (
                bot._active_turns, bot._turn_ended, bot._running_message, bot._disregard_notes,
                bot._resume_counts, bot._channel_locks, bot._person_mail, bot._waiting)),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.inst = Instance(channel_id=CH, name="agent", provider="claude", workdir=str(root),
                             last_message_id="100")
        bot.store.put(self.inst)
        self.channel = RecoveryChannel(CH)

    def provider(self, *reads):
        provider = LiveProvider(*reads)
        patch = mock.patch.object(bot, "get_provider", return_value=provider)
        patch.start()
        self.addCleanup(patch.stop)
        return provider

    def msg(self, mid, content):
        m = mock.MagicMock(spec=discord.Message)
        m.id, m.content, m.channel = mid, content, self.channel
        m.type = discord.MessageType.default
        m.author.bot = False
        m.author.display_name = "jo"
        m.add_reaction = mock.AsyncMock()
        return m

    async def until(self, check):
        for _ in range(500):
            if check():
                return
            await asyncio.sleep(0.005)
        self.fail("timeout")

    async def started(self, provider, n=1):
        await self.until(lambda: len(provider.turns_seen) >= n)

    async def finish(self, *tasks):
        await asyncio.wait_for(asyncio.gather(*tasks), 5)
        await self.until(lambda: not bot._channel_lock(CH).locked() and not bot._active_turns)
        await asyncio.sleep(0.02)
        self.assertFalse(bot._channel_lock(CH).locked())
        self.assertFalse(bot._waiting.get(CH))
        self.assertEqual(bot._global_semaphore._value, 1)
        self.assertFalse(bot.pending._turns)

    def simple(self, text, **kwargs):
        return asyncio.ensure_future(bot.on_message_simple(
            self.channel, text, automated=True, anchor=bot._QuietAnchor(self.channel, text), **kwargs))

    def process(self, message):
        return asyncio.ensure_future(bot._process_user_message(self.inst, message))


class MarkerTests(WaitingBase):
    async def test_a_delivered_steered_message_moves_the_marker_during_the_turn(self):
        provider = self.provider(True)
        turn = self.simple("worklog prompt")
        await self.started(provider)
        self.assertTrue(bot._steer(self.inst, self.msg(300, "hi")))
        self.assertEqual(self.inst.last_message_id, "100")  # not read yet
        provider.gates[0].set()
        await self.finish(turn)
        self.assertEqual(self.inst.last_message_id, "300")

    async def test_an_old_message_does_not_move_the_marker_back(self):
        self.inst.last_message_id = "500"
        provider = self.provider(True)
        provider.gates[0].set()
        await self.finish(self.process(self.msg(200, "old")))
        self.assertEqual(self.inst.last_message_id, "500")

    async def test_the_marker_does_not_pass_an_older_message_that_waits(self):
        waiting = bot.pending.add(200, "waits", channel_id=CH)
        bot._move_marker(self.inst, 300)
        self.assertEqual(self.inst.last_message_id, "100")
        bot.pending.finish(waiting)
        bot._active_turns[CH] = {"steered": {"a": self.msg(250, "unread")}}
        bot._move_marker(self.inst, 300)
        self.assertEqual(self.inst.last_message_id, "100")
        bot._active_turns.clear()
        bot._move_marker(self.inst, 300)
        self.assertEqual(self.inst.last_message_id, "300")


class CatchUpTests(WaitingBase):
    async def catch_up(self, *history):
        channel = mock.MagicMock(spec=discord.TextChannel)
        channel.name = "chan"

        async def gen(**kwargs):
            self.assertIsNone(kwargs["limit"])  # the default (100) would hide the newest messages
            for m in history:
                yield m
        channel.history = gen
        with mock.patch.object(bot.client, "get_channel", return_value=channel):
            await bot._catch_up(self.inst)

    async def test_old_messages_before_the_newest_delivered_one_are_skipped_and_logged(self):
        provider = self.provider(True)
        provider.gates[0].set()
        day = 24 * 3600
        delivered.add(CH, snowflake(3600))
        old, recent = self.msg(snowflake(5 * day), "old"), self.msg(snowflake(7200), "recent")
        with self.assertLogs("discord_agent", "INFO") as logs:
            await self.finish(asyncio.ensure_future(self.catch_up(old, recent)))
        self.assertEqual(provider.turns_seen, [["recent"]])
        self.assertEqual(sum(f"message {old.id} is older than 24 h" in line for line in logs.output), 1)

    async def test_after_a_long_downtime_all_missed_messages_arrive_in_one_turn(self):
        provider = self.provider(True)
        day = 24 * 3600
        delivered.add(CH, snowflake(6 * day))
        missed = [self.msg(snowflake((5 - n) * day), f"missed {n}") for n in range(3)]
        task = asyncio.ensure_future(self.catch_up(*missed))
        await self.started(provider)
        provider.gates[0].set()
        await self.finish(task)
        self.assertEqual(provider.turns_seen, [["missed 0", "missed 1", "missed 2"]])
        self.assertEqual(self.inst.last_message_id, str(missed[-1].id))

    async def test_a_catch_up_message_goes_into_the_running_turn(self):
        provider = self.provider(True)
        turn = self.simple("resume")
        await self.started(provider)
        await asyncio.wait_for(self.catch_up(self.msg(snowflake(60), "missed")), 1)  # it does not wait for the turn
        provider.gates[0].set()
        await self.finish(turn)
        self.assertEqual(provider.turns_seen, [["resume", "missed"]])


class WaitingTests(WaitingBase):
    async def queue_behind_the_lock(self, *starts):
        """Start each message while the channel is busy between turns, so that all of them wait."""
        lock = bot._channel_lock(CH)
        await lock.acquire()
        tasks = [start() for start in starts]
        await asyncio.sleep(0.02)
        return lock, tasks

    async def test_waiting_messages_go_into_the_next_turn_persons_first(self):
        provider = self.provider(True)
        lock, tasks = await self.queue_behind_the_lock(
            lambda: self.simple("first"), lambda: self.simple("prompt"),
            lambda: self.process(self.msg(201, "one")), lambda: self.process(self.msg(202, "two")))
        lock.release()
        await self.started(provider)
        await asyncio.wait_for(asyncio.gather(*tasks[1:]), 1)  # they do not wait for the end of the turn
        provider.gates[0].set()
        await self.finish(*tasks)
        self.assertEqual(provider.turns_seen, [["first", "one", "two", "prompt"]])

    async def test_an_edit_and_a_delete_work_before_and_after_the_hand_over(self):
        provider = self.provider(True)
        a, b, c = (self.msg(n, f"text {n}") for n in (201, 202, 203))
        lock, tasks = await self.queue_behind_the_lock(
            lambda: self.simple("first"), *(lambda m=m: self.process(m) for m in (a, b, c)))
        self.assertEqual(bot.pending.edit(201, "edited 201")[0], "updated")
        bot._drop_deleted(CH, [202])
        lock.release()
        await self.started(provider)
        await asyncio.wait_for(asyncio.gather(*tasks[1:]), 1)
        # Now in the turn, not read yet.
        self.assertTrue(await bot._edit_steered(self.inst, 201, "edited twice", a))
        bot._drop_deleted(CH, [203])
        provider.gates[0].set()
        await self.finish(*tasks)
        self.assertEqual(provider.turns_seen, [["first", "edited twice"]])
        self.assertEqual(bot.pending.edit(201, "edited twice")[0], "ignored")  # the newest text is remembered

    async def test_an_obsolete_prompt_is_not_handed_over(self):
        provider = self.provider(True)
        lock, tasks = await self.queue_behind_the_lock(
            lambda: self.simple("first"), lambda: self.simple("stale", skip_if=lambda: "done meanwhile"))
        lock.release()
        provider.gates[0].set()
        await self.finish(*tasks)
        self.assertEqual([t.result() for t in tasks], [True, False])
        self.assertEqual(provider.turns_seen, [["first"]])

    async def test_a_provider_without_live_input_gets_each_message_as_a_turn(self):
        provider = self.provider(False, False)
        provider.supports_live_input = False
        for gate in provider.gates:
            gate.set()
        await self.finish(self.simple("first"), self.process(self.msg(201, "second")))
        self.assertEqual(provider.turns_seen, [["first"], ["second"]])

    async def test_a_cancelled_or_given_waiter_never_keeps_the_lock(self):
        lock, (task,) = await self.queue_behind_the_lock(lambda: self.simple("x"))
        task.cancel()
        lock.release()  # at the same moment
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.01)
        self.assertFalse(lock.locked())

        lock, (task,) = await self.queue_behind_the_lock(lambda: self.simple("x"))
        bot._waiting[CH][0].given.set_result(None)
        lock.release()
        await asyncio.wait_for(task, 1)
        await asyncio.sleep(0.01)
        self.assertFalse(lock.locked())
        self.assertFalse(bot._waiting[CH])


class UnreadTurnTests(WaitingBase):
    async def play(self, *send, interrupt=False):
        """A turn that reads none of the messages `send`, then a turn that reads all. Returns the second."""
        provider = self.provider(False, True)
        turn = self.simple("start")
        await self.started(provider)
        for message in send:
            self.assertTrue(bot._steer(self.inst, message))
        self.turn = bot._active_turns[CH]
        if interrupt:
            self.turn["interrupt"].set()
            await self.finish(turn)
            return provider.turns_seen[1:]
        provider.gates[0].set()
        await self.started(provider, 2)
        await asyncio.sleep(0.02)
        provider.gates[1].set()
        await self.finish(turn)
        self.assertEqual(len(provider.turns_seen), 2)
        return provider.turns_seen[1]

    def quiet(self, text):
        return bot._QuietAnchor(self.channel, text)

    async def test_all_unread_messages_share_the_next_turn(self):
        mail = self.quiet("mail of a person")
        bot._person_mail[mail.id] = ("human:jo", None)
        seen = await self.play(self.quiet("p1"), self.msg(201, "one"), self.quiet("p2"), mail, self.msg(202, "two"))
        self.assertEqual(seen[:3], ["one", "mail of a person", "two"])
        self.assertEqual(len(seen), 4)  # the automated prompts are one message
        self.assertTrue(seen[3].startswith("[2 worklog prompts"))
        self.assertLess(seen[3].index("p1"), seen[3].index("p2"))
        self.assertEqual(self.inst.last_message_id, "202")

    async def test_only_prompts_become_one_turn(self):
        seen = await self.play(self.quiet("p1"), self.quiet("p2"), self.quiet("p3"))
        self.assertEqual(len(seen), 1)
        self.assertTrue(all(p in seen[0] for p in ("p1", "p2", "p3")))

    async def test_one_prompt_keeps_its_text_and_stale_ones_are_dropped(self):
        with mock.patch.object(bot, "_idlemon_stale", side_effect=lambda t: "gone" if t == "stale" else None):
            self.assertEqual(await self.play(self.quiet("stale"), self.quiet("p1")), ["p1"])

    async def test_an_unread_message_with_an_unread_correction_comes_once(self):
        message = self.msg(201, "helo")

        async def edit():
            self.turn = bot._active_turns[CH]
            self.turn["control"].take_held()  # handed over, but not read
            await bot._edit_steered(self.inst, 201, "hello", message)
        provider = self.provider(False, True)
        turn = self.simple("start")
        await self.started(provider)
        bot._steer(self.inst, message)
        await edit()
        provider.gates[0].set()
        await self.started(provider, 2)
        provider.gates[1].set()
        await self.finish(turn)
        self.assertEqual(provider.turns_seen[1:], [["hello"]])

    async def test_an_interrupt_still_drops_them(self):
        self.assertEqual(await self.play(self.quiet("p1"), self.msg(201, "one"), interrupt=True), [])


if __name__ == "__main__":
    unittest.main()
