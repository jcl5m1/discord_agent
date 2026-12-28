"""No-op replies of automated turns are not posted to Discord (#2429, user 12-28).

    .venv/bin/python -m unittest tests.test_noop
"""

import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from harness import bot, noop
from harness.providers.base import StreamEvent
from tests.test_discord_recovery import RecoveryChannel, RecoveryMessage
from tests import test_turn_segments as segs
from tests.test_turn_segments import SteeringProvider, texts


class WhyNoopTests(unittest.TestCase):
    def test_empty_and_whitespace(self):
        self.assertEqual(noop.why_noop(""), "empty")
        self.assertEqual(noop.why_noop(None), "empty")
        self.assertEqual(noop.why_noop("  \n\t "), "empty")

    def test_sentinel(self):
        self.assertEqual(noop.why_noop("[noop]"), "sentinel")
        self.assertEqual(noop.why_noop("  [NOOP]\n"), "sentinel")
        self.assertEqual(noop.why_noop("[noop] the #12 subagent is still on step 2."), "sentinel")

    def test_phrases(self):
        for text in ("No action needed.", "No action needed", "Nothing to report.", "No change.",
                     "**No action needed.**", "no action needed!", "No changes", "No action needed from you."):
            self.assertEqual(noop.why_noop(text), "phrase", text)

    def test_real_replies_post(self):
        for text in ("No action needed. The build failed on step 3.",
                     "No action needed.\nThe #125 item is done.",
                     "The build failed.",
                     "No.",
                     "Done: commit abc123.",
                     "Nothing to report on #12, but #13 needs your OK.",
                     "The sentinel is [noop]."):
            self.assertIsNone(noop.why_noop(text), text)


class FromPersonTests(unittest.TestCase):
    def test_kinds_of_anchor(self):
        channel = RecoveryChannel()
        self.assertFalse(bot._from_person(None))
        self.assertTrue(bot._from_person(RecoveryMessage(channel, 1, "hi")))
        bot_post = SimpleNamespace(id=2, author=SimpleNamespace(bot=True))
        self.assertFalse(bot._from_person(bot_post))
        quiet = bot._QuietAnchor(channel, "[Worklog message from a@b]")
        self.assertFalse(bot._from_person(quiet))
        with mock.patch.dict(bot._person_mail, {quiet.id: ("human:jo", None)}):
            self.assertTrue(bot._from_person(quiet))


