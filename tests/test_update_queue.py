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

    def send(self, text, person=False):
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
        self.assertEqual([h[:3] for h in update_queue.take_held()], [("a@h", "b@h", "hi")])
        self.assertIsNone(update_queue.load())
        self.assertFalse(update_queue.holds("b@h"))

    async def test_held_messages_are_labelled_and_stale_assignments_dropped(self):
        # Agent-stall fix (12-07): 82 messages came hours late as if new; "is yours" for done items.
        now = 1_800_000_000.0
        held = [
            ("main@h", "compute@h", "(re #687) Work item #687 is yours: Web issue report.", now - 5 * 3600),
            ("main@h", "compute@h", "(re #700) Work item #700 is yours: Web issue report.", now - 5 * 3600),
            ("w3@h", "harness:dispatch", "(re #701) Work item #701 is yours.", now - 3600),
            ("main@h", "compute@h", "URGENT prod down", now - 4 * 3600),
            ("main@h", "harness", update_queue.DRAIN_PROMPT, now - 60),
            ("main@h", "compute@h", "fresh", now - 60),
            ("main@h", "compute@h", "old record without a time"),
        ]
        states = {687: ("done", "compute@h"), 700: ("claimed", "main@h/sub-1"), 701: ("claimed", "other@h")}
        out = update_queue.prepare_held(held, states.get, now)
        texts = [t for _, _, t in out]
        self.assertEqual(len(out), 4)
        self.assertTrue(texts[0].startswith("[Held by a harness update: sent "))
        self.assertIn("5.0 h later", texts[0])
        self.assertIn("(wl show 700)", texts[0])
        self.assertIn("#700 is yours", texts[0])
        self.assertIn("URGENT prod down", texts[1])
        self.assertIn("4.0 h later", texts[1])
        self.assertEqual(texts[2:], ["fresh", "old record without a time"])

    async def test_status_line(self):
        self.assertEqual(update_queue.status_line(None), "")
        rec, _ = update_queue.queue("human:me")
        rec["waiting"] = ["alpha", "beta (subagents)"]
        line = update_queue.status_line(rec)
        self.assertTrue(line.startswith("update pending since "))
        self.assertTrue(line.endswith("waiting for: alpha, beta (subagents)"))


class CoordinatorTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_dispatch_and_no_offers_while_an_update_is_pending(self):
        svc = NS(coordinated=lambda: False,  # no worklog coordinator covers this machine (#1811)
                 _check_claims=mock.AsyncMock(), _dispatch_work=mock.AsyncMock(),
                 _offer_work=mock.AsyncMock(), hold_work=lambda: True, sync_lease_flags=mock.Mock(),
                 _tell_lease_waiters=mock.AsyncMock(), deliver_wake_held=mock.AsyncMock())
        with mock.patch.object(config, "WORKLOG_DISPATCH", True), \
                mock.patch.object(config, "WORKLOG_OFFERS", True):
            await WorklogService._duty_once(svc)
            svc._check_claims.assert_awaited_once()  # reminders and releases go on
            svc._tell_lease_waiters.assert_awaited_once()  # and lease yields (#993)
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

    def wl_mock(self):
        wl = mock.MagicMock()
        wl.ready.is_set.return_value = True
        wl.worker_name = lambda name: f"{name}@h"
        wl.report_update = mock.AsyncMock()
        wl.post = mock.AsyncMock(return_value=(True, ""))
        return wl

    async def test_max_wait_defers_the_update_delivers_held_mail_and_wakes_the_drained(self):
        # A drain without a limit stopped all work on the machine for 5.4 h (agent-stall fix, 12-07);
        # a drop needed a person to queue it again (#2705): now it is deferred and drains again by itself.
        update_queue.queue("human:me", channel_id=9, now=time.time() - 31 * 60)
        update_queue.hold("beta@h", "gamma@h", "mail")
        rec = update_queue.load()
        rec["notified"] = ["alpha"]
        update_queue.save(rec)
        bot._active_turns[1] = fake_turn("alpha")  # in its foreground part: never cut
        wl = self.wl_mock()
        with mock.patch.object(config, "UPDATE_DRAIN_MAX_MIN", 30), mock.patch.object(config, "UPDATE_RETRY_MIN", 30), \
                mock.patch.object(bot, "worklog", wl):
            self.assertTrue(await bot._drain_tick())
        rec = update_queue.load()
        self.assertEqual((rec["phase"], rec["defers"], rec["held"]), ("deferred", 1, []))
        self.assertGreater(rec["retry_at"], time.time() + 29 * 60)
        self.assertIsNone(update_queue.active())  # holds nothing now
        self.assertFalse(update_queue.holds("beta@h"))
        self.steps.assert_not_awaited()
        self.assertEqual(self.restarts, [])
        self.channel.send.assert_not_awaited()  # no person needs to act yet
        wl.report_update.assert_not_awaited()
        self.assertEqual(self.delivered[0], ("beta@h", "gamma@h", "mail"))
        wake = [d for d in self.delivered if d[1] == "harness"]
        self.assertEqual([d[0] for d in wake], ["alpha@h"])
        self.assertIn("[Harness update deferred]", wake[0][2])
        self.assertIn("alpha", wake[0][2])

    async def test_a_deferred_update_drains_again_at_its_retry_time(self):
        update_queue.queue("harness-2@h", channel_id=0, now=time.time() - 31 * 60)
        bot._active_turns[1] = fake_turn("alpha")
        with mock.patch.object(config, "UPDATE_DRAIN_MAX_MIN", 30):
            self.assertTrue(await bot._drain_tick())
        self.assertIsNone(update_queue.retry_due())  # not yet
        rec = update_queue.load()
        again = update_queue.retry_due(now=rec["retry_at"] + 1)
        self.assertEqual(again["phase"], "drain")
        self.assertEqual(again["since"], rec["retry_at"] + 1)
        self.assertEqual(again["defers"], 1)
        self.assertIsNotNone(update_queue.active())

    async def test_a_new_request_drains_a_deferred_update_again_at_once(self):
        update_queue.queue("harness-2@h", channel_id=0, now=time.time() - 31 * 60)
        bot._active_turns[1] = fake_turn("alpha")
        with mock.patch.object(config, "UPDATE_DRAIN_MAX_MIN", 30):
            await bot._drain_tick()
        rec, new = update_queue.queue("human:me", channel_id=9)
        self.assertFalse(new)
        self.assertEqual(rec["phase"], "drain")
        self.assertLess(time.time() - rec["since"], 5)

    async def test_the_third_defer_in_a_row_posts_one_notice(self):
        update_queue.queue("harness-2@h", channel_id=0, now=time.time() - 31 * 60)
        bot._active_turns[1] = fake_turn("alpha")
        with mock.patch.object(config, "UPDATE_DRAIN_MAX_MIN", 30), \
                mock.patch.object(bot, "_health_agent", lambda: NS(name="health", channel_id=7)):
            for n in range(1, 4):
                self.assertTrue(await bot._drain_tick())
                self.assertEqual(self.channel.send.await_count, 1 if n == 3 else 0)
                rec = update_queue.retry_due(now=update_queue.load()["retry_at"] + 1)
                rec["since"] = time.time() - 31 * 60
                update_queue.save(rec)
        self.assertIn("deferred 3 times", self.channel.send.await_args.args[0])

    async def test_cancel_drops_a_deferred_update(self):
        update_queue.queue("harness-2@h", channel_id=0, now=time.time() - 31 * 60)
        bot._active_turns[1] = fake_turn("alpha")
        with mock.patch.object(config, "UPDATE_DRAIN_MAX_MIN", 30):
            await bot._drain_tick()
        await bot._cancel_queued_update("me")
        self.assertIsNone(update_queue.load())

    async def test_after_the_soft_limit_an_idle_turn_with_subagents_does_not_block(self):
        # #2705: a coordinator always has background subagents; its idle turn is cut and resumes.
        update_queue.queue("harness-2@h", channel_id=0, now=time.time() - 11 * 60)
        idle = fake_turn("beta", background=True)
        idle["idle_since"] = time.time() - 120
        bot._active_turns[2] = idle
        with mock.patch.object(config, "UPDATE_DRAIN_SOFT_MIN", 10), mock.patch.object(config, "UPDATE_QUIET_S", 60):
            self.assertTrue(await bot._drain_tick())
        self.steps.assert_awaited_once_with(False)
        self.assertEqual(self.restarts, [1])
        self.assertEqual(update_queue.load()["phase"], "restarting")

    async def test_before_the_soft_limit_an_idle_turn_with_subagents_blocks(self):
        update_queue.queue("harness-2@h", channel_id=0, now=time.time() - 5 * 60)
        idle = fake_turn("beta", background=True)
        idle["idle_since"] = time.time() - 120
        bot._active_turns[2] = idle
        with mock.patch.object(config, "UPDATE_DRAIN_SOFT_MIN", 10):
            self.assertFalse(await bot._drain_tick())
        self.steps.assert_not_awaited()

    async def test_after_the_soft_limit_a_working_main_agent_still_blocks(self):
        update_queue.queue("harness-2@h", channel_id=0, now=time.time() - 11 * 60)
        recent = fake_turn("beta", background=True)
        recent["idle_since"] = time.time() - 10  # idle, but not for UPDATE_QUIET_S yet
        working = fake_turn("gamma", background=True)  # subagents run, main agent works (idle_since None)
        self.insts[3] = NS(name="gamma", channel_id=3, stopped=False)
        bot._active_turns[2] = recent
        bot._active_turns[3] = working
        bot._active_turns[1] = fake_turn("alpha")
        with mock.patch.object(config, "UPDATE_DRAIN_SOFT_MIN", 10), mock.patch.object(config, "UPDATE_QUIET_S", 60):
            self.assertFalse(await bot._drain_tick())
            del bot._active_turns[1]
            self.assertFalse(await bot._drain_tick())
            recent["idle_since"] = working["idle_since"] = time.time() - 61
            self.assertTrue(await bot._drain_tick())
        self.steps.assert_awaited_once_with(False)

    async def test_before_the_limit_the_drain_waits(self):
        update_queue.queue("human:me", channel_id=9, now=time.time() - 30 * 60)
        bot._active_turns[1] = fake_turn("alpha")
        with mock.patch.object(config, "UPDATE_DRAIN_MAX_MIN", 60), mock.patch.object(config, "UPDATE_DRAIN_SOFT_MIN", 10):
            self.assertFalse(await bot._drain_tick())
        self.assertIsNotNone(update_queue.draining())
        self.assertEqual(self.channel.send.await_count, 0)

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
        self.assertEqual([h[:3] for h in held.await_args.args[0]], [("alpha@h", "beta@h", "mail")])
        self.assertIsNone(update_queue.load())

    async def test_after_the_update_each_drained_agent_gets_a_wake_up(self):
        update_queue.queue("human:me", channel_id=9)
        rec = update_queue.load()
        rec["notified"] = ["alpha", "beta"]
        update_queue.save(rec)
        update_queue.mark_restarting()
        wl = mock.MagicMock()
        wl.ready.is_set.return_value = True
        wl.worker_name = lambda name: f"{name}@h"
        with mock.patch.object(bot, "worklog", wl):
            bot._update_queue_startup()
            for _ in range(5):
                await Base._real_sleep(0)
        self.assertEqual(sorted(d[0] for d in self.delivered), ["alpha@h", "beta@h"])
        self.assertTrue(all(d[1] == "harness" and "[Harness update done]" in d[2] for d in self.delivered))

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
        self.assertEqual([h[:3] for h in update_queue.load()["held"]], [["alpha@h", "beta@h", "x"]])


if __name__ == "__main__":
    unittest.main()
