"""Claude usage limits: detecting one, waiting for the reset, the resume records.

    .venv/bin/python -m unittest tests.test_limits
"""

import asyncio
import json
import sys
import tempfile
import textwrap
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from harness import config, limits
from harness.providers.claude import ClaudeProvider

LIMITED_CLAUDE = r'''
import json, sys
def out(ev): print(json.dumps(ev), flush=True)
sys.stdin.readline()
out({"type": "system", "subtype": "init", "session_id": "sess-1"})
out({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 1800000000,
     "rateLimitType": "five_hour", "unifiedWindows": {"five_hour": {"status": "rejected", "resetsAt": 1800000000},
     "seven_day": {"status": "allowed", "resetsAt": 1800500000}}}, "session_id": "sess-1"})
out({"type": "result", "is_error": True, "result": "You've hit your limit · resets 9pm", "session_id": "sess-1"})
sys.stdin.read()
'''


class ParseTests(unittest.TestCase):
    def test_reset_from_text(self):
        self.assertEqual(limits.reset_from_text("Claude AI usage limit reached|1800000000"), 1800000000.0)
        now = datetime(2026, 11, 18, 20, 0).timestamp()
        at = datetime.fromtimestamp(limits.reset_from_text("You've hit your limit · resets 9pm", now))
        self.assertEqual((at.day, at.hour, at.minute), (18, 21, 0))
        at = datetime.fromtimestamp(limits.reset_from_text("resets 7:30am (America/Los_Angeles)", now))
        self.assertEqual((at.day, at.hour, at.minute), (19, 7, 30))  # tomorrow
        self.assertIsNone(limits.reset_from_text("all good"))
        self.assertTrue(limits.is_limit_text("You've hit your limit · resets 9pm"))
        self.assertFalse(limits.is_limit_text("the limit of the loop"))

    def test_token_and_credit_limit_phrases(self):
        phrases = [
            "You are out of tokens",
            "You are out of extra tokens",
            "No tokens remaining",
            "You ran out of credits",
            "Token usage limit reached",
            "Your tokens are exhausted",
            "Insufficient credits to complete this request",
            "Insufficient balance",
            "Your credit balance too low",
            "Your credit balance is too low",
        ]
        for phrase in phrases:
            with self.subTest(phrase=phrase):
                self.assertTrue(limits.is_limit_text(phrase))
        self.assertFalse(limits.is_limit_text("credit balance is healthy"))


class RecordTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = mock.patch.object(limits, "PATH", Path(tmp.name) / "usage_limit.json")
        p.start()
        self.addCleanup(p.stop)

    def test_hit_wait_and_take(self):
        now = time.time()
        at = limits.hit(now + 600, 1, "a", "build the map", now=now)
        self.assertEqual(at, now + 600 + limits.RESUME_AFTER)
        limits.hit(None, 2, "b", "other", now=now)  # unknown reset: never earlier than the known one
        self.assertEqual(limits.resume_at(now), at)
        self.assertTrue(limits.pending())
        self.assertEqual(list(limits.take(2)), [2])
        self.assertIn("build the map", limits.prompt(limits.take()[1]))
        self.assertIsNone(limits.resume_at(now))
        self.assertFalse(limits.pending())

    def test_hit_can_record_only_the_account_gate(self):
        now = time.time()
        at = limits.hit(now + 600, 1, "a", "fallback handles this", now=now, record=False)
        self.assertEqual(limits.resume_at(now), at)
        self.assertFalse(limits.pending())
        self.assertEqual(limits.take(1), {})
        self.assertIsNone(limits.resume_at(now))

    def test_take_can_consume_last_cutoff_without_clearing_gate(self):
        now = time.time()
        at = limits.hit(now + 600, 1, "a", "build the map", now=now)
        records = limits.take(1, clear_gate=False)
        self.assertEqual(records[1]["prompt"], "build the map")
        self.assertFalse(limits.pending())
        self.assertEqual(limits.resume_at(now), at)
        self.assertEqual(limits.take(1), {})
        self.assertIsNone(limits.resume_at(now))

    def test_resume_time_passed(self):
        limits.hit(time.time() - 120, 1, "a", "x")
        self.assertIsNone(limits.resume_at())
        self.assertTrue(limits.pending())  # the resumer still has to run it

    def test_gate_reports_the_reset_and_whether_it_is_known(self):
        now = time.time()
        self.assertIsNone(limits.gate(now))
        at = limits.hit(now + 600, 1, "a", "build the map", now=now)
        self.assertEqual(limits.gate(now), {"resume_at": at, "known": True})
        limits.hit(None, 2, "b", "other", now=now)  # unknown reset keeps the known one
        self.assertEqual(limits.gate(now), {"resume_at": at, "known": True})
        self.assertIsNone(limits.gate(at + 1))  # the gate has ended
        limits.take()
        limits.hit(None, 1, "a", "x", now=now)
        self.assertEqual(limits.gate(now), {"resume_at": now + limits.RETRY_UNKNOWN, "known": False})


