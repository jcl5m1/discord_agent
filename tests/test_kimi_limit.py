"""Kimi usage limits: a failed turn with a full usage window is a limit, not a crash.

kimi 2.9 fails every prompt with "Prompt turn ended with reason: failed" when its
weekly quota is used up. The provider then asks the usage API; a full window gives
a "limit" event. The session is kept, the turn waits for the reset (or runs on the
fallback), and the coordinator gives the agent no work meanwhile.

    .venv/bin/python -m unittest tests.test_kimi_limit
"""

import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from harness import bot, config, coordinator, limits, logins
from harness.instances import Instance
from harness.providers import kimi
from harness.providers.base import StreamEvent
from tests import test_stall_recovery
from tests.test_fallback import FakeStatus, ScriptedProvider, done
from tests.test_stall_recovery import StatusChannel, TurnScriptProvider

FAILED = "error: failed to run prompt: Prompt turn ended with reason: failed\nSee log: /tmp/kimi-code.log"
RESET_ISO = "2026-12-06T00:14:35Z"
RESET = 1796516075.0  # RESET_ISO as unix time


def usage(weekly: float, five_hour: float = 0.003) -> dict:
    return {"quota": {"usages": {
        "limit5h": {"usedRatio": five_hour, "resetAt": "2026-12-05T05:14:35Z"},
        "limit7d": {"usedRatio": weekly, "resetAt": RESET_ISO},
    }}}


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        fake = Path(self.tmp.name) / "kimi"
        fake.write_text(f"#!{sys.executable}\nimport sys\nsys.stderr.write({FAILED!r})\nsys.exit(1)\n")
        fake.chmod(0o755)
        for patch in (mock.patch.object(config, "KIMI_BIN", str(fake)),
                      mock.patch.object(config, "KIMI_CONFIG", str(Path(self.tmp.name) / "config.toml")),
                      mock.patch.object(kimi, "_usage_cache", None)):
            patch.start()
            self.addCleanup(patch.stop)

    async def turn(self, data=None, error=None, delay=0.0):
        calls = []

        async def usage_data(self_):
            calls.append(1)
            await asyncio.sleep(delay)
            if error:
                raise error
            return data

        with mock.patch.object(kimi.KimiProvider, "usage_data", usage_data):
            events = [e async for e in kimi.KimiProvider().run_turn(self.tmp.name, "go", "session_keep")]
        return events[-1], calls

    def test_full_window_parse(self):
        self.assertEqual(kimi.full_window(usage(1.0)), ("weekly", RESET))
        self.assertIsNone(kimi.full_window(usage(0.5)))
        both = kimi.full_window(usage(1.0, five_hour=1.0))
        self.assertEqual(both, ("weekly", RESET))  # the later reset wins
        self.assertTrue(kimi.limit_text("weekly", RESET).startswith("kimi weekly limit reached, resets 2026-12-0"))

    async def test_failed_turn_with_full_weekly_window_is_a_limit(self):
        last, calls = await self.turn(usage(1.0))
        self.assertEqual(last.kind, "limit")
        self.assertEqual(last.reset_at, RESET)
        self.assertEqual(last.session_id, "session_keep")
        self.assertIn("kimi weekly limit reached", last.text)
        # A second failure within USAGE_CACHE uses the cached answer.
        last, calls2 = await self.turn(usage(0.0))
        self.assertEqual((last.kind, len(calls2)), ("limit", 0))

    async def test_failed_turn_with_quota_left_is_an_error(self):
        last, calls = await self.turn(usage(0.003))
        self.assertEqual(last.kind, "error")
        self.assertIn("Prompt turn ended with reason: failed", last.text)
        self.assertEqual(len(calls), 1)

    async def test_usage_check_is_time_boxed(self):
        with mock.patch.object(kimi, "USAGE_CHECK_TIMEOUT", 0.05):
            last, _ = await self.turn(usage(1.0), delay=5)
        self.assertEqual(last.kind, "error")
        last, _ = await self.turn(error=RuntimeError("no web"))
        self.assertEqual(last.kind, "error")
        self.assertIsNone(kimi._usage_cache)  # failures are not cached


def kimi_limit(reset_at, session_id="kimi-session"):
    return [StreamEvent("limit", text="kimi weekly limit reached, resets soon",
                        session_id=session_id, reset_at=reset_at)]


