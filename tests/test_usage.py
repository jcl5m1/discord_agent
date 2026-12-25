"""Provider usage sampling: parsing quota reports, storing them, the 24h estimate.

    .venv/bin/python -m unittest tests.test_usage
"""

import asyncio
import json
import tempfile
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from harness import bot, limits, usage
from harness.instances import Instance, InstanceManager
from harness.worklog import Worklog
from harness.worklog_dashboard import page
from harness.worklog_service import WorklogService

CLAUDE_REPORT = """\
You are currently using your subscription to power your Claude Code usage

Current session: 42% used · resets 3pm (America/Los_Angeles)
Current week (all models): 87% used · resets Dec 3, 3pm (America/Los_Angeles)
Current week (Fable): 1.5% used · resets Dec 3, 3pm (America/Los_Angeles)

What's contributing to your usage?
Last 24h · 952 requests · 4 sessions
  75%  Start fresh when you switch tasks · run /clear
"""

KIMI_REPORT = ("5-hour window: 12.3% used, resets 2026-12-01T15:00:00Z\n"
               "Weekly: 45.0% used, resets 2026-12-07T00:00:00Z")

try:
    from zoneinfo import ZoneInfo
    PT = ZoneInfo("America/Los_Angeles")
except Exception:
    PT = None


class ParseTests(unittest.TestCase):
    def test_claude_report(self):
        now = datetime(2026, 12, 1, 10, 0).timestamp()
        windows = usage.parse_windows(CLAUDE_REPORT, now)
        self.assertEqual([(w["label"], w["used_pct"]) for w in windows], [
            ("Current session", 42.0), ("Current week (all models)", 87.0), ("Current week (Fable)", 1.5),
        ])
        self.assertEqual(windows[1]["resets"], "Dec 3, 3pm (America/Los_Angeles)")
        # The bare clock time falls back to the local-time parser: today at 3pm.
        session_reset = datetime.fromtimestamp(windows[0]["resets_at"])
        self.assertEqual((session_reset.day, session_reset.hour), (1, 15))

    @unittest.skipIf(PT is None, "no tzdata on this machine")
    def test_claude_reset_uses_the_named_zone(self):
        now = datetime(2026, 12, 1, 10, 0, tzinfo=PT).timestamp()
        windows = usage.parse_windows(CLAUDE_REPORT, now)
        self.assertEqual(windows[1]["resets_at"], datetime(2026, 12, 3, 15, 0, tzinfo=PT).timestamp())

    def test_claude_reset_rolls_into_the_next_year(self):
        now = datetime(2026, 12, 30, 10, 0).timestamp()
        windows = usage.parse_windows("Current week (all models): 5% used · resets Jan 2, 3pm", now)
        self.assertEqual(datetime.fromtimestamp(windows[0]["resets_at"]).year, 2027)

    def test_kimi_report(self):
        windows = usage.parse_windows(KIMI_REPORT)
        self.assertEqual([(w["label"], w["used_pct"]) for w in windows],
                         [("5-hour window", 12.3), ("Weekly", 45.0)])
        self.assertEqual(windows[0]["resets_at"], datetime.fromisoformat("2026-12-01T15:00:00+00:00").timestamp())

    def test_unparsed_lines_are_ignored(self):
        self.assertEqual(usage.parse_windows("no quota data\njust text: nothing"), [])
        self.assertEqual(usage.parse_windows(""), [])


class StorageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "usage_samples.jsonl"
        p = mock.patch.object(usage, "PATH", self.path)
        p.start()
        self.addCleanup(p.stop)

    def test_record_and_samples(self):
        usage.record("claude", "Current session: 42% used", now=1000.0)
        usage.record("kimi", KIMI_REPORT, now=2000.0)
        found = usage.samples()
        self.assertEqual([s["provider"] for s in found], ["claude", "kimi"])
        self.assertEqual(found[0]["windows"][0]["used_pct"], 42.0)
        self.assertEqual([s["provider"] for s in usage.samples("kimi")], ["kimi"])
        self.assertEqual([s["provider"] for s in usage.samples(since=1500.0)], ["kimi"])

    def test_record_prunes_old_samples_and_keeps_the_error(self):
        self.path.write_text(json.dumps({"ts": 1000.0, "provider": "old", "windows": []}) + "\n")
        sample = usage.record("claude", "", now=1000.0 + 8 * 86400, error="boom")
        self.assertEqual(sample["error"], "boom")
        self.assertEqual([s["provider"] for s in usage.samples()], ["claude"])


class EstimateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = mock.patch.object(usage, "PATH", Path(tmp.name) / "usage_samples.jsonl")
        p.start()
        self.addCleanup(p.stop)
        self.now = 1_800_000_000.0

    def record(self, pct, hours_ago):
        usage.record("claude", f"Current session: {pct}% used", now=self.now - hours_ago * 3600)

    def test_extrapolates_the_rise(self):
        self.record(20, 4)
        self.record(30, 2)
        self.record(40, 0)
        est = usage.estimate("claude", "Current session", self.now)
        self.assertEqual(est["rate_ph"], 5.0)
        self.assertEqual(est["at"], self.now + 12 * 3600)  # 60% left at 5%/h

    def test_a_reset_drops_the_earlier_points(self):
        self.record(80, 4)
        self.record(90, 3)
        self.record(10, 2)  # the window reset here
        self.record(20, 0)
        est = usage.estimate("claude", "Current session", self.now)
        self.assertEqual(est["rate_ph"], 5.0)
        self.assertEqual(est["at"], self.now + 16 * 3600)

    def test_insufficient_or_flat_data_gives_no_estimate(self):
        self.assertIsNone(usage.estimate("claude", "Current session", self.now))
        self.record(40, 1)
        self.assertIsNone(usage.estimate("claude", "Current session", self.now))
        self.record(40, 0)
        self.assertIsNone(usage.estimate("claude", "Current session", self.now))

    def test_summaries_add_the_estimate_to_the_latest_sample(self):
        self.record(20, 4)
        self.record(40, 0)
        usage.record("kimi", KIMI_REPORT, now=self.now)
        summaries = {s["provider"]: s for s in usage.provider_summaries(self.now)}
        window = summaries["claude"]["windows"][0]
        self.assertEqual((window["label"], window["used_pct"]), ("Current session", 40.0))
        self.assertEqual(window["limit_at"], self.now + 12 * 3600)
        kimi_window = summaries["kimi"]["windows"][0]
        self.assertIsNone(kimi_window["limit_at"])  # one sample: no estimate
        self.assertEqual(summaries["kimi"]["sampled_at"], self.now)

    def test_summaries_show_errors_and_unparsed_reports(self):
        usage.record("muse", "some unparsed muse output", now=self.now)
        usage.record("kimi", "", now=self.now, error="kimi web failed")
        summaries = {s["provider"]: s for s in usage.provider_summaries(self.now)}
        self.assertEqual(summaries["kimi"]["error"], "kimi web failed")
        self.assertEqual(summaries["muse"]["raw"], "some unparsed muse output")


class DashboardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patches = [
            mock.patch.object(usage, "PATH", self.root / "usage_samples.jsonl"),
            mock.patch.object(limits, "PATH", self.root / "usage_limit.json"),
            mock.patch.object(bot, "store", InstanceManager(self.root / "instances.json")),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_dashboard_usage_reports_models_fallback_gate_and_providers(self):
        bot.store._instances[1] = Instance(1, "Zed", "claude", self.root.as_posix(), model="opus")
        bot.store._instances[2] = Instance(2, "Ann", "kimi", self.root.as_posix())
        usage.record("claude", CLAUDE_REPORT, now=1000.0)
        limits.hit(1800000000.0, 1, "Zed", "work", now=1000.0)
        with mock.patch.object(usage.time, "time", return_value=1000.0), \
                mock.patch.object(limits.time, "time", return_value=1000.0):
            data = bot._dashboard_usage()
        self.assertEqual(data["gate"], {"resume_at": 1800000000.0 + limits.RESUME_AFTER, "known": True})
        by_name = {i["name"]: i for i in data["instances"]}
        self.assertEqual(by_name["Ann"]["provider"], "kimi")
        self.assertFalse(by_name["Ann"]["fallback"])
        zed = by_name["Zed"]
        self.assertEqual((zed["provider"], zed["model"]), ("claude", "claude-opus-5-5"))
        self.assertTrue(zed["fallback"])
        self.assertTrue(zed["secondary"].startswith("kimi/"))
        self.assertEqual(data["providers"][0]["provider"], "claude")
        self.assertEqual(data["providers"][0]["windows"][1]["used_pct"], 87.0)

    def test_dashboard_usage_without_a_gate_has_no_fallback(self):
        bot.store._instances[1] = Instance(1, "Zed", "claude", self.root.as_posix())
        data = bot._dashboard_usage()
        self.assertIsNone(data["gate"])
        self.assertFalse(data["instances"][0]["fallback"])

    async def test_state_includes_usage_when_the_bot_reports_it(self):
        service = WorklogService.__new__(WorklogService)
        service.state = Worklog()
        service.machine = "m"
        service.token = "t"
        service.usage = lambda: {"gate": None, "instances": [], "providers": []}
        request = types.SimpleNamespace(headers={"X-Worklog-Token": "t"}, query={})
        response = await service._dashboard_state(request)
        self.assertEqual(response.status, 200)
        data = json.loads(response.body)
        self.assertEqual(data["usage"], {"gate": None, "instances": [], "providers": []})
        service.usage = None
        response = await service._dashboard_state(request)
        self.assertNotIn("usage", json.loads(response.body))

    def test_page_has_the_models_and_usage_section(self):
        html = page()
        self.assertIn('<details id="side-usage" class="side-section">', html)
        self.assertIn('id="usage-count"', html)
        self.assertIn('id="usage-line"', html)
        self.assertIn("Models &amp; usage", html)
        self.assertIn("function renderUsage(usage)", html)
        self.assertIn("renderUsage(data.usage || null);", html)
        self.assertIn("['usage', 'leases', 'history']", html)
        self.assertNotIn('id="side-workers"', html)  # the charts over time replace the old panel
        self.assertLess(html.index('id="side-usage"'), html.index('id="side-leases"'))


class StallWaitTests(unittest.TestCase):
    """While the disks stall, the usage sample waits, at most STALL_MAX_WAIT (#2112)."""

    def test_waits_during_a_stall_up_to_the_limit(self):
        now = 1_000_000.0
        self.assertFalse(usage.wait_for_stall(False, None, now))
        self.assertTrue(usage.wait_for_stall(True, None, now))
        self.assertTrue(usage.wait_for_stall(True, now - 600, now))
        self.assertFalse(usage.wait_for_stall(True, now - usage.STALL_MAX_WAIT, now))


class UsageLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_loop_does_not_sample_while_stalled(self):
        sleeps = []

        async def sleep(s):
            sleeps.append(s)
            if len(sleeps) >= 2:
                raise asyncio.CancelledError

        provider = mock.Mock()
        provider.usage = mock.AsyncMock(return_value="x")
        with mock.patch("harness.iomon.stalled", side_effect=[True, False]), \
                mock.patch.object(bot, "_usage_providers", return_value=["claude"]), \
                mock.patch.object(bot, "get_provider", return_value=provider), \
                mock.patch.object(usage, "record") as rec, \
                mock.patch.object(bot.asyncio, "sleep", side_effect=sleep):
            with self.assertRaises(asyncio.CancelledError):
                await bot._usage_loop()
        self.assertEqual(sleeps[0], 60)  # waited once, then sampled
        provider.usage.assert_awaited_once()
        rec.assert_called_once_with("claude", "x")


if __name__ == "__main__":
    unittest.main()
