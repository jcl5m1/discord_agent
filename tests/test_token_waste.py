"""Less wasted Claude usage (#576): context guard, held no-answer mail, `wl usage`.

    .venv/bin/python -m unittest tests.test_token_waste
"""

import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import discord

from harness import bot, config, mailbatch, tokenuse, update_queue
from harness.providers.base import StreamEvent
from harness.providers.claude import context_tokens
from harness.worklog import Worklog, run_command
from tests import test_turn_segments
from tests.test_fallback import ScriptedProvider
from tests.test_update_queue import fake_turn

ME = "jo@example.com"


class TempData(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        p = mock.patch.object(mailbatch, "PATH", self.tmp / "mail_held.json")
        p.start()
        self.addCleanup(p.stop)


class LowValueTests(unittest.TestCase):
    def test_acks_fyi_and_done_notices_wait(self):
        self.assertEqual(mailbatch.low_value("a@m", "OK, understood."), "ack")
        self.assertEqual(mailbatch.low_value("a@m", "(re #5) Thanks, noted."), "ack")
        self.assertEqual(mailbatch.low_value("a@m", "FYI: the build of #5 is merged (abc123). No reply needed."), "fyi")
        self.assertEqual(mailbatch.low_value("a@m", "(re #4) #4 'fix x' done: merged abc"), "done notice")

    def test_everything_else_is_delivered(self):
        for sender, text in [
            (ME, "OK, understood."),  # a person
            ("human:dashboard", "thanks"),
            ("harness", "Check in on #9 within 5 minutes"),
            ("harness:dispatch", "Work item #9 is claimed for you"),
            ("a@m", "OK, but can you also check #7?"),  # a question
            ("a@m", "OK, please stop the build now"),  # an ask
            ("a@m", "(re #4) #4 'fix x' blocked: needs the GPU"),  # blocked: the creator may act
            ("a@m", "The localizer is at 9 GB and growing; the reconstructor holds 14 GB."),  # a report
            ("a@m", "OK. " + "x" * 300),  # long: not an ack
        ]:
            self.assertIsNone(mailbatch.low_value(sender, text), (sender, text))


class HoldTests(TempData):
    def test_hold_take_due_digest(self):
        mailbatch.hold("w@m", "a@m", "OK", now=1000.0)
        mailbatch.hold("w@m", "a@m", "OK", now=1001.0)  # the same message once
        mailbatch.hold("w@m", "b@m", "noted", now=1100.0)
        with mock.patch.object(config, "DIGEST_MIN", 30):
            self.assertEqual(mailbatch.due(now=1000.0 + 1799), [])
            self.assertEqual(mailbatch.due(now=1000.0 + 1800), ["w@m"])
        items = mailbatch.take("w@m")
        self.assertEqual([(s, t) for s, t, _ in items], [("a@m", "OK"), ("b@m", "noted")])
        self.assertEqual(mailbatch.take("w@m"), [])
        text = mailbatch.digest(items)
        self.assertTrue(text.startswith(mailbatch.HEADER))
        self.assertIn("from b@m: noted", text)
        self.assertEqual(mailbatch.digest([]), "")


class DeliverTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.inst = NS(name="pf", channel_id=1, stopped=False)
        self.channel = mock.MagicMock(spec=discord.TextChannel)
        self.channel.send = mock.AsyncMock()
        self.turns = mock.AsyncMock(return_value=True)
        for p in [
            mock.patch.object(mailbatch, "PATH", Path(tmp.name) / "held.json"),
            # A live harness update (data/update_queue.json) must not hold the test's mail.
            mock.patch.object(update_queue, "PATH", Path(tmp.name) / "update_queue.json"),
            mock.patch.object(bot, "_active_turns", {}),
            mock.patch.object(bot, "worklog", None),
            mock.patch.object(bot, "_instance_for_worker", lambda w: self.inst),
            mock.patch.object(bot.client, "get_channel", lambda cid: self.channel),
            mock.patch.object(bot, "on_message_simple", self.turns),
            mock.patch.object(config, "WORKLOG_CHANNEL_ECHO", False),
            mock.patch.object(config, "STEER_RUNNING_TURNS", True),
            mock.patch.object(config, "DIGEST_MIN", 30),
            mock.patch.dict(bot._reply_context, {}, clear=True),
        ]:
            p.start()
            self.addCleanup(p.stop)

    async def test_an_ack_to_an_idle_agent_starts_no_turn(self):
        await bot._worklog_deliver("pf@m", "a@m", "OK, understood.")
        await asyncio.sleep(0)
        self.turns.assert_not_awaited()
        self.channel.send.assert_not_called()
        self.assertEqual([t for _, t, _ in mailbatch.take("pf@m")], ["OK, understood."])

    async def test_an_ack_goes_into_a_working_turn(self):
        turn = fake_turn("pf")
        bot._active_turns[1] = turn
        await bot._worklog_deliver("pf@m", "a@m", "OK, understood.")
        self.assertEqual(len(turn["control"].sent), 1)
        self.assertEqual(mailbatch.take("pf@m"), [])

    async def test_an_ack_to_a_turn_that_only_waits_for_background_tasks_waits(self):
        bot._active_turns[1] = fake_turn("pf", background=True)
        await bot._worklog_deliver("pf@m", "a@m", "Thanks.")
        self.assertEqual(bot._active_turns[1]["control"].sent, [])
        self.assertEqual(len(mailbatch.take("pf@m")), 1)

    async def test_off_with_digest_min_0(self):
        with mock.patch.object(config, "DIGEST_MIN", 0):
            await bot._worklog_deliver("pf@m", "a@m", "OK, understood.")
            await asyncio.sleep(0)
        self.turns.assert_awaited_once()

    async def test_a_persons_mail_is_quiet_and_starts_a_turn(self):
        await bot._worklog_deliver("pf@m", ME, "(re #125) done, 11.3")
        await asyncio.sleep(0)
        self.channel.send.assert_not_called()
        self.turns.assert_awaited_once()
        prompt = self.turns.await_args.args[1]
        self.assertIn("done, 11.3", prompt)
        self.assertEqual(bot._reply_context[prompt], "-# ↩️ re #125 (your dashboard message): done, 11.3")

    async def test_digest_loop_starts_one_turn_for_due_mail(self):
        mailbatch.hold("pf@m", "a@m", "OK", now=time.time() - 3600)
        sleeps = []

        async def sleep(s):
            sleeps.append(s)
            if len(sleeps) > 1:
                raise asyncio.CancelledError

        with mock.patch.object(bot.asyncio, "sleep", sleep), mock.patch.object(bot, "_channel_locks", {}):
            with self.assertRaises(asyncio.CancelledError):
                await bot._digest_loop()
        await asyncio.sleep(0)
        self.turns.assert_awaited_once()
        self.assertTrue(self.turns.await_args.args[1].startswith(mailbatch.HEADER))
        self.assertEqual(mailbatch.take("pf@m"), [])


class TurnTests(unittest.IsolatedAsyncioTestCase):
    """_run_turn: held mail, the context line, the context guard."""

    def setUp(self):
        test_turn_segments.TurnSegmentTests.setUp(self)  # its fixtures, not its tests
        for p in [
            mock.patch.object(mailbatch, "PATH", self.root / "held.json"),
            mock.patch.object(bot, "_worker", lambda inst: "seg@m"),
            mock.patch.object(config, "CONTEXT_COMPACT_TOKENS", 200_000),
            mock.patch.dict(bot._reply_context, {}, clear=True),
            mock.patch.dict(bot._context_size, {}, clear=True),
            mock.patch.dict(bot._compact_failed, {}, clear=True),
        ]:
            p.start()
            self.addCleanup(p.stop)
        bot._rebrief.discard(self.inst.channel_id)
        self.addCleanup(bot._rebrief.discard, self.inst.channel_id)

    async def turn(self, provider, prompt="do the work"):
        await bot._global_semaphore.acquire()
        with mock.patch.object(bot, "get_provider", return_value=provider):
            result = await asyncio.wait_for(bot._run_turn(self.inst, prompt, self.first), 3)
        bot._global_semaphore.release()
        self.assertEqual(result, "done")

    async def test_held_mail_comes_with_the_next_turn(self):
        mailbatch.hold("seg@m", "a@m", "OK, understood.")
        provider = ScriptedProvider([StreamEvent("done", text="ok", session_id="s")])
        await self.turn(provider)
        prompt = provider.calls[0]["prompt"]
        self.assertIn(mailbatch.HEADER, prompt)
        self.assertIn("from a@m: OK, understood.", prompt)
        self.assertTrue(prompt.rstrip().endswith("do the work"))
        self.assertEqual(mailbatch.take("seg@m"), [])

    async def test_answer_to_quiet_person_mail_starts_with_the_context_line(self):
        bot._reply_context["mail prompt"] = "-# ↩️ re #5 (your dashboard message): ok go"
        await self.turn(ScriptedProvider([StreamEvent("done", text="Started.", session_id="s")]), "mail prompt")
        self.assertEqual(self.first.edits[-1]["content"], "-# ↩️ re #5 (your dashboard message): ok go\nStarted.")
        self.assertEqual(bot._reply_context, {})

    async def test_context_events_are_recorded(self):
        self.inst.session_id = "s"
        await self.turn(ScriptedProvider([StreamEvent("context", text="250000"),
                                          StreamEvent("done", text="ok", session_id="s")]))
        self.assertEqual(bot._context_size[17], ("s", 250000))
        self.assertEqual(bot._needs_compact(self.inst, "s"), 250000)
        self.assertEqual(bot._needs_compact(self.inst, "other"), 0)  # another session
        with mock.patch.object(config, "CONTEXT_COMPACT_TOKENS", 0):
            self.assertEqual(bot._needs_compact(self.inst, "s"), 0)

    async def test_a_big_session_is_compacted_before_the_turn(self):
        self.inst.session_id = "s"
        self.inst.brief_version = bot.BRIEF_VERSION
        bot.store.put(self.inst)
        bot._context_size[17] = ("s", 450_000)
        provider = ScriptedProvider(
            [StreamEvent("compacted", text="450000 30000"), StreamEvent("done", text="", session_id="s")],
            [StreamEvent("done", text="ok", session_id="s")])
        await self.turn(provider)
        self.assertEqual(provider.calls[0]["prompt"], bot._COMPACT_PROMPT)
        self.assertEqual(provider.calls[0]["session_id"], "s")
        self.assertTrue(provider.calls[1]["prompt"].startswith(bot._BRIEF_COMPACTED))  # the brief again
        self.assertIn(("🧹 context compacted (450k → 30k tokens)", {}), self.channel.sent)
        self.assertEqual(bot._context_size[17], ("s", 30000))
        # Once: the next turn neither compacts nor repeats the brief.
        provider = ScriptedProvider([StreamEvent("done", text="ok", session_id="s")])
        await self.turn(provider)
        self.assertEqual(provider.calls[0]["prompt"], "do the work")

    async def test_a_failed_compact_waits_before_the_next_try(self):
        self.inst.session_id = "s"
        bot._context_size[17] = ("s", 450_000)
        provider = ScriptedProvider([StreamEvent("error", text="boom")],
                                    [StreamEvent("done", text="ok", session_id="s")])
        await self.turn(provider)
        self.assertEqual(len(provider.calls), 2)
        self.assertEqual(bot._needs_compact(self.inst, "s"), 0)
        self.assertEqual(bot._needs_compact(self.inst, "s", now=time.time() + bot._COMPACT_RETRY_S + 1), 450_000)


class ProviderTests(unittest.TestCase):
    def test_context_tokens(self):
        self.assertEqual(context_tokens({"input_tokens": 2, "cache_read_input_tokens": 400_000,
                                         "cache_creation_input_tokens": 1000, "output_tokens": 50}), 401_002)
        self.assertEqual(context_tokens(None), 0)


def _entry(mid, ts, read, out=10, kind="assistant", write=0):
    return json.dumps({"type": kind, "timestamp": ts, "message": {
        "id": mid, "usage": {"input_tokens": 1, "cache_read_input_tokens": read,
                             "cache_creation_input_tokens": write, "output_tokens": out}}})


class CacheTtlTests(unittest.TestCase):
    def test_cache_env(self):
        from harness.providers.claude import ClaudeProvider
        with mock.patch.object(config, "CLAUDE_CACHE_TTL", ""), \
                mock.patch.object(config, "CLAUDE_SUBAGENT_CACHE_TTL", "1h"):
            self.assertEqual(ClaudeProvider._cache_env(), {"CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL": "1h"})
        with mock.patch.object(config, "CLAUDE_CACHE_TTL", "1h"), \
                mock.patch.object(config, "CLAUDE_SUBAGENT_CACHE_TTL", ""):
            self.assertEqual(ClaudeProvider._cache_env(), {"CLAUDE_CODE_PROMPT_CACHE_TTL": "1h"})

    def test_rewrite_and_hit_rate(self):
        self.assertTrue(tokenuse.is_rewrite((0.0, 100_000), 600.0, 10_000))
        self.assertFalse(tokenuse.is_rewrite((0.0, 100_000), 60.0, 10_000))  # no pause
        self.assertFalse(tokenuse.is_rewrite((0.0, 100_000), 600.0, 90_000))  # a cache hit
        self.assertFalse(tokenuse.is_rewrite((0.0, 5_000), 600.0, 0))  # small context
        self.assertFalse(tokenuse.is_rewrite(None, 600.0, 0))
        self.assertAlmostEqual(tokenuse.hit_rate(90, 10), 90.0)
        self.assertEqual(tokenuse.hit_rate(0, 0), 0.0)


class UsageTests(unittest.TestCase):
    def test_collect_and_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "-home-u-github-proj"
            (proj / "sess-1" / "subagents").mkdir(parents=True)
            now = time.time()
            recent = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now - 600))
            old = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now - 3 * 86400))
            (proj / "sess-1.jsonl").write_text("\n".join([
                _entry("m1", recent, 400_000), _entry("m1", recent, 400_000),  # one call, two blocks
                _entry("m2", recent, 500_000), _entry("m0", old, 900_000),
                json.dumps({"type": "user", "message": {"content": "hi"}})]) + "\n")
            (proj / "sess-1" / "subagents" / "agent-a.jsonl").write_text(_entry("s1", recent, 100_000) + "\n")
            rows = tokenuse.collect(24, {"sess-1": "pf@m"}, root=root, now=now)
            main = next(r for r in rows if r["kind"] == "main")
            self.assertEqual((main["agent"], main["calls"], main["cache_read"]), ("pf@m", 2, 900_000))
            sub = next(r for r in rows if r["kind"] == "subagents")
            self.assertEqual((sub["calls"], sub["context"]), (1, 100_001))
            text = tokenuse.report(rows, 24)
            self.assertIn("3 calls", text)
            self.assertIn("pf@m", text)
            self.assertIn("450k", text)  # the main session's average context
            summary = tokenuse.summary(rows)
            self.assertEqual(summary[0]["agent"], "pf@m")
            self.assertEqual(summary[0]["main_calls"], 2)
            self.assertIn("no Claude model calls", tokenuse.report([], 24))
            self.assertIn("cache hit 100.0%", text)

    def test_a_rewrite_after_a_pause_is_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "-p").mkdir()
            now = time.time()
            at = lambda s: time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now - s))  # noqa: E731
            (root / "-p" / "s.jsonl").write_text("\n".join([
                _entry("a", at(3000), 100_000), _entry("b", at(2990), 100_000),
                _entry("c", at(1000), 0, write=101_000)]) + "\n")
            row = tokenuse.collect(24, root=root, now=now)[0]
            self.assertEqual((row["rewrites"], row["rewrite_tokens"], row["cache_write"]), (1, 101_000, 101_000))
            self.assertIn("1 rewrites after a pause", tokenuse.report([row], 24))

    def test_wl_usage_is_a_local_command(self):
        _, ev, _ = run_command(Worklog(), ["usage", "--hours", "6"], "pf@m", set())
        self.assertEqual(ev, {"op": "usage", "by": "pf@m", "hours": 6.0})


if __name__ == "__main__":
    unittest.main()
