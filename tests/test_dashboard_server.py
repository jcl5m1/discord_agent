"""Standalone worklog dashboard server: token file, sender name, routes.

    .venv/bin/python -m unittest tests.test_dashboard_server
"""

import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from harness import dashboard_server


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


if __name__ == "__main__":
    unittest.main()