class BotTests(test_stall_recovery.StallRecoveryTests):
    """The bot side, on the StallRecoveryTests harness (fake Discord, temp state)."""

    async def test_kimi_limit_keeps_the_session_and_holds_the_turn(self):
        inst = self.instance(provider="kimi", session_id="kimi-session")
        reset = time.time() + 3600
        provider = TurnScriptProvider(kimi_limit(reset))

        _, status = await self.recover(inst, {"kimi": provider})

        self.assertEqual(len(provider.calls), 1, "a limit is not retried as a crash")
        self.assertEqual(inst.session_id, "kimi-session")
        self.assertEqual(limits.provider_resume_at("kimi"), reset + limits.RESUME_AFTER)
        self.assertIsNone(limits.resume_at(), "the Claude account gate is untouched")
        note = status.edits[-1]["content"]
        self.assertIn("kimi weekly limit reached; this agent waits until", note)
        self.assertIn("/model", note)
        self.assertNotIn("fresh session", note)
        self.assertTrue(limits.pending())
        self.assertEqual(limits._load()["channels"][str(inst.channel_id)]["provider"], "kimi")
        self.assertEqual(limits.due(), {}, "the record waits for the kimi reset")
        bot._start_limit_resumer.assert_called()
        self.assertEqual(coordinator.agent_state(inst, None, False, time.time(), 0, 0)[0], "limit")

    async def test_message_during_kimi_limit_waits_then_runs_on_the_same_session(self):
        inst = self.instance(provider="kimi", session_id="kimi-session")
        limits.hit(time.time() - limits.RESUME_AFTER + 0.2, inst.channel_id, inst.name, "the cut-off request",
                   provider="kimi")
        provider = TurnScriptProvider(done("after reset", "kimi-session"))
        channel = StatusChannel()
        status = FakeStatus(channel)
        with mock.patch.object(bot, "get_provider", side_effect={"kimi": provider}.__getitem__):
            await asyncio.wait_for(bot._run_turn_recovering(inst, "newer message", status), 5)

        self.assertIn("Waiting for the kimi usage limit", status.edits[0]["content"])
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(provider.calls[0]["session_id"], "kimi-session")
        prompt = provider.calls[0]["prompt"]
        self.assertIn("The kimi usage limit stopped your last turn", prompt)
        self.assertIn("the cut-off request", prompt)
        self.assertIn("newer message", prompt)
        self.assertFalse(limits.pending())

    async def test_kimi_limit_uses_the_configured_fallback(self):
        inst = self.instance(provider="kimi", session_id="kimi-session", secondary_provider="claude")
        kimi_p = TurnScriptProvider(kimi_limit(time.time() + 3600))
        claude = ScriptedProvider(done("claude did it", "claude-session"))

        await self.recover(inst, {"kimi": kimi_p, "claude": claude})

        self.assertEqual(len(claude.calls), 1)
        self.assertIn("[automatic model fallback] The primary kimi subscription", claude.calls[0]["prompt"])
        self.assertEqual(inst.session_id, "kimi-session")
        self.assertEqual(inst.secondary_session_id, "claude-session")
        self.assertFalse(limits.pending(), "the fallback ran it: nothing to resume")
        self.assertTrue(coordinator.use_secondary(inst))
        self.assertEqual(coordinator.agent_state(inst, None, False, time.time(), 0, 0)[0], "idle")
        # The next message starts on the fallback directly.
        kimi_p2 = TurnScriptProvider()
        claude2 = ScriptedProvider(done("again", "claude-session"))
        await self.recover(inst, {"kimi": kimi_p2, "claude": claude2})
        self.assertEqual((len(kimi_p2.calls), len(claude2.calls)), (0, 1))

    async def test_limited_secondary_does_not_set_the_claude_gate(self):
        inst = self.instance(session_id="claude-session")  # claude primary, kimi secondary
        limits._save({"resume_at": time.time() + 600, "known": True})
        gate = limits.resume_at()
        kimi_p = TurnScriptProvider(kimi_limit(time.time() + 86400))

        await self.recover(inst, {"kimi": kimi_p, "claude": TurnScriptProvider()})

        self.assertEqual(limits.resume_at(), gate, "kimi's weekly reset does not extend Claude's gate")
        self.assertIsNotNone(limits.provider_resume_at("kimi"))
        self.assertFalse(coordinator.use_secondary(inst), "a limited secondary is no fallback")
        self.assertEqual(limits._load()["channels"][str(inst.channel_id)]["provider"], "claude")

    async def test_kimi_failure_without_limit_is_a_crash_and_keeps_the_session(self):
        inst = self.instance(provider="kimi", session_id="kimi-session")
        provider = TurnScriptProvider([StreamEvent("error", text=FAILED)], [StreamEvent("error", text=FAILED)])

        channel, status = await self.recover(inst, {"kimi": provider})

        self.assertEqual(len(provider.calls), 2, "retried once on the same session")
        self.assertEqual(provider.calls[1]["session_id"], "kimi-session")
        self.assertEqual(inst.session_id, "kimi-session", "no fresh session for an error that names no broken session")
        self.assertFalse(any("fresh session" in (c or "") for c, _ in channel.sent))
        last = channel.statuses[-1].edits[-1]
        self.assertIn("Session `kimi-session` is kept", last["content"])
        self.assertIsInstance(last["view"], bot.SessionInUseView)

    async def test_broken_session_crash_starts_a_fresh_session(self):
        inst = self.instance(provider="kimi", session_id="kimi-session")
        broken = "error: session kimi-session not found"
        provider = TurnScriptProvider([StreamEvent("error", text=broken)], [StreamEvent("error", text=broken)],
                                      done("fresh reply", "new-session"))

        channel, _ = await self.recover(inst, {"kimi": provider})

        self.assertEqual([c["session_id"] for c in provider.calls], ["kimi-session", "kimi-session", None])
        self.assertEqual(inst.session_id, "new-session")
        self.assertTrue(any("fresh session" in (c or "") for c, _ in channel.sent))


