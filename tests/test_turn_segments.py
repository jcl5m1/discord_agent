"""A turn that stays open for background tasks posts each later reply in a new message (#572).

    .venv/bin/python -m unittest tests.test_turn_segments
"""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from harness import bot, config, limits, resume
from harness.instances import Instance, InstanceManager
from harness.pending import PendingTurns
from harness.providers.base import StreamEvent
from harness.providers.claude import ClaudeProvider
from tests.test_claude_stream import closed_input_fake
from tests.test_discord_recovery import RecoveryChannel, RecoveryMessage, RecoveryStatus
from tests.test_fallback import ScriptedProvider


class SteeringProvider(ScriptedProvider):
    """Plays events; ("steer", id, msg) puts msg in the turn's steered messages first, as _steer does."""

    def __init__(self, channel_id, events):
        super().__init__()
        self.channel_id = channel_id
        self.events = events

    async def run_turn(self, workdir, prompt, session_id=None, model=None, **extra):
        self.calls.append({"prompt": prompt, "extra": extra})
        for event in self.events:
            if isinstance(event, tuple):
                _, sent_id, msg = event
                bot._active_turns[self.channel_id]["steered"][sent_id] = msg
                continue
            yield event


def texts(status):
    return [e["content"] for e in status.edits if "content" in e]


class TurnSegmentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        patches = [
            mock.patch.object(bot, "store", InstanceManager(self.root / "instances.json")),
            mock.patch.object(bot, "pending", PendingTurns()),
            mock.patch.object(bot, "_global_semaphore", asyncio.Semaphore(1)),
            mock.patch.object(limits, "PATH", self.root / "usage_limit.json"),
            mock.patch.object(resume, "PATH", self.root / "interrupted_turns.json"),
            mock.patch.object(config, "AUTO_FALLBACK", False),
            mock.patch.object(config, "PUBLIC_BASE_URL", None),
            mock.patch.object(bot, "worklog", None),
            mock.patch.object(bot, "wa", None),
            mock.patch.object(bot, "_harness_brief", return_value="[test brief]\n"),
            mock.patch.object(bot, "_listening_ports", return_value=set()),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        for target in (bot._active_turns, bot._turn_ended, bot._running_message, bot._disregard_notes,
                       bot._resume_counts, bot._channel_locks, bot._person_mail):
            patch = mock.patch.dict(target, {}, clear=True)
            patch.start()
            self.addCleanup(patch.stop)
        self.inst = Instance(channel_id=17, name="seg-agent", provider="claude", workdir=str(self.root))
        bot.store.put(self.inst)
        self.channel = RecoveryChannel()
        self.first = RecoveryStatus(self.channel)

    async def run_turn(self, events):
        provider = SteeringProvider(self.inst.channel_id, events)
        await self.bot_semaphore_acquire()
        with mock.patch.object(bot, "get_provider", return_value=provider):
            result = await asyncio.wait_for(bot._run_turn(self.inst, "do the work", self.first), 3)
        bot._global_semaphore.release()
        self.assertEqual(result, "done")
        return provider

    async def bot_semaphore_acquire(self):
        await bot._global_semaphore.acquire()  # the caller's slot, as in _run_turn_recovering

    async def test_reply_to_steered_message_is_a_new_message(self):
        user_msg = RecoveryMessage(self.channel, 501, "status of #125?")
        await self.run_turn([
            StreamEvent("text", text="Started the jobs."),
            StreamEvent("background", text="1"),
            ("steer", "u1", user_msg),
            StreamEvent("delivered", text="u1"),
            StreamEvent("text", text="\n\n#125 is at step 3."),
            StreamEvent("done", text="Started the jobs.\n\n#125 is at step 3.", session_id="s"),
        ])
        self.assertEqual(texts(self.first)[-1], "Started the jobs.")
        self.assertIsNone(self.first.edits[-1]["view"])
        self.assertEqual(len(self.channel.statuses), 1)
        second = self.channel.statuses[0]
        content, kwargs = self.channel.sent[0]
        self.assertEqual(content, "🤔 …")
        self.assertIs(kwargs["reference"], user_msg)
        self.assertEqual(texts(second)[-1], "#125 is at step 3.")
        self.assertTrue(all("Started" not in t for t in texts(second)))
        # The end of the turn reposts nothing: the only messages are the two replies.
        self.assertEqual([c for c, _ in self.channel.sent], ["🤔 …"])
        self.assertEqual(user_msg.reactions, ["✅"])

    async def test_text_after_background_is_a_new_plain_message(self):
        await self.run_turn([
            StreamEvent("text", text="Started a subagent."),
            StreamEvent("background", text="1"),
            StreamEvent("background", text="0"),
            StreamEvent("text", text="\n\nThe subagent finished: all tests pass."),
            StreamEvent("done", text="everything", session_id="s"),
        ])
        self.assertEqual(texts(self.first)[-1], "Started a subagent.")
        content, kwargs = self.channel.sent[0]
        self.assertNotIn("reference", kwargs)
        self.assertEqual(texts(self.channel.statuses[0])[-1], "The subagent finished: all tests pass.")

    async def test_idle_marks_the_main_agent_idle_until_its_next_event(self):
        # #2705: a queued harness update may cut a turn only while its main agent is idle.
        seen = []

        class Probe(SteeringProvider):
            async def run_turn(self, workdir, prompt, session_id=None, model=None, **extra):
                async for event in super().run_turn(workdir, prompt, session_id, model, **extra):
                    yield event
                    seen.append((event.kind, bot._active_turns[17].get("idle_since") is not None))

        provider = Probe(self.inst.channel_id, [
            StreamEvent("text", text="Started a subagent."),
            StreamEvent("background", text="1"),
            StreamEvent("idle"),
            StreamEvent("background", text="0"),
            StreamEvent("text", text="\n\nDone."),
            StreamEvent("done", text="everything", session_id="s"),
        ])
        await self.bot_semaphore_acquire()
        with mock.patch.object(bot, "get_provider", return_value=provider):
            await asyncio.wait_for(bot._run_turn(self.inst, "do the work", self.first), 3)
        bot._global_semaphore.release()
        self.assertEqual(seen[:5], [("text", False), ("background", False), ("idle", True),
                                    ("background", False), ("text", False)])

    async def test_messages_read_together_share_one_reply(self):
        a = RecoveryMessage(self.channel, 601, "one")
        b = RecoveryMessage(self.channel, 602, "two")
        await self.run_turn([
            StreamEvent("text", text="Done."),
            StreamEvent("background", text="1"),
            ("steer", "a", a), ("steer", "b", b),
            StreamEvent("delivered", text="a"),
            StreamEvent("delivered", text="b"),
            StreamEvent("text", text="Answers to both."),
            StreamEvent("done", text="x", session_id="s"),
        ])
        self.assertEqual(len(self.channel.statuses), 1)
        self.assertIs(self.channel.sent[0][1]["reference"], a)
        self.assertEqual(texts(self.channel.statuses[0])[-1], "Answers to both.")

    async def test_without_background_the_turn_keeps_one_message(self):
        await self.run_turn([
            StreamEvent("text", text="partial"),
            StreamEvent("done", text="complete reply", session_id="s"),
        ])
        self.assertEqual(texts(self.first)[-1], "complete reply")
        self.assertEqual(self.channel.sent, [])

    async def test_answer_to_person_worklog_message_is_recorded_on_the_item(self):
        anchor = RecoveryMessage(self.channel, 701, "✉️ worklog from human:jo")
        bot._person_mail[701] = ("human:jo", 125)
        wl = SimpleNamespace(
            ready=mock.Mock(is_set=mock.Mock(return_value=True)),
            state=SimpleNamespace(messages=[]),
            run=mock.AsyncMock(return_value=(True, "")),
            env_for=mock.Mock(return_value={}),
            register=mock.AsyncMock(),
        )
        with mock.patch.object(bot, "worklog", wl), mock.patch.object(bot, "_worker", return_value="seg@m"):
            await self.run_turn([
                StreamEvent("text", text="Done."),
                StreamEvent("background", text="1"),
                ("steer", "w", anchor),
                StreamEvent("delivered", text="w"),
                StreamEvent("text", text="#125 is at step 3."),
                StreamEvent("done", text="x", session_id="s"),
            ])
            await asyncio.sleep(0)
        wl.run.assert_awaited_once_with(["send", "human:jo", "#125 is at step 3.", "--task", "125"], "seg@m")
        self.assertNotIn(701, bot._person_mail)

    async def test_person_reply_not_doubled_when_agent_sent_it(self):
        anchor = RecoveryMessage(self.channel, 702, "✉️ worklog from human:jo")
        bot._person_mail[702] = ("human:jo", 125)
        wl = SimpleNamespace(
            ready=mock.Mock(is_set=mock.Mock(return_value=True)),
            state=SimpleNamespace(messages=[]),
            run=mock.AsyncMock(return_value=(True, "")),
            env_for=mock.Mock(return_value={}),
            register=mock.AsyncMock(),
        )

        class Sent(SteeringProvider):
            async def run_turn(inner, *args, **kwargs):
                async for event in SteeringProvider.run_turn(inner, *args, **kwargs):
                    if event.kind == "text" and event.text == "Sent.":
                        wl.state.messages.append(SimpleNamespace(
                            at=10**10, to="human:jo", sender="seg@m/sub-1", task=125, text="..."))
                    yield event

        provider = Sent(self.inst.channel_id, [
            StreamEvent("background", text="1"),
            ("steer", "w", anchor),
            StreamEvent("delivered", text="w"),
            StreamEvent("text", text="Sent."),
            StreamEvent("done", text="x", session_id="s"),
        ])
        await bot._global_semaphore.acquire()
        with mock.patch.object(bot, "worklog", wl), mock.patch.object(bot, "_worker", return_value="seg@m"), \
                mock.patch.object(bot, "get_provider", return_value=provider):
            await asyncio.wait_for(bot._run_turn(self.inst, "do the work", self.first), 3)
        bot._global_semaphore.release()
        wl.run.assert_not_awaited()

    async def steer_when_closed(self, mode, event_kind, **fake):
        """A real Claude provider with a fake CLI: steer a person's message in once the input is closed."""
        self.inst.workdir = closed_input_fake(self, **fake)
        message = RecoveryMessage(self.channel, 801, "are you there?")
        steered = []

        class Provider(ClaudeProvider):
            async def run_turn(inner, workdir, prompt, *args, **kwargs):
                async for event in ClaudeProvider.run_turn(inner, workdir, prompt, *args, **kwargs):
                    yield event
                    if event.kind == event_kind and not steered:
                        steered.append(bot._steer(self.inst, message))

        queued = mock.AsyncMock()
        await self.bot_semaphore_acquire()
        with mock.patch.object(bot, "get_provider", return_value=Provider()), \
                mock.patch.object(bot, "_process_user_message", new=queued):
            result = await asyncio.wait_for(bot._run_turn(self.inst, mode, self.first), 15)
            await asyncio.sleep(0)
        bot._global_semaphore.release()
        self.assertEqual(result, "done")
        self.assertEqual(steered, [True])
        queued.assert_awaited_once_with(self.inst, message, mock.ANY)
        self.assertEqual(queued.await_args.args[2].prompt(), "are you there?")
        self.assertNotIn(self.inst.channel_id, bot._active_turns)

    async def test_message_after_the_input_closed_is_queued_as_a_new_turn(self):
        # #2955: the process works on with its input closed, and the message cannot reach it.
        await self.steer_when_closed("linger", "status")

    async def test_message_unread_by_an_idle_agent_is_queued_as_a_new_turn(self):
        # Also proves that _steer marks a Discord message as a person's (only those end an idle process).
        await self.steer_when_closed("hang", "idle", unread_max=0.5)


if __name__ == "__main__":
    unittest.main()
