"""Standalone worklog dashboard server: token file, sender name, routes.

    .venv/bin/python -m unittest tests.test_dashboard_server
"""

import json
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from harness import dashboard_history, dashboard_server
from harness.worklog import DISCORD_EPOCH_MS


def snowflake(t: float, n: int = 0) -> int:
    """An event id (a Discord snowflake) at Unix time t."""
    return ((int(t * 1000) - DISCORD_EPOCH_MS) << 22) + n


def idle_line(t: float, *states: str) -> str:
    return json.dumps({"t": t, "agents": [{"w": f"a{i}@m", "s": s} for i, s in enumerate(states)]}) + "\n"


def request(headers):
    return SimpleNamespace(headers=headers)


class SenderTests(unittest.TestCase):
    def test_tailscale_login(self):
        self.assertEqual(dashboard_server.sender(request({"Tailscale-User-Login": " me@example.com "})),
                         "me@example.com")

    def test_fallback(self):
        for headers in ({}, {"Tailscale-User-Login": ""}, {"Tailscale-User-Login": "two words"},
                        {"Tailscale-User-Login": "x" * 101}):
            self.assertEqual(dashboard_server.sender(request(headers)), "human:dashboard")


class TokenTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / "data" / "dashboard_token"
        self.legacy = self.dir / ".preview_token"

    def test_copies_legacy_token(self):
        self.legacy.write_text("old-token\n")
        self.assertEqual(dashboard_server.load_token(self.path, self.legacy), "old-token")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_new_token_is_kept(self):
        token = dashboard_server.load_token(self.path, self.legacy)
        self.assertGreaterEqual(len(token), 20)
        self.legacy.write_text("old-token")  # an existing token file wins
        self.assertEqual(dashboard_server.load_token(self.path, self.legacy), token)


class RouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "worklog.db"
        with sqlite3.connect(db) as conn:
            conn.execute("create table events(id integer primary key, json text not null)")
        patcher = mock.patch.object(dashboard_server, "WORKLOG_DB", db)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(TestServer(dashboard_server.make_app("tok")))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_routes(self):
        response = await self.client.get("/", allow_redirects=False)
        self.assertEqual((response.status, response.headers["Location"]), (302, "/tok/"))
        response = await self.client.get("/old/", allow_redirects=False)
        self.assertEqual((response.status, response.headers["Location"]), (302, "/tok/"))
        response = await self.client.get("/tok/")
        self.assertEqual(response.status, 200)
        self.assertIn("text/html", response.headers["Content-Type"])
        for path in ("/tok/state", "/old/state"):
            response = await self.client.get(path)
            self.assertEqual(response.status, 200)
            self.assertIn("tasks", json.loads(await response.text()))

    async def test_history(self):
        with sqlite3.connect(dashboard_server.WORKLOG_DB) as db:
            db.execute("insert into events values (?, ?)",
                       (snowflake(time.time() - 600), json.dumps({"op": "add", "by": "a@m", "title": "Plan"})))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        reader = dashboard_history.SampleReader(Path(tmp.name))
        with mock.patch.object(dashboard_server, "SAMPLES", reader), \
                mock.patch.dict(dashboard_server._history_cache, clear=True):
            for window, step in (("24h", 300), ("7d", 1800)):
                response = await self.client.get(f"/tok/history?window={window}")
                self.assertEqual(response.status, 200, window)
                data = json.loads(await response.text())
                self.assertEqual((data["window"], data["step"]), (window, step))
                self.assertEqual(data["items"]["open"][-1], 1)
                self.assertEqual(set(data["workers"]), {"active", "idle"})
                self.assertEqual(response.headers["Cache-Control"], "no-store")
            response = await self.client.get("/tok/history")
            self.assertEqual(json.loads(await response.text())["window"], "24h")
            response = await self.client.get("/tok/history?window=1y")
            self.assertEqual(response.status, 400)

    async def test_bad_input_is_refused_without_wl(self):
        with mock.patch.object(dashboard_server.subprocess, "run") as run:
            for name, body in (("reply", {"task": "x"}), ("drop", {"task": 5}), ("area", {}), ("topic", {}),
                               ("add", {}), ("add", {"title": "x", "area": "a", "topic": ""})):
                response = await self.client.post(f"/tok/{name}", json=body)
                self.assertEqual(response.status, 400, name)
        run.assert_not_called()

    async def test_text_limits(self):
        with sqlite3.connect(dashboard_server.WORKLOG_DB) as db:
            db.execute("insert into events values (1, ?)",
                       (json.dumps({"op": "add", "by": "a@m", "title": "Plan"}),))
        done = subprocess.CompletedProcess([], 0, stdout="added #2", stderr="")
        limit = dashboard_server.TEXT_MAX
        self.assertEqual(limit, 20_000)
        with mock.patch.object(dashboard_server.subprocess, "run", return_value=done) as run:
            for name, body in (("add", {"title": "x", "topic": "a", "desc": "d" * (limit + 1)}),
                               ("reply", {"task": 1, "text": "r" * (limit + 1)})):
                response = await self.client.post(f"/tok/{name}", json=body)
                self.assertEqual(response.status, 400, name)
            run.assert_not_called()
            response = await self.client.post("/tok/add", json={"title": "x", "topic": "a", "desc": "d" * limit})
            self.assertEqual(response.status, 200)
            self.assertIn(f"--desc={'d' * limit}", run.call_args.args[0])
            response = await self.client.post("/tok/reply", json={"task": 1, "text": "r" * limit})
            self.assertEqual(response.status, 200)
            self.assertTrue(any("r" * limit in " ".join(c.args[0]) for c in run.call_args_list))

    async def test_page_bodies(self):
        """What the dashboard page posts (worklog_dashboard.py fetch() bodies) reaches wl."""
        done = subprocess.CompletedProcess([], 0, stdout="added #7", stderr="")
        with mock.patch.object(dashboard_server.subprocess, "run", return_value=done) as run:
            response = await self.client.post("/tok/add", json={"title": "Fix map upload", "desc": "short",
                                                                 "topic": "harness", "prio": 2})
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(await response.text())["num"], 7)
            argv = run.call_args.args[0]
            self.assertIn("--topic=harness", argv)
            self.assertEqual(argv[-2:], ["--", "Fix map upload"])
            # The old field name still works.
            response = await self.client.post("/tok/add", json={"title": "Old", "area": "harness"})
            self.assertEqual(response.status, 200)
            self.assertIn("--topic=harness", run.call_args.args[0])
            for path in ("/tok/topic", "/tok/area"):
                response = await self.client.post(path, json={"topic": "harness", "note": "a note"})
                self.assertEqual(response.status, 200, path)
                self.assertEqual(run.call_args.args[0][-4:], ["topic", "harness", "--note", "a note"])
            response = await self.client.post("/tok/area", json={"area": "harness", "link": "https://x"})
            self.assertEqual(response.status, 200)
            self.assertEqual(run.call_args.args[0][-4:], ["topic", "harness", "--link", "https://x"])