# Keep the inherited stall tests out of this module's run (they run in test_stall_recovery).
for _name in [n for n in vars(test_stall_recovery.StallRecoveryTests) if n.startswith("test_")]:
    setattr(BotTests, _name, None)


class ResumerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = mock.patch.object(limits, "PATH", Path(tmp.name) / "usage_limit.json")
        p.start()
        self.addCleanup(p.stop)

    def test_records_wait_for_their_own_provider(self):
        now = time.time()
        limits.hit(now + 3600, 1, "k", "kimi work", now=now, provider="kimi")
        limits.hit(now - 600, 2, "c", "claude work", now=now)  # Claude's gate has ended
        self.assertEqual(list(limits.due(now)), [2])
        self.assertEqual(limits.next_due(now), now + 3600 + limits.RESUME_AFTER)
        later = now + 3600 + limits.RESUME_AFTER + 1
        self.assertEqual(list(limits.due(later)), [1])
        self.assertFalse(limits.pending())

    async def test_resumer_resumes_after_the_kimi_reset(self):
        now = time.time()
        limits.hit(now - limits.RESUME_AFTER + 0.3, 5, "k", "kimi work", now=now, provider="kimi")
        inst = Instance(channel_id=5, name="k", provider="kimi", workdir="/x")
        channel = mock.MagicMock(spec=bot.discord.TextChannel)
        channel.send = mock.AsyncMock()
        ran = []

        async def run(ch, prompt):
            ran.append(prompt)

        with mock.patch.object(bot, "store", mock.MagicMock(get=lambda cid: inst)), \
                mock.patch.object(bot.client, "get_channel", return_value=channel), \
                mock.patch.object(bot, "on_message_simple", run):
            await asyncio.wait_for(bot._limit_resumer(), 5)
            await asyncio.sleep(0)
        self.assertIn("The kimi usage limit has reset", channel.send.call_args.args[0])
        self.assertEqual(len(ran), 1)
        self.assertIn("kimi work", ran[0])


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for p in (mock.patch.object(limits, "PATH", Path(tmp.name) / "usage_limit.json"),
                  mock.patch.object(config, "AUTO_FALLBACK", True),
                  mock.patch.object(config, "SECONDARY_PROVIDER", "kimi")):
            p.start()
            self.addCleanup(p.stop)

    def test_limited_kimi_agent_gets_no_dispatch(self):
        now = time.time()
        inst = Instance(channel_id=1, name="sim", provider="kimi", workdir="/x")
        self.assertEqual(coordinator.agent_state(inst, None, False, now - 60, 0, now - 3600, now)[0], "idle")
        limits.hit_provider("kimi", now + 3600, now)
        state, idle = coordinator.agent_state(inst, None, False, now - 60, 0, now - 3600, now)
        self.assertEqual(state, "limit")
        agent = coordinator.AgentStatus("sim@m", state, idle)
        self.assertFalse(coordinator.candidate(agent, 0))
        # A Claude limit does not hold a kimi agent.
        limits.hit_provider("kimi", now - 3600, now)
        limits._save({**limits._load(), "resume_at": now + 3600})
        self.assertEqual(coordinator.agent_state(inst, None, False, now - 60, 0, now - 3600, now)[0], "idle")


class LoginTests(unittest.IsolatedAsyncioTestCase):
    async def test_api_key_override_is_named(self):
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d) / "claude"
            out = json.dumps({"loggedIn": True, "authMethod": "api_key", "apiKeySource": "ANTHROPIC_API_KEY"})
            fake.write_text(f"#!{sys.executable}\nprint({out!r})\n")
            fake.chmod(0o755)
            with mock.patch.object(config, "CLAUDE_BIN", str(fake)), \
                    mock.patch.object(config, "ALLOW_AGENT_API_KEYS", False):
                st = await logins.status("claude")
        self.assertFalse(st.subscription)
        self.assertIn("ANTHROPIC_API_KEY", st.detail)
        self.assertIn("overrides the subscription login", st.detail)
        self.assertIn("ALLOW_AGENT_API_KEYS", st.detail)


if __name__ == "__main__":
    unittest.main()
