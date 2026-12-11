"""Fault injection for harness recovery (#193): the cases the other recovery tests
do not cover yet.

    .venv/bin/python -m unittest tests.test_fault_injection

Covered elsewhere (and not repeated here): provider silence and its retry limit
(test_stall_recovery), Discord 429 and timeouts during response cleanup
(test_discord_recovery), restart during an active turn and its resume limit
(test_resume), CLI process-tree cleanup (test_stall_recovery, test_interrupt),
ready-but-waiting work in `wl status` (test_worklog BusyStatusTests), and the
Windows task restart (test_setup_ps1, checked live on arcade-rtx5070 in #192).
"""

import asyncio
import time
import unittest
from unittest import mock

from harness import bot, limits
from harness.providers.base import StreamEvent
from tests.test_fallback import FakeStatus, done
from tests import test_stall_recovery as stall
from tests.test_stall_recovery import StatusChannel, TurnScriptProvider


class FaultInjectionTests(unittest.IsolatedAsyncioTestCase):
    # The same isolated harness as the stall tests (tiny AGENT_STALL_AFTER, temp store).
    setUp = stall.StallRecoveryTests.setUp
    kill_spawned = stall.StallRecoveryTests.kill_spawned
    instance = stall.StallRecoveryTests.instance
    recover = stall.StallRecoveryTests.recover
    run_direct = stall.StallRecoveryTests.run_direct

    # ------------------------------------------------------ lost tool completion
    async def test_tool_started_but_never_completed_gets_one_continuation(self):
        """A tool starts and its result never comes: the stall limit still fires (an
        open tool does not hold the turn forever), and the turn is not a "crash"."""
        inst = self.instance(session_id="s-old")
        gate = asyncio.Event()
        provider = TurnScriptProvider(
            [StreamEvent("session", session_id="s-live"), StreamEvent("status", text="Bash: make build"),
             gate.wait()],
            done("build finished", "s-live"),
        )

        channel, _ = await self.recover(inst, {"claude": provider})

        self.assertEqual(len(provider.calls), 2)
        self.assertEqual(provider.closed, 2, "the hung CLI is closed before the continuation")
        self.assertEqual(provider.calls[1]["session_id"], "s-live")
        self.assertIn("[provider stall]", provider.calls[1]["prompt"])
        self.assertNotIn("crashed", " ".join(str(e.get("content", "")) for s in channel.statuses for e in s.edits))

    async def test_tool_hangs_twice_stops_with_help_not_a_loop(self):
        inst = self.instance(session_id="s1")
        gate = asyncio.Event()
        provider = TurnScriptProvider(
            [StreamEvent("status", text="Bash: sleep forever"), gate.wait()],
            [StreamEvent("status", text="Bash: sleep forever"), gate.wait()],
        )

        channel, _ = await self.recover(inst, {"claude": provider})

        self.assertEqual(len(provider.calls), 2, "exactly one automatic retry")
        help_text = channel.statuses[0].edits[-1]["content"]
        self.assertIn("No more automatic retries", help_text)
        self.assertIn("Session `s1` is preserved", help_text)

    # ------------------------------------------------------ expired sign-in (#1371)
    async def test_expired_sign_in_is_not_retried_and_stops_dispatches_until_a_turn_works(self):
        """12-11 arcade-rtx5070: the Claude sign-in expired. Each dispatch turn failed at once and the
        agent stayed "idle", so the dispatcher used up its retries. Now the failure marks the provider
        signed out (coordinator state "login": no dispatch), the turn is not retried as a crash, and
        the notice tells the person how to sign in. A later turn that works clears it."""
        inst = self.instance(session_id="s1")
        error = ("Failed to authenticate: this login reached its time limit and cannot be renewed. Run "
                 "`claude auth login` to sign in again")
        provider = TurnScriptProvider([StreamEvent("error", text=error)], done("ok", "s1"))

        _, status = await self.recover(inst, {"claude": provider})

        self.assertEqual(len(provider.calls), 1, "no crash retry and no fresh session: only a sign-in helps")
        self.assertEqual(inst.session_id, "s1")
        notice = status.edits[-1]["content"]
        self.assertIn("not signed in", notice)
        self.assertIn("/login", notice)
        self.assertIsNotNone(limits.signed_out("claude"))
        self.assertEqual(bot.coordinator.agent_state(inst, None, False, None, time.time() - 60, 0)[0], "login")

        await self.recover(inst, {"claude": provider})  # a user message: this turn works
        self.assertIsNone(limits.signed_out("claude"))

    # ------------------------------------------------------ session in use
    async def test_session_in_use_is_an_error_with_recovery_buttons_not_a_crash_retry(self):
        inst = self.instance(provider="kimi", session_id="busy-session")
        error = "Session busy-session is in use by another kimi process"
        provider = TurnScriptProvider([StreamEvent("error", text=error)])

        with mock.patch.object(bot, "get_provider", return_value=provider):
            status = FakeStatus(StatusChannel())
            result = await asyncio.wait_for(bot._run_turn(inst, "hello", status), 3)

        self.assertEqual(result, "error", "an in-use session is not retried as a crash")
        self.assertEqual(len(provider.calls), 1)
        last = status.edits[-1]
        self.assertIn("still has this session open", last["content"])
        self.assertIsInstance(last["view"], bot.SessionInUseView)
        self.assertEqual(inst.session_id, "busy-session", "the session is kept until the user chooses")

    async def test_session_in_use_buttons_act_once_and_fresh_clears_the_session(self):
        inst = self.instance(provider="kimi", session_id="busy-session", fallback_handoff="partial")
        sent = []

        async def resend(channel, prompt):
            sent.append(prompt)

        def interaction():
            response = mock.Mock()
            response.edit_message = mock.AsyncMock()
            response.send_message = mock.AsyncMock()
            return mock.Mock(response=response, message=mock.Mock(content="❌ in use"), channel=mock.Mock())

        with mock.patch.object(bot, "on_message_simple", side_effect=resend):
            view = bot.SessionInUseView(inst, "build the feature")
            first, second = interaction(), interaction()
            await view._retry(first, fresh=True)
            await view._retry(second, fresh=False)
            await asyncio.sleep(0)

        self.assertIsNone(bot.store.get(inst.channel_id).session_id)
        self.assertIsNone(bot.store.get(inst.channel_id).fallback_handoff)
        self.assertEqual(sent, ["build the feature"], "the prompt is sent again exactly once")
        self.assertIn("Started a fresh session", first.response.edit_message.call_args.kwargs["content"])
        second.response.send_message.assert_awaited_once_with("Already handled.", ephemeral=True)

    async def test_session_in_use_retry_keeps_the_session(self):
        inst = self.instance(provider="kimi", session_id="busy-session")
        with mock.patch.object(bot, "on_message_simple", new=mock.AsyncMock()) as resend:
            view = bot.SessionInUseView(inst, "again")
            response = mock.Mock(edit_message=mock.AsyncMock())
            await view._retry(mock.Mock(response=response, message=mock.Mock(content="x"), channel="ch"),
                              fresh=False)
            await asyncio.sleep(0)
        self.assertEqual(bot.store.get(inst.channel_id).session_id, "busy-session")
        resend.assert_awaited_once_with("ch", "again")


if __name__ == "__main__":
    unittest.main()