class HistoryTests(unittest.TestCase):
    """harness/dashboard_history.py: the counts for the charts."""

    NOW = 1_796_000_000.0

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_grid(self):
        times, step = dashboard_history.grid(self.NOW + 10, "24h")
        self.assertEqual(step, 300)
        self.assertEqual(times[-1], self.NOW + 10)
        self.assertGreaterEqual(times[0], self.NOW + 10 - 86400)
        self.assertEqual(len(times), 289)
        self.assertTrue(all(b > a for a, b in zip(times, times[1:])))
        times, step = dashboard_history.grid(self.NOW, "7d")
        self.assertEqual((step, len(times)), (1800, 337))

    def test_item_counts_from_events(self):
        t = self.NOW
        events = [
            (snowflake(t - 1000, 1), {"op": "add", "by": "a@m", "title": "One"}),
            (snowflake(t - 1000, 2), {"op": "add", "by": "a@m", "title": "Two"}),
            (snowflake(t - 500), {"op": "claim", "by": "a@m", "task": 1, "text": "start"}),
            (snowflake(t - 200), {"op": "block", "by": "a@m", "task": 2, "text": "waits for the user"}),
            (snowflake(t - 100), {"op": "done", "by": "a@m", "task": 1, "text": "finished"}),
        ]
        times = [t - 2000, t - 900, t - 400, t - 150, t]
        self.assertEqual(dashboard_history.item_counts(events, times), {
            "open": [0, 2, 1, 0, 0], "claimed": [0, 0, 1, 1, 0], "blocked": [0, 0, 0, 1, 1]})

    def test_worker_counts_and_gaps(self):
        samples = [(100.0, 2, 1), (160.0, 3, 0), (1000.0, 1, 1)]
        out = dashboard_history.worker_counts(samples, [50.0, 150.0, 200.0, 600.0, 1000.0], 60)
        # 600: the last sample is 440 s old (more than SAMPLE_MAX_AGE): no point.
        self.assertEqual(out, {"active": [None, 2, 3, None, 1], "idle": [None, 1, 0, None, 1]})

    def test_summarize_states(self):
        line = json.loads(idle_line(5, "busy", "background", "idle", "limit", "dormant", "stopped"))
        self.assertEqual(dashboard_history.summarize(line), (5.0, 2, 3))
        self.assertIsNone(dashboard_history.summarize({"agents": []}))

    def test_sample_reader_reads_only_new_lines(self):
        t = self.NOW
        path = self.dir / (time.strftime("%Y-%m", time.localtime(t)) + ".jsonl")
        path.write_text(idle_line(t - 120, "busy", "idle") + "not json\n" + idle_line(t - 60, "idle", "idle")
                        + '{"t": ')  # the last line is being written
        reader = dashboard_history.SampleReader(self.dir)
        self.assertEqual(reader.samples(t - 3600, t), [(t - 120, 1, 1), (t - 60, 0, 2)])
        with open(path, "a") as f:
            f.write(f"{t - 30}" + ', "agents": [{"s": "busy"}]}\n')
        self.assertEqual(reader.samples(t - 3600, t)[-1], (t - 30, 1, 0))
        self.assertEqual(reader.samples(t - 100, t), [(t - 120, 1, 1), (t - 60, 0, 2), (t - 30, 1, 0)])

    def test_build(self):
        path = self.dir / (time.strftime("%Y-%m", time.localtime(self.NOW)) + ".jsonl")
        path.write_text(idle_line(self.NOW - 30, "busy", "idle", "stopped"))
        events = [(snowflake(self.NOW - 3600), {"op": "add", "by": "a@m", "title": "One"})]
        data = dashboard_history.build(events, dashboard_history.SampleReader(self.dir), "24h", self.NOW)
        self.assertEqual((data["window"], data["step"], data["windows"]), ("24h", 300, ["24h", "7d"]))
        self.assertEqual(len(data["times"]), len(data["items"]["open"]))
        self.assertEqual(data["items"]["open"][-1], 1)
        self.assertEqual(data["items"]["open"][0], 0)
        self.assertEqual((data["workers"]["active"][-1], data["workers"]["idle"][-1]), (1, 1))
        self.assertIsNone(data["workers"]["active"][0])


if __name__ == "__main__":
    unittest.main()