class NoopTurnTests(unittest.IsolatedAsyncioTestCase):
    setUp = segs.TurnSegmentTests.setUp  # not a subclass: its tests would run twice

    async def run_auto(self, events, automated=True):
        provider = SteeringProvider(self.inst.channel_id, events)
        await bot._global_semaphore.acquire()
        with mock.patch.object(bot, "get_provider", return_value=provider):
            result = await asyncio.wait_for(
                bot._run_turn(self.inst, "[Worklog reminder] check in", self.first, automated=automated), 3)
        bot._global_semaphore.release()
        self.assertEqual(result, "done")

    async def test_automated_noop_phrase_is_not_posted(self):
        with self.assertLogs(bot.log, "INFO") as logs:
            await self.run_auto([StreamEvent("done", text="No action needed.", session_id="s")])
        self.assertTrue(self.first.deleted)
        self.assertTrue(any("no-op reply not posted (phrase)" in line and "No action needed." in line
                            for line in logs.output))

    async def test_automated_sentinel_is_not_posted(self):
        await self.run_auto([StreamEvent("done", text="[noop]", session_id="s")])
        self.assertTrue(self.first.deleted)

    async def test_automated_empty_reply_is_not_posted(self):
        await self.run_auto([StreamEvent("done", text="  ", session_id="s")])
        self.assertTrue(self.first.deleted)
        self.assertFalse(any("(no reply)" in t for t in texts(self.first)))

    async def test_automated_real_reply_posts(self):
        await self.run_auto([StreamEvent("done", text="No action needed. The build failed.", session_id="s")])
        self.assertFalse(self.first.deleted)
        self.assertEqual(texts(self.first)[-1], "No action needed. The build failed.")

    async def test_user_turn_with_noop_phrase_posts(self):
        await self.run_auto([StreamEvent("done", text="No action needed.", session_id="s")], automated=False)
        self.assertFalse(self.first.deleted)
        self.assertEqual(texts(self.first)[-1], "No action needed.")

    async def test_user_turn_with_sentinel_posts(self):
        await self.run_auto([StreamEvent("done", text="[noop]", session_id="s")], automated=False)
        self.assertFalse(self.first.deleted)

    async def test_user_turn_empty_reply_still_says_no_reply(self):
        await self.run_auto([StreamEvent("done", text="", session_id="s")], automated=False)
        self.assertFalse(self.first.deleted)
        self.assertEqual(texts(self.first)[-1], "(no reply)")

    async def test_automated_turn_with_live_server_posts(self):
        with mock.patch.object(bot, "_new_server_urls", return_value=["https://x.example/"]):
            await self.run_auto([StreamEvent("done", text="[noop]", session_id="s")])
        self.assertFalse(self.first.deleted)

    async def test_user_message_steered_into_automated_turn_gets_its_reply(self):
        # The first segment answers the automated prompt (a no-op); the next answers the person.
        user_msg = RecoveryMessage(self.channel, 501, "are you there?")
        await self.run_auto([
            StreamEvent("text", text="[noop]"),
            StreamEvent("background", text="1"),
            ("steer", "u1", user_msg),
            StreamEvent("delivered", text="u1"),
            StreamEvent("text", text="No action needed."),
            StreamEvent("done", text="x", session_id="s"),
        ])
        self.assertTrue(self.first.deleted)
        second = self.channel.statuses[0]
        self.assertFalse(second.deleted)
        self.assertEqual(texts(second)[-1], "No action needed.")

    async def test_user_message_read_at_turn_start_makes_the_reply_post(self):
        # No text yet when the person's message arrives: the current message answers it.
        user_msg = RecoveryMessage(self.channel, 502, "status?")
        await self.run_auto([
            ("steer", "u1", user_msg),
            StreamEvent("delivered", text="u1"),
            StreamEvent("text", text="No change."),
            StreamEvent("done", text="No change.", session_id="s"),
        ])
        self.assertFalse(self.first.deleted)
        self.assertEqual(texts(self.first)[-1], "No change.")

    async def test_empty_automated_segment_is_removed_before_a_user_reply(self):
        user_msg = RecoveryMessage(self.channel, 503, "status?")
        await self.run_auto([
            StreamEvent("background", text="1"),
            ("steer", "u1", user_msg),
            StreamEvent("delivered", text="u1"),
            StreamEvent("text", text="No change."),
            StreamEvent("done", text="x", session_id="s"),
        ])
        self.assertTrue(self.first.deleted)
        self.assertFalse(any("(no text reply)" in t for t in texts(self.first)))
        self.assertEqual(texts(self.channel.statuses[0])[-1], "No change.")
        self.assertFalse(self.channel.statuses[0].deleted)

    async def test_bot_notice_steered_into_user_turn_noop_is_not_posted(self):
        # A health notice (a post of the bot) steered into a person's turn: its no-op answer is removed.
        notice = RecoveryMessage(self.channel, 504, "disk warn")
        notice.author = SimpleNamespace(display_name="bot", bot=True)
        await self.run_auto([
            StreamEvent("text", text="Here is the plan."),
            StreamEvent("background", text="1"),
            ("steer", "n1", notice),
            StreamEvent("delivered", text="n1"),
            StreamEvent("text", text="[noop]"),
            StreamEvent("done", text="x", session_id="s"),
        ], automated=False)
        self.assertEqual(texts(self.first)[-1], "Here is the plan.")
        self.assertTrue(self.channel.statuses[0].deleted)

    async def test_task_notification_segment_of_user_turn_is_not_posted(self):
        # A background task result after the reply to a person: no person started that segment.
        await self.run_auto([
            StreamEvent("text", text="Started a subagent."),
            StreamEvent("background", text="1"),
            StreamEvent("background", text="0"),
            StreamEvent("text", text="Nothing to report."),
            StreamEvent("done", text="x", session_id="s"),
        ], automated=False)
        self.assertEqual(texts(self.first)[-1], "Started a subagent.")
        self.assertFalse(self.first.deleted)
        self.assertTrue(self.channel.statuses[0].deleted)


class OnMessageSimpleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # on_message_simple makes a channel lock: keep it out of the other tests' event loops.
        for target in (bot._channel_locks,):
            patch = mock.patch.dict(target, {}, clear=True)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(bot, "_last_channel_id", None)
        patch.start()
        self.addCleanup(patch.stop)

    async def test_automated_flag_reaches_the_turn(self):
        channel = RecoveryChannel()
        inst = SimpleNamespace(name="a", channel_id=channel.id)
        for flag in (True, False):
            run = mock.AsyncMock()
            with mock.patch.object(bot, "store", SimpleNamespace(get=lambda _id: inst)), \
                    mock.patch.object(bot, "wa", None), \
                    mock.patch.object(bot, "_global_semaphore", asyncio.Semaphore(1)), \
                    mock.patch.object(bot, "_run_turn_recovering", run):
                await bot.on_message_simple(channel, "p", automated=flag)
            self.assertEqual(run.await_args.kwargs["automated"], flag)

    async def test_default_is_not_automated(self):
        channel = RecoveryChannel()
        inst = SimpleNamespace(name="a", channel_id=channel.id)
        run = mock.AsyncMock()
        with mock.patch.object(bot, "store", SimpleNamespace(get=lambda _id: inst)), \
                mock.patch.object(bot, "wa", None), \
                mock.patch.object(bot, "_global_semaphore", asyncio.Semaphore(1)), \
                mock.patch.object(bot, "_run_turn_recovering", run):
            await bot.on_message_simple(channel, "p")
        self.assertFalse(run.await_args.kwargs["automated"])


class BriefTests(unittest.TestCase):
    def test_brief_asks_for_the_sentinel(self):
        self.assertGreaterEqual(bot.BRIEF_VERSION, 37)
        brief = " ".join(bot._HARNESS_BRIEF.split())
        self.assertIn("end the turn with only `[noop]` and no other text", brief)
        self.assertIn(noop.SENTINEL, brief)


if __name__ == "__main__":
    unittest.main()
