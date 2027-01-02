"""No-op replies are not posted to Discord (#2429, user 12-28); `[noop]` never shows (#3032, user 01-02).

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


class VisibleTests(unittest.TestCase):
    def check(self, text, person, automated=None):
        self.assertEqual(noop.visible(text, True), person, text)
        self.assertEqual(noop.visible(text, False), person if automated is None else automated, text)

    def test_only_the_sentinel(self):
        for text in ("[noop]", " [NOOP]\n", "[noop].", "`[noop]`", "**[noop]**", "[noop]\n\n[noop]", "", None):
            self.check(text, "")

    def test_sentinel_then_real_text(self):
        # Automated: not posted, as before. A person's segment: the rest is the answer.
        self.check("[noop] The build is green.", "The build is green.", "")
        self.check("[noop]\n\nThe build is green.", "The build is green.", "")
        self.check("[noop]: The build is green.", "The build is green.", "")
        self.check("[noop] - The build is green.", "The build is green.", "")
        self.check("[noop]\n- one\n- two", "- one\n- two", "")

    def test_sentinel_line_is_removed(self):
        self.check("Done: abc123.\n\n[noop]", "Done: abc123.")
        self.check("Done: abc123.\r\n[noop]  ", "Done: abc123.")
        self.check("One.\n\n[noop]\n\nTwo.", "One.\n\nTwo.")

    def test_mentions_stay(self):
        for text in ("The sentinel is [noop].", "End with `[noop]` only.", "It ends with [noop]",
                     "Write this:\n```\n[noop]\n```\nand stop.", "~~~\n[noop]\n~~~", "```\n[noop]\n```", "- [noop]\n- [x]",
                     "So:\n\n    [noop]\n\nis code.", "Use:\n`[noop]`", "`[noop]` is the sentinel."):
            self.check(text, text)
        self.assertEqual(noop.visible("[noop](https://x.example/) is a link", True),
                         "[noop](https://x.example/) is a link")

    def test_partial_text_hides_a_growing_sentinel(self):
        for n in range(1, len("[noop]") + 1):
            self.assertEqual(noop.visible("[noop]"[:n], True, partial=True), "")
            self.assertEqual(noop.visible("Done.\n\n" + "[noop]"[:n], True, partial=True), "Done.")
        self.assertEqual(noop.visible("See [no", True, partial=True), "See [no")
        self.assertEqual(noop.visible("Done.\n[link](u)", True, partial=True), "Done.\n[link](u)")

    def test_why_hidden(self):
        for text, person, automated in (
                ("[noop]", "sentinel", "sentinel"), ("[noop] real", None, "sentinel"),
                ("No change.", None, "phrase"), ("No change.\n[noop]", None, "phrase"),
                ("", None, "empty"), ("Real.\n[noop]", None, None)):
            self.assertEqual(noop.why_hidden(text, True), person, text)
            self.assertEqual(noop.why_hidden(text, False), automated, text)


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

    def assert_never_shown(self):
        """No message of the channel had the sentinel at any time, also not in a live edit."""
        shown = [t for m in [self.first, *self.channel.statuses] for t in texts(m)]
        shown += [str(content) for content, _ in self.channel.sent]
        self.assertFalse([t for t in shown if "[no" in t.lower()], shown)

    async def test_user_turn_with_sentinel_is_not_posted(self):
        with self.assertLogs(bot.log, "WARNING") as logs:
            await self.run_auto([StreamEvent("text", text="[noop]"),
                                 StreamEvent("done", text="[noop]", session_id="s")], automated=False)
        self.assertTrue(self.first.deleted)
        self.assert_never_shown()
        self.assertIn("a person's message gets no answer", "\n".join(logs.output))
        self.assertNotIn(self.inst.channel_id, bot._active_turns)

    async def test_sentinel_is_never_in_a_live_edit(self):
        for automated in (True, False):
            with mock.patch.object(bot, "EDIT_INTERVAL", 0):
                await self.run_auto([*(StreamEvent("text", text=c) for c in "[noop]"),
                                     StreamEvent("done", text="[noop]", session_id="s")], automated=automated)
            self.assert_never_shown()
            self.assertEqual(texts(self.first), [])

    async def test_sentinel_with_background_work(self):
        # The message stays in the channel until the background work ends: it must not show the sentinel.
        await self.run_auto([
            StreamEvent("text", text="[noop]"),
            StreamEvent("background", text="2"),
            StreamEvent("background", text="1"),
            StreamEvent("background", text="0"),
            StreamEvent("done", text="[noop]", session_id="s"),
        ], automated=False)
        self.assertEqual(texts(self.first), ["⏳ Background work runs."])
        self.assertTrue(self.first.deleted)

    async def test_real_text_with_a_sentinel_line_posts_without_it(self):
        for automated in (True, False):
            self.first.edits.clear()
            await self.run_auto([StreamEvent("text", text="The build failed."),
                                 StreamEvent("text", text="\n\n[noop]"),
                                 StreamEvent("done", text="The build failed.\n\n[noop]", session_id="s")],
                                automated=automated)
            self.assertFalse(self.first.deleted)
            self.assertEqual(texts(self.first)[-1], "The build failed.")
            self.assert_never_shown()

    async def test_user_turn_keeps_the_answer_after_a_sentinel(self):
        await self.run_auto([StreamEvent("done", text="[noop] It is green.", session_id="s")], automated=False)
        self.assertEqual(texts(self.first)[-1], "It is green.")

    async def test_steered_user_message_with_sentinel_is_not_posted(self):
        # The answer to the person's message is a middle segment of the turn.
        user_msg = RecoveryMessage(self.channel, 505, "thanks")
        with self.assertLogs(bot.log, "WARNING"):
            await self.run_auto([
                StreamEvent("text", text="Started."),
                StreamEvent("background", text="1"),
                ("steer", "u1", user_msg),
                StreamEvent("delivered", text="u1"),
                StreamEvent("text", text="[noop]"),
                StreamEvent("background", text="0"),
                StreamEvent("text", text="The job is done."),
                StreamEvent("done", text="x", session_id="s"),
            ], automated=False)
        second, third = self.channel.statuses
        self.assertTrue(second.deleted)
        self.assertEqual(texts(third)[-1], "The job is done.")
        self.assertEqual(user_msg.reactions, ["✅"])
        self.assert_never_shown()

    async def test_interrupted_turn_does_not_show_the_sentinel(self):
        provider = SteeringProvider(self.inst.channel_id, [
            StreamEvent("text", text="[noop]"), StreamEvent("interrupted", text="[noop]", session_id="s")])
        with mock.patch.object(bot, "get_provider", return_value=provider):
            self.assertEqual(await asyncio.wait_for(bot._run_turn(self.inst, "hi", self.first), 3), "interrupted")
        self.assertTrue(texts(self.first)[-1].startswith("⏹️ Interrupted"))
        self.assert_never_shown()

    async def test_limit_notice_does_not_show_the_sentinel(self):
        provider = SteeringProvider(self.inst.channel_id, [
            StreamEvent("text", text="[noop]"), StreamEvent("limit", text="usage limit reached")])
        with mock.patch.object(bot, "get_provider", return_value=provider), \
                mock.patch.object(bot, "_start_limit_resumer"):
            result = await asyncio.wait_for(bot._run_turn(self.inst, "hi", self.first), 3)
        self.assertIn(result, ("limited", "model_limited"))
        self.assertIn("limit", texts(self.first)[-1])
        self.assert_never_shown()

    async def test_whatsapp_gets_no_sentinel_and_typing_stops(self):
        wa = mock.Mock(typing=mock.AsyncMock(), send_text=mock.AsyncMock())
        with mock.patch.object(bot, "wa", wa):
            await self.run_auto([StreamEvent("done", text="[noop]", session_id="s")], automated=False)
            await asyncio.sleep(0)
            self.assertEqual(wa.typing.await_args.args, (self.inst, False))
            wa.send_text.assert_not_awaited()
            await self.run_auto([StreamEvent("done", text="Green.\n[noop]", session_id="s")], automated=False)
            await asyncio.sleep(0.01)
            wa.send_text.assert_awaited_once_with(self.inst, "Green.")

    async def test_failed_delete_ends_the_message(self):
        with mock.patch.object(self.first, "delete", side_effect=RuntimeError("down")):
            await self.run_auto([StreamEvent("done", text="[noop]", session_id="s")], automated=False)
        self.assertEqual(self.first.edits[-1], {"content": "(no text reply)", "view": None})

    async def test_user_turn_empty_reply_still_says_no_reply(self):
        await self.run_auto([StreamEvent("done", text="", session_id="s")], automated=False)
        self.assertFalse(self.first.deleted)
        self.assertEqual(texts(self.first)[-1], "(no reply)")

    async def test_automated_turn_with_live_server_posts(self):
        for automated in (True, False):
            with mock.patch.object(bot, "_new_server_urls", return_value=["https://x.example/"]):
                await self.run_auto([StreamEvent("done", text="[noop]", session_id="s")], automated=automated)
            self.assertFalse(self.first.deleted)
            self.assertEqual(texts(self.first)[-1], "🌐 live:\n<https://x.example/>")
            self.assert_never_shown()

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
