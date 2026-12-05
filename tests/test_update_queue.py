"""Queued harness update: drain the agents, then update when it is safe (#524).

    .venv/bin/python -m unittest tests.test_update_queue
"""

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import discord

from harness import bot, config, update_queue
from harness.worklog_service import WorklogService


class FakeControl:
    def __init__(self):
        self.sent = []

    def send(self, text):
        self.sent.append(text)
        return len(self.sent)


def fake_turn(name, background=False):
    return {"instance": name, "control": FakeControl(), "live_input": True, "interrupted_by": None,
            "interrupt": asyncio.Event(), "steered": {}, "waiting_background": background}


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.channel = mock.MagicMock(spec=discord.TextChannel)
        self.channel.send = mock.AsyncMock()
        self.insts = {1: NS(name="alpha", channel_id=1, stopped=False),
                      2: NS(name="beta", channel_id=2, stopped=False)}
        self.restarts = []
        self.steps = mock.AsyncMock(return_value=("restart", ["⬇️", "🔄 restarting…"], "aaa", "bbb"))
        self.delivered = []

        async def deliver(worker, sender, text):
            self.delivered.append((worker, sender, text))

        for p in [
            mock.patch.object(update_queue, "PATH", self.tmp / "queue.json"),
            mock.patch.object(bot, "UPDATE_MARKER", self.tmp / "marker.json"),
            mock.patch.object(bot, "_active_turns", {}),
            mock.patch.object(bot, "_channel_locks", {}),
            mock.patch.object(bot, "_update_steps", self.steps),
            mock.patch.object(bot, "_restart_harness", lambda: self.restarts.append(1)),
            mock.patch.object(bot, "_worklog_deliver", deliver),
            mock.patch.object(bot, "worklog", None),
            mock.patch.object(bot.store, "get", lambda cid: self.insts.get(cid)),
            mock.patch.object(bot.client, "get_channel", lambda cid: self.channel if cid else None),
            mock.patch.object(config, "WORKLOG_CHANNEL_ECHO", False),
            mock.patch.object(config, "STEER_RUNNING_TURNS", True),
            mock.patch.object(bot.asyncio, "sleep", self.fast_sleep),
        ]:
            p.start()
            self.addCleanup(p.stop)

    _real_sleep = asyncio.sleep

    async def fast_sleep(self, delay):
        await Base._real_sleep(0)


class QueueRecordTests(Base):
    async def test_queue_hold_and_restart_phases(self):
        rec, new = update_queue.queue("human:me", channel_id=9)
        self.assertTrue(new)
        self.assertEqual(update_queue.draining()["channel_id"], 9)
        _, new = update_queue.queue("human:other", req=5, asker=True, channel_id=7)
        self.assertFalse(new)
        self.assertEqual(update_queue.load()["reqs"], {"5": {"asker": True, "channel": 7}})
        # Agent mail, offers and dispatches wait; a person and the harness's reminders do not.
        self.assertTrue(update_queue.holds("other@host"))
        self.assertTrue(update_queue.holds("harness:dispatch"))
        self.assertFalse(update_queue.holds("human:me"))
        self.assertFalse(update_queue.holds("harness"))
        update_queue.hold("a@h", "b@h", "hi")
        update_queue.hold("a@h", "b@h", "hi")  # once
        update_queue.mark_restarting()
        self.assertIsNone(update_queue.draining())
        self.assertTrue(update_queue.holds("b@h"))  # still held until the new process runs
        self.assertEqual(update_queue.take_held(), [("a@h", "b@h", "hi")])
        self.assertIsNone(update_queue.load())
        self.assertFalse(update_queue.holds("b@h"))

    async def test_status_line(self):
        self.assertEqual(update_queue.status_line(None), "")
        rec, _ = update_queue.queue("human:me")
        rec["waiting"] = ["alpha", "beta (subagents)"]
        line = update_queue.status_line(rec)
        self.assertTrue(line.startswith("update pending since "))
        self.assertTrue(line.endswith("waiting for: alpha, beta (subagents)"))


class CoordinatorTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_dispatch_and_no_offers_while_an_update_is_pending(self):
        svc = NS(_check_claims=mock.AsyncMock(), _dispatch_work=mock.AsyncMock(),
                 _offer_work=mock.AsyncMock(), hold_work=lambda: True)
        with mock.patch.object(config, "WORKLOG_DISPATCH", True), \
                mock.patch.object(config, "WORKLOG_OFFERS", True):
            await WorklogService._duty_once(svc)
            svc._check_claims.assert_awaited_once()  # reminders and releases go on
            svc._dispatch_work.assert_not_awaited()
            svc._offer_work.assert_not_awaited()
            svc.hold_work = lambda: False
            await WorklogService._duty_once(svc)
            svc._dispatch_work.assert_awaited_once()
            svc._offer_work.assert_awaited_once()


class DrainTests(Base):
    async def test_drain_prompt_goes_into_each_turn_once(self):
        update_queue.queue("human:me", channel_id=9)
        bot._active_turns[1] = fake_turn("alpha")
        bot._active_turns[2] = fake_turn("beta", background=True)
        self.assertFalse(await bot._drain_tick())
        self.assertFalse(await bot._drain_tick())
        for cid in (1, 2):
            self.assertEqual(bot._active_turns[cid]["control"].sent, [update_queue.DRAIN_PROMPT])
        self.channel.send.assert_not_awaited()  # turn input, not a channel post
        rec = update_queue.draining()
        self.assertEqual(rec["notified"], ["alpha", "beta"])
        self.assertEqual(rec["waiting"], ["alpha", "beta (subagents)"])
        self.steps.assert_not_awaited()

    async def test_waits_for_background_turns_then_updates_and_restarts(self):
        update_queue.queue("human:me", channel_id=9)
        update_queue.hold("alpha@h", "beta@h", "mail")
        bot._active_turns[2] = fake_turn("beta", background=True)
        self.assertFalse(await bot._drain_tick())
        self.steps.assert_not_awaited()
        del bot._active_turns[2]
        lock = asyncio.Lock()
        await lock.acquire()
        bot._channel_locks[1] = lock  # a queued turn counts too
        self.assertFalse(await bot._drain_tick())
        self.assertEqual(update_queue.draining()["waiting"], ["alpha (queued)"])
        lock.release()
        self.assertTrue(await bot._drain_tick())
        self.steps.assert_awaited_once_with(False)
        self.assertEqual(self.restarts, [1])
        self.assertEqual(update_queue.load()["phase"], "restarting")
        self.assertEqual(json.loads(bot.UPDATE_MARKER.read_text()), {"channel_id": 9, "old": "aaa"})
        self.assertIn("Queued update", self.channel.send.await_args.args[0])
        self.assertEqual(self.delivered, [])  # the new process delivers the held mail

    async def test_no_restart_needed_drops_the_queue_and_delivers_held_mail(self):
        update_queue.queue("human:me", channel_id=9)
        update_queue.hold("alpha@h", "beta@h", "mail")
        self.steps.return_value = ("current", ["✅ already up to date"], "aaa", "aaa")
        self.assertTrue(await bot._drain_tick())
        self.assertEqual(self.restarts, [])
        self.assertIsNone(update_queue.load())
        self.assertEqual(self.delivered, [("alpha@h", "beta@h", "mail")])

    async def test_max_wait_posts_one_notice_and_does_not_force(self):
        update_queue.queue("human:me", channel_id=9, now=time.time() - 61 * 60)
        bot._active_turns[1] = fake_turn("alpha")
        with mock.patch.object(config, "UPDATE_DRAIN_MAX_MIN", 60):
            self.assertFalse(await bot._drain_tick())
            self.assertFalse(await bot._drain_tick())
        self.assertEqual(self.channel.send.await_count, 1)
        text = self.channel.send.await_args.args[0]
        self.assertIn("These still run: alpha", text)
        self.assertIn("/update force:True", text)
        self.assertIn("/update cancel:True", text)
        self.steps.assert_not_awaited()
        self.assertEqual(self.restarts, [])

    async def test_drain_loop_runs_until_the_update(self):
        update_queue.queue("human:me", channel_id=9)
        await asyncio.wait_for(bot._drain_loop(), 5)
        self.assertEqual(self.restarts, [1])


