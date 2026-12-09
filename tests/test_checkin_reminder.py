"""Queued worklog turns that went stale must not run: check-in reminders (#385)
and dispatched work items whose claim is gone (#406).

    .venv/bin/python -m unittest tests.test_checkin_reminder
"""

import asyncio
import tempfile
import time
import unittest
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import discord

from harness import bot
from harness.instances import Instance, InstanceManager
from harness.worklog import Task
from harness.worklog_service import REMIND_AT


def fake_worklog(tasks, ready=True):
    return NS(ready=NS(is_set=lambda: ready), state=NS(tasks=tasks))


class FakeChannel:
    def __init__(self, channel_id=17):
        self.id = channel_id
        self.sent = []

    @asynccontextmanager
    async def typing(self):
        yield

    async def send(self, content=None, **kwargs):
        self.sent.append(content)
        return NS(edit=mock.AsyncMock())


class StalePredicateTests(unittest.TestCase):
    def setUp(self):
        self.worker = "agent@host"
        self.task = Task(num=7, title="x", status="claimed", owner=self.worker,
                         checkin_at=time.time() - REMIND_AT - 60)
        patch = mock.patch.object(bot, "worklog", fake_worklog({7: self.task}))
        patch.start()
        self.addCleanup(patch.stop)

    def test_overdue_claim_still_needs_the_reminder(self):
        self.assertIsNone(bot._checkin_reminder_stale(self.worker, 7))

    def test_no_worklog_means_not_stale(self):
        with mock.patch.object(bot, "worklog", None):
            self.assertIsNone(bot._checkin_reminder_stale(self.worker, 7))

    def test_worklog_not_ready_means_not_stale(self):
        with mock.patch.object(bot, "worklog", fake_worklog({7: self.task}, ready=False)):
            self.assertIsNone(bot._checkin_reminder_stale(self.worker, 7))

    def test_done_task_is_stale(self):
        self.task.status = "done"
        self.assertIn("no longer claimed", bot._checkin_reminder_stale(self.worker, 7))

    def test_released_task_is_stale(self):
        self.task.owner, self.task.status = "", "open"
        self.assertIn("no longer claimed", bot._checkin_reminder_stale(self.worker, 7))

    def test_other_owner_is_stale(self):
        self.task.owner = "other@host"
        self.assertIn("no longer claimed", bot._checkin_reminder_stale(self.worker, 7))

    def test_missing_task_is_stale(self):
        self.assertIn("no longer claimed", bot._checkin_reminder_stale(self.worker, 99))

    def test_fresh_checkin_is_stale(self):
        self.task.checkin_at = time.time()
        self.assertIn("checked in on meanwhile", bot._checkin_reminder_stale(self.worker, 7))

    def test_checkin_just_past_the_reminder_age_is_not_stale(self):
        self.task.checkin_at = time.time() - REMIND_AT - 1
        self.assertIsNone(bot._checkin_reminder_stale(self.worker, 7))


class DispatchStalePredicateTests(unittest.TestCase):
    """A queued dispatch turn runs only while the dispatched claim still holds (#406)."""

    def setUp(self):
        self.worker = "agent@host"
        self.task = Task(num=9, title="x", status="claimed", owner=self.worker,
                         checkin_at=time.time())
        patch = mock.patch.object(bot, "worklog", fake_worklog({9: self.task}))
        patch.start()
        self.addCleanup(patch.stop)

    def test_held_claim_is_not_stale(self):
        self.assertIsNone(bot._dispatch_stale(self.worker, 9))

    def test_a_subagent_holding_the_claim_is_not_stale(self):
        self.task.owner = "agent@host/sub-1"
        self.assertIsNone(bot._dispatch_stale(self.worker, 9))

    def test_no_worklog_means_not_stale(self):
        with mock.patch.object(bot, "worklog", None):
            self.assertIsNone(bot._dispatch_stale(self.worker, 9))

    def test_worklog_not_ready_means_not_stale(self):
        with mock.patch.object(bot, "worklog", fake_worklog({9: self.task}, ready=False)):
            self.assertIsNone(bot._dispatch_stale(self.worker, 9))

    def test_released_claim_is_stale(self):
        self.task.owner, self.task.status = "", "open"
        self.assertIn("no longer claimed", bot._dispatch_stale(self.worker, 9))

    def test_done_item_is_stale(self):
        self.task.status = "done"
        self.assertIn("no longer claimed", bot._dispatch_stale(self.worker, 9))

    def test_other_owner_is_stale(self):
        self.task.owner = "other@host"
        self.assertIn("no longer claimed", bot._dispatch_stale(self.worker, 9))

    def test_missing_item_is_stale(self):
        self.assertIn("no longer claimed", bot._dispatch_stale(self.worker, 99))


class ReminderTurnTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patches = [
            mock.patch.object(bot, "store", InstanceManager(Path(self.tmp.name) / "instances.json")),
            mock.patch.object(bot, "_global_semaphore", asyncio.Semaphore(1)),
            mock.patch.object(bot, "wa", None),
            mock.patch.dict(bot._channel_locks, {}, clear=True),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        bot.store.put(Instance(channel_id=17, name="agent", provider="claude", workdir=self.tmp.name))

    async def test_stale_reminder_skips_the_turn_and_marks_the_anchor(self):
        channel, anchor = FakeChannel(), NS(content="⏰ Check in on #7 …", edit=mock.AsyncMock())
        task = Task(num=7, title="x", status="done", owner="agent@host")
        with mock.patch.object(bot, "worklog", fake_worklog({7: task})), \
             mock.patch.object(bot, "_run_turn_recovering", new=mock.AsyncMock()) as run:
            await bot._reminder_turn("agent@host", 7, channel, "[Worklog reminder] …", anchor)
        run.assert_not_called()
        self.assertNotIn("🤔 …", channel.sent)
        anchor.edit.assert_awaited_once()
        self.assertIn("obsolete", anchor.edit.call_args.kwargs["content"])

    async def test_live_reminder_runs_the_turn(self):
        channel, anchor = FakeChannel(), NS(content="⏰ Check in on #7 …", edit=mock.AsyncMock())
        task = Task(num=7, title="x", status="claimed", owner="agent@host",
                    checkin_at=time.time() - REMIND_AT - 60)
        with mock.patch.object(bot, "worklog", fake_worklog({7: task})), \
             mock.patch.object(bot, "_run_turn_recovering", new=mock.AsyncMock()) as run:
            await bot._reminder_turn("agent@host", 7, channel, "[Worklog reminder] …", anchor)
        run.assert_awaited_once()
        self.assertIn("🤔 …", channel.sent)
        anchor.edit.assert_not_called()

    async def test_locks_are_released_when_skipped(self):
        channel, anchor = FakeChannel(), NS(content="⏰ …", edit=mock.AsyncMock())
        with mock.patch.object(bot, "_checkin_reminder_stale", return_value="gone"):
            await bot._reminder_turn("agent@host", 7, channel, "prompt", anchor)
        self.assertEqual(channel.sent, [])
        self.assertFalse(bot._channel_lock(17).locked())
        self.assertEqual(bot._global_semaphore._value, 1)

    async def test_stale_dispatch_skips_the_turn_and_marks_the_anchor(self):
        channel, anchor = FakeChannel(), NS(content="🛠️ …", edit=mock.AsyncMock())
        task = Task(num=9, title="x", status="open", owner="")
        with mock.patch.object(bot, "worklog", fake_worklog({9: task})), \
             mock.patch.object(bot, "_run_turn_recovering", new=mock.AsyncMock()) as run:
            await bot._dispatch_turn("agent@host", 9, channel, "[Worklog: work item claimed for you]\n…", anchor)
        run.assert_not_called()
        self.assertNotIn("🤔 …", channel.sent)
        anchor.edit.assert_awaited_once()
        self.assertIn("obsolete", anchor.edit.call_args.kwargs["content"])

    async def test_live_dispatch_runs_the_turn(self):
        channel, anchor = FakeChannel(), NS(content="🛠️ …", edit=mock.AsyncMock())
        task = Task(num=9, title="x", status="claimed", owner="agent@host", checkin_at=time.time())
        with mock.patch.object(bot, "worklog", fake_worklog({9: task})), \
             mock.patch.object(bot, "_run_turn_recovering", new=mock.AsyncMock()) as run:
            await bot._dispatch_turn("agent@host", 9, channel, "[Worklog: work item claimed for you]\n…", anchor)
        run.assert_awaited_once()
        self.assertIn("🤔 …", channel.sent)
        anchor.edit.assert_not_called()


class DeliverRoutingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.anchor = NS(content="⏰ …", edit=mock.AsyncMock())
        self.channel = mock.MagicMock(spec=discord.TextChannel)
        self.channel.send = mock.AsyncMock(return_value=self.anchor)
        inst = NS(channel_id=17, stopped=False, name="agent")
        patches = [
            mock.patch.object(bot, "_instance_for_worker", return_value=inst),
            mock.patch.object(bot.client, "get_channel", return_value=self.channel),
            mock.patch.object(bot, "_steer", return_value=False),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    async def deliver(self, sender, text):
        reminder = mock.AsyncMock()
        simple = mock.AsyncMock()
        with mock.patch.object(bot, "_reminder_turn", reminder), \
             mock.patch.object(bot, "on_message_simple", simple):
            await bot._worklog_deliver("agent@host", sender, text)
            await asyncio.sleep(0)  # let the created task finish
        return reminder, simple

    async def test_checkin_reminder_goes_through_the_stale_guard(self):
        text = ('Check in on #7 within 5 minutes or the claim is released: '
                'wl checkin 7 "<up to 10 words of progress>"')
        reminder, simple = await self.deliver("harness", text)
        reminder.assert_called_once()
        self.assertEqual(reminder.call_args.args[:2], ("agent@host", 7))
        simple.assert_not_called()

    async def test_other_harness_messages_start_a_plain_turn(self):
        reminder, simple = await self.deliver(
            "harness", "#7 needs a check-in, but its provider process is still active.")
        simple.assert_called_once()
        reminder.assert_not_called()

    async def test_offer_goes_through_the_stale_guard(self):
        offer = mock.AsyncMock()
        with mock.patch.object(bot, "_offer_turn", offer):
            reminder, simple = await self.deliver(
                "harness:offer", "You have no claimed work item, and #12 (p2, x) is open: fix the thing")
        offer.assert_called_once()
        self.assertEqual(offer.call_args.args[:2], ("agent@host", 12))
        simple.assert_not_called()

    def test_offer_is_stale_once_the_work_item_is_not_open(self):
        state = NS(tasks={12: NS(status="open")})
        with mock.patch.object(bot, "worklog", NS(ready=NS(is_set=lambda: True), state=state)):
            self.assertIsNone(bot._offer_stale("agent@host", 12))
            state.tasks[12].status = "claimed"
            self.assertIn("no longer open", bot._offer_stale("agent@host", 12))
            self.assertIn("no longer open", bot._offer_stale("agent@host", 99))

    async def test_dispatch_goes_through_the_stale_guard(self):
        text = ("Work item #9 (p2, harness) is claimed for you: fix the thing\n"
                "Do it now: start a subagent on it ...")
        dispatch = mock.AsyncMock()
        simple = mock.AsyncMock()
        with mock.patch.object(bot, "_dispatch_turn", dispatch), \
             mock.patch.object(bot, "on_message_simple", simple):
            await bot._worklog_deliver("agent@host", "harness:dispatch", text)
            await asyncio.sleep(0)  # let the created task finish
        dispatch.assert_called_once()
        self.assertEqual(dispatch.call_args.args[:2], ("agent@host", 9))
        simple.assert_not_called()
        prompt = dispatch.call_args.args[3]
        self.assertIn("work item claimed for you", prompt)
        self.assertIn("Work item #9", prompt)


class QuietChannelTests(unittest.IsolatedAsyncioTestCase):
    """WORKLOG_CHANNEL_ECHO (default off): the agent gets the worklog prompt, the channel shows nothing."""

    def setUp(self):
        self.channel = mock.MagicMock(spec=discord.TextChannel)
        self.channel.send = mock.AsyncMock(return_value=NS(id=5, content="shown", edit=mock.AsyncMock()))
        self.inst = NS(channel_id=17, stopped=False, name="agent")
        patches = [
            mock.patch.object(bot, "_instance_for_worker", return_value=self.inst),
            mock.patch.object(bot.client, "get_channel", return_value=self.channel),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    async def deliver(self, sender, text, steer=False, echo=None):
        simple, steered = mock.AsyncMock(), []
        echo = bot.config.WORKLOG_CHANNEL_ECHO if echo is None else echo
        with mock.patch.object(bot, "on_message_simple", simple), \
             mock.patch.object(bot.config, "WORKLOG_CHANNEL_ECHO", echo), \
             mock.patch.object(bot, "_steer", side_effect=lambda i, a, p: steered.append((a, p)) or steer):
            await bot._worklog_deliver("agent@host", sender, text)
            await asyncio.sleep(0)
        return simple, steered

    async def test_echo_is_off_by_default(self):
        self.assertFalse(bot.config.WORKLOG_CHANNEL_ECHO)

    async def test_mail_from_an_agent_is_a_turn_but_no_post(self):
        simple, _ = await self.deliver("bob@m2", "#4 'x' blocked: needs the GPU")
        self.channel.send.assert_not_called()
        simple.assert_called_once()
        self.assertIn("[Worklog message from bob@m2]\n#4 'x' blocked: needs the GPU", simple.call_args.args[1])

    async def test_mail_steered_into_the_running_turn_with_no_post(self):
        simple, steered = await self.deliver("bob@m2", "rebase done", steer=True)
        self.channel.send.assert_not_called()
        simple.assert_not_called()
        anchor, prompt = steered[0]
        self.assertIsInstance(anchor, bot._QuietAnchor)
        self.assertLess(anchor.id, 0)
        self.assertIn("rebase done", prompt)
        await anchor.add_reaction("⏩")  # the reactions and the "obsolete" edit do nothing
        await anchor.edit(content="x")

    async def test_dispatch_is_a_turn_but_no_post(self):
        dispatch = mock.AsyncMock()
        with mock.patch.object(bot, "_dispatch_turn", dispatch):
            await self.deliver("harness:dispatch", "Work item #9 (p2, harness) is claimed for you: x")
        self.channel.send.assert_not_called()
        dispatch.assert_called_once()
        self.assertIn("work item claimed for you", dispatch.call_args.args[3])

    async def test_mail_from_a_person_is_not_posted_but_delivered(self):
        # #576: no echo of dashboard mail; the agent's answer starts with a context line instead.
        with mock.patch.dict(bot._reply_context, {}, clear=True):
            simple, _ = await self.deliver("human:dashboard", "(re #12) please also fix the README")
            self.channel.send.assert_not_called()
            simple.assert_called_once()
            prompt = simple.call_args.args[1]
            self.assertIn("please also fix the README", prompt)
            self.assertEqual(bot._reply_context[prompt],
                             "-# ↩️ re #12 (your dashboard message): please also fix the README")

    async def test_echo_on_shows_the_old_posts(self):
        simple, _ = await self.deliver("bob@m2", "rebase done", echo=True)
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.channel.send.call_args.args[0], "✉️ **worklog** from `bob@m2`: rebase done")
        simple.assert_called_once()
        self.channel.send.reset_mock()
        await self.deliver("harness", "Check in on #7 within 5 minutes", echo=True)
        self.assertTrue(self.channel.send.call_args.args[0].startswith("⏰ Check in on #7"))

    async def test_coordinator_findings_go_to_the_health_agent_without_a_post(self):
        simple = mock.AsyncMock()
        with mock.patch.object(bot, "_health_agent", return_value=self.inst), \
             mock.patch.object(bot, "_steer", return_value=False), \
             mock.patch.object(bot, "on_message_simple", simple):
            await bot._coordinator_report("[Worklog: ready work items that no idle agent got]\n- #3")
            await asyncio.sleep(0)
            self.channel.send.assert_not_called()
            simple.assert_called_once()
            with mock.patch.object(bot.config, "WORKLOG_CHANNEL_ECHO", True):
                await bot._coordinator_report("[Worklog: ready work items that no idle agent got]\n- #3")
            self.assertTrue(self.channel.send.call_args.args[0].startswith("🧭 "))


class IdleCheckPostTests(unittest.IsolatedAsyncioTestCase):
    """The idle check's findings and the idle monitor's alerts go to the log only, not to Discord
    (946a029: the user found those posts noise). WORKLOG_CHANNEL_ECHO does not change this."""

    async def tick(self, echo, message="📊 **idle check** (last 30 min): 1 finding(s)", alerts=()):
        channel = mock.MagicMock(spec=discord.TextChannel)
        channel.send = mock.AsyncMock()
        watcher = NS(tick=mock.Mock(return_value=message))
        monitor = NS(tick=mock.AsyncMock(return_value=list(alerts)))
        with mock.patch.object(bot, "worklog", fake_worklog({})), \
             mock.patch.object(bot, "_idlewatch_agents", return_value=[]), \
             mock.patch.object(bot, "_health_agent", return_value=NS(channel_id=17, name="health")), \
             mock.patch.object(bot.client, "get_channel", return_value=channel), \
             mock.patch.object(bot.config, "WORKLOG_CHANNEL_ECHO", echo), \
             self.assertNoLogs("discord_agent", level="WARNING"):
            with self.assertLogs("discord_agent", level="INFO") if (message or alerts) else nullcontext() as cm:
                await bot._idlewatch_tick(watcher, monitor)
        watcher.tick.assert_called_once()  # the check still samples, reports to its files and acts
        monitor.tick.assert_awaited_once()
        channel.send.assert_not_called()  # never a post
        return "\n".join(cm.output) if cm else ""

    async def test_findings_are_logged_not_posted_with_echo_off(self):
        self.assertFalse(bot.config.WORKLOG_CHANNEL_ECHO)
        logged = await self.tick(False)
        self.assertIn("idle check findings", logged)
        self.assertIn("1 finding(s)", logged)

    async def test_echo_on_does_not_post_the_findings(self):
        logged = await self.tick(True)
        self.assertIn("idle check findings", logged)

    async def test_monitor_alerts_are_logged_not_posted(self):
        logged = await self.tick(False, message=None, alerts=["#5 released from a@m/sub-1: no progress for 95m."])
        self.assertIn("idle monitor alert", logged)
        self.assertIn("#5 released", logged)

    async def test_nothing_to_say_posts_nothing(self):
        self.assertEqual(await self.tick(False, message=None), "")


class IdlemonStaleTests(unittest.IsolatedAsyncioTestCase):
    """Idle monitor prompts about claims that waited in the turn queue must not run once the claims
    are gone (12-09: main got "no progress" and "linked job ended" turns for items done hours before)."""

    NO_PROGRESS = ("[Worklog reminder] [Idle monitor: claims with no progress] These claims show no real "
                   "progress (no note, ...):\n- #1028 (placeframe@m): no progress for 20m (heartbeat only)\n"
                   "For each one: ...")
    ENDED = ("[Worklog reminder] [Idle monitor: linked job ended] #1129 (placeframe@m/sub-1129): linked job "
             "unit sub-1129 ended.\nEvidence: unit sub-1129 inactive")
    RELEASED = ("[Worklog reminder] [Idle monitor: claims released] These claims had no progress after the "
                "prompt; they are open again:\n- #1109 (placeframe@m/sub-1109): no progress for 30m")

    def stale(self, text, tasks):
        with mock.patch.object(bot, "worklog", fake_worklog(tasks)):
            return bot._idlemon_stale(text)

    def test_done_claim_is_stale(self):
        tasks = {1028: Task(num=1028, title="x", status="done", owner="placeframe-worker-3@m")}
        self.assertIn("no longer claimed", self.stale(self.NO_PROGRESS, tasks))

    def test_claim_of_other_owner_is_stale(self):
        tasks = {1028: Task(num=1028, title="x", status="claimed", owner="other@m")}
        self.assertIsNotNone(self.stale(self.NO_PROGRESS, tasks))

    def test_held_claim_is_not_stale(self):
        tasks = {1028: Task(num=1028, title="x", status="claimed", owner="placeframe@m")}
        self.assertIsNone(self.stale(self.NO_PROGRESS, tasks))

    def test_one_live_claim_of_several_keeps_the_prompt(self):
        text = self.NO_PROGRESS.replace("For each", "- #5 (placeframe@m): no progress for 40m\nFor each")
        tasks = {1028: Task(num=1028, title="x", status="done", owner="placeframe@m"),
                 5: Task(num=5, title="y", status="claimed", owner="placeframe@m")}
        self.assertIsNone(self.stale(text, tasks))

    def test_linked_job_ended_of_done_item_is_stale(self):
        tasks = {1129: Task(num=1129, title="x", status="done", owner="placeframe@m/sub-1129")}
        self.assertIn("linked job ended", self.stale(self.ENDED, tasks))
        tasks[1129].status = "claimed"
        self.assertIsNone(self.stale(self.ENDED, tasks))

    def test_released_prompt_is_stale_once_not_open(self):
        tasks = {1109: Task(num=1109, title="x", status="open", owner="")}
        self.assertIsNone(self.stale(self.RELEASED, tasks))
        tasks[1109].status = "done"
        self.assertIn("no longer open", self.stale(self.RELEASED, tasks))

    def test_other_prompts_and_no_worklog_are_not_stale(self):
        self.assertIsNone(self.stale("[Worklog reminder] #7 needs a check-in", {}))
        self.assertIsNone(self.stale("[Worklog reminder] [Idle monitor: start a subagent] #7 (p1, x)", {}))
        with mock.patch.object(bot, "worklog", fake_worklog({}, ready=False)):
            self.assertIsNone(bot._idlemon_stale(self.NO_PROGRESS))

    async def test_queued_idlemon_turn_is_skipped_when_stale(self):
        anchor = NS(content="⏰ …", edit=mock.AsyncMock())
        channel = mock.MagicMock(spec=discord.TextChannel)
        channel.send = mock.AsyncMock(return_value=anchor)
        inst = NS(channel_id=17, stopped=False, name="agent")
        simple = mock.AsyncMock()
        tasks = {1028: Task(num=1028, title="x", status="done", owner="placeframe-worker-3@m")}
        with mock.patch.object(bot, "_instance_for_worker", return_value=inst), \
             mock.patch.object(bot.client, "get_channel", return_value=channel), \
             mock.patch.object(bot, "_steer", return_value=False), \
             mock.patch.object(bot, "worklog", fake_worklog(tasks)), \
             mock.patch.object(bot, "_focus", return_value=None), \
             mock.patch.object(bot, "on_message_simple", simple):
            await bot._worklog_deliver("placeframe@m", "harness", self.NO_PROGRESS.split("] ", 1)[1])
            await asyncio.sleep(0)
            simple.assert_called_once()
            skip_if = simple.call_args.kwargs["skip_if"]
            self.assertIn("no longer claimed", skip_if())
            tasks[1028].status, tasks[1028].owner = "claimed", "placeframe@m"
            self.assertIsNone(skip_if())


if __name__ == "__main__":
    unittest.main()