class AuthTests(unittest.TestCase):
    """An expired sign-in (#1371): each turn fails until a person signs in again."""

    ARCADE = ("Failed to authenticate: this login reached its time limit and cannot be renewed. Run "
              "`claude auth login` to sign in again, or use `claude setup-token` and set CLAUDE_CODE_OAUTH_TOKEN "
              "for unattended jobs")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = mock.patch.object(limits, "PATH", Path(tmp.name) / "usage_limit.json")
        p.start()
        self.addCleanup(p.stop)

    def test_auth_text(self):
        for text in (self.ARCADE, "Invalid API key · Please run /login", "OAuth token has expired",
                     'API Error: 401 {"type":"error","error":{"type":"authentication_error"}}'):
            with self.subTest(text=text):
                self.assertTrue(limits.is_auth_text(text))
        for text in ("Claude AI usage limit reached|1760000000", "session not found", ""):
            with self.subTest(text=text):
                self.assertFalse(limits.is_auth_text(text))

    def test_hit_holds_until_a_turn_works_or_the_retry_time(self):
        now = time.time()
        self.assertIsNone(limits.signed_out("claude", now))
        self.assertTrue(limits.hit_auth("claude", self.ARCADE, now))
        self.assertFalse(limits.hit_auth("claude", self.ARCADE, now + 60))  # the same failure, not a new one
        rec = limits.signed_out("claude", now + 120)
        self.assertEqual((rec["since"], rec["at"]), (now, now + 60))
        self.assertIsNone(limits.signed_out("kimi", now))
        # One turn tries again AUTH_RETRY after the last failure (a sign-in in a terminal tells the harness nothing).
        self.assertIsNone(limits.signed_out("claude", now + 60 + limits.AUTH_RETRY))
        self.assertTrue(limits.clear_auth("claude"))
        self.assertFalse(limits.clear_auth("claude"))
        self.assertIsNone(limits.signed_out("claude", now + 120))
        # The usage-limit records do not touch it.
        limits.hit_auth("claude", self.ARCADE, now)
        limits.hit(now + 600, 1, "a", "x", now=now)
        limits.take()
        self.assertIsNotNone(limits.signed_out("claude", now))


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    def test_fable_alias_selects_fable_5_2(self):
        provider = ClaudeProvider()
        self.assertEqual(provider.resolve_model("fable"), "claude-fable-5-2")
        cmd = provider._build_cmd(None, "fable")
        self.assertEqual(cmd[cmd.index("--model") + 1], "claude-fable-5-2")

    async def test_rejected_rate_limit_becomes_a_limit_event(self):
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d) / "claude"
            fake.write_text("#!" + sys.executable + "\n" + textwrap.dedent(LIMITED_CLAUDE))
            fake.chmod(0o755)
            with mock.patch.object(config, "CLAUDE_BIN", str(fake)), mock.patch.object(config, "STEER_HOLD", 0):
                events = [e async for e in ClaudeProvider().run_turn(d, "go", None, "haiku")]
        last = events[-1]
        self.assertEqual((last.kind, last.reset_at, last.session_id), ("limit", 1800000000.0, "sess-1"))
        self.assertIn("hit your limit", last.text)

    async def test_limit_error_on_stderr_becomes_a_limit_event(self):
        script = '''
import json, sys
sys.stdin.readline()
print(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-stderr"}), flush=True)
sys.stderr.write("You are out of tokens")
sys.exit(1)
'''
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d) / "claude"
            fake.write_text("#!" + sys.executable + "\n" + textwrap.dedent(script))
            fake.chmod(0o755)
            with mock.patch.object(config, "CLAUDE_BIN", str(fake)), mock.patch.object(config, "STEER_HOLD", 0):
                events = [e async for e in ClaudeProvider().run_turn(d, "go", None, "haiku")]
        self.assertEqual(events[-1].kind, "limit")
        self.assertEqual(events[-1].session_id, "sess-stderr")
        self.assertIn("out of tokens", events[-1].text)


class ClearGateTests(unittest.TestCase):
    """#1779: a sign-in clears the provider's own gate and keeps the cut-off turns."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = mock.patch.object(limits, "PATH", Path(tmp.name) / "usage_limit.json")
        p.start()
        self.addCleanup(p.stop)

    def test_clear_gate_per_provider(self):
        now = time.time()
        limits.hit(now + 3600, 1, "a", "cut off", now=now)
        limits.hit_model("claude-opus", now + 3600, now)
        limits.hit_provider("kimi", now + 3600, now)
        self.assertTrue(limits.clear_gate("claude"))
        self.assertIsNone(limits.resume_at())
        self.assertIsNone(limits.model_resume_at("claude-opus"))
        self.assertIsNotNone(limits.provider_resume_at("kimi"), "another provider's gate stays")
        self.assertEqual(list(limits.due()), [1], "the cut-off turn is due now")
        self.assertTrue(limits.clear_gate("kimi"))
        self.assertFalse(limits.clear_gate("kimi"))

    def test_offered_event_is_kept(self):
        self.assertIsNone(limits.offered("claude"))
        limits.set_offered("claude", "limit:123")
        self.assertEqual(limits.offered("claude"), "limit:123")


if __name__ == "__main__":
    unittest.main()