class CommandTests(Base):
    def interaction(self):
        i = NS(user=NS(name="me"), channel_id=9,
               response=NS(send_message=mock.AsyncMock(), defer=mock.AsyncMock()),
               followup=NS(send=mock.AsyncMock()))
        return i

    async def test_busy_update_queues_instead_of_refusing(self):
        bot._active_turns[1] = fake_turn("alpha", background=True)
        i = self.interaction()
        with mock.patch.object(bot, "_upstream_ahead", mock.AsyncMock(return_value=3)), \
                mock.patch.object(bot, "_start_drain") as drain:
            await bot.cmd_update.callback(i)
        drain.assert_called_once()
        self.assertIn("Update queued (3 new commit(s))", i.followup.send.await_args.args[0])
        self.assertEqual(update_queue.draining()["channel_id"], 9)
        self.steps.assert_not_awaited()

    async def test_busy_update_with_nothing_to_pull_does_not_queue(self):
        bot._active_turns[1] = fake_turn("alpha")
        i = self.interaction()
        with mock.patch.object(bot, "_upstream_ahead", mock.AsyncMock(return_value=0)), \
                mock.patch.object(bot, "_run_cmd", mock.AsyncMock(return_value=(0, "abc"))):
            await bot.cmd_update.callback(i)
        self.assertIn("nothing to queue", i.followup.send.await_args.args[0])
        self.assertIsNone(update_queue.load())

    async def test_cancel_drops_the_update_and_delivers_held_mail(self):
        update_queue.queue("human:me", channel_id=9)
        update_queue.hold("alpha@h", "beta@h", "mail")
        i = self.interaction()
        await bot.cmd_update.callback(i, cancel=True)
        self.assertIsNone(update_queue.load())
        self.assertEqual(self.delivered, [("alpha@h", "beta@h", "mail")])
        self.assertIn("dropped", i.response.send_message.await_args.args[0])

    async def test_force_restarts_now_and_ends_the_queue(self):
        update_queue.queue("human:me", channel_id=9)
        bot._active_turns[1] = fake_turn("alpha")
        i = self.interaction()
        await bot.cmd_update.callback(i, force=True)
        self.steps.assert_awaited_once_with(True)
        self.assertEqual(self.restarts, [1])
        self.assertEqual(update_queue.load()["phase"], "restarting")


class StartupTests(Base):
    async def test_after_the_update_the_new_process_clears_the_record_and_delivers(self):
        update_queue.queue("human:me", channel_id=9)
        update_queue.hold("alpha@h", "beta@h", "mail")
        update_queue.mark_restarting()
        with mock.patch.object(bot, "_start_drain") as drain, \
                mock.patch.object(bot, "_deliver_held", mock.AsyncMock()) as held:
            bot._update_queue_startup()
            await Base._real_sleep(0)
            bot._update_queue_startup()  # a second start: nothing left to do, no loop
        drain.assert_not_called()
        held.assert_awaited_once()
        self.assertEqual(held.await_args.args[0], [("alpha@h", "beta@h", "mail")])
        self.assertIsNone(update_queue.load())

    async def test_a_crash_during_the_drain_drains_again(self):
        update_queue.queue("human:me", channel_id=9)
        with mock.patch.object(bot, "_start_drain") as drain:
            bot._update_queue_startup()
        drain.assert_called_once()
        self.assertIsNotNone(update_queue.draining())


REAL_DELIVER = bot._worklog_deliver


class DeliveryTests(Base):
    async def test_agent_mail_is_held_while_pending_and_a_person_still_gets_through(self):
        update_queue.queue("human:me", channel_id=9)
        inst = self.insts[1]
        turns = mock.AsyncMock()
        with mock.patch.object(bot, "_instance_for_worker", lambda w: inst), \
                mock.patch.object(bot, "on_message_simple", turns):
            await REAL_DELIVER("alpha@h", "beta@h", "agent mail")
            await REAL_DELIVER("alpha@h", "harness:dispatch", "Work item #4 (p1) is claimed for you: x")
            await REAL_DELIVER("alpha@h", "human:me", "a person's message")
            await Base._real_sleep(0)
        held = update_queue.load()["held"]
        self.assertEqual([h[1] for h in held], ["beta@h", "harness:dispatch"])
        turns.assert_awaited_once()  # only the person's message starts a turn
        self.assertIn("a person's message", turns.await_args.args[1])

    async def test_a_queued_worklog_turn_is_held_when_it_would_start(self):
        self.assertIsNone(bot._held_for_update("alpha@h", "beta@h", "x"))  # nothing pending
        update_queue.queue("human:me", channel_id=9)
        self.assertIsNone(bot._held_for_update("alpha@h", "human:me", "x"))
        self.assertEqual(bot._held_for_update("alpha@h", "beta@h", "x"), "held until the pending harness update")
        self.assertEqual(update_queue.load()["held"], [["alpha@h", "beta@h", "x"]])


if __name__ == "__main__":
    unittest.main()
