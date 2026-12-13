"""Read-only topic feed: keys, topic scope, auth, revoke, read-only (harness/feed.py, GET /api/feed).

    .venv/bin/python -m unittest tests.test_feed
"""

import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from harness import config, dashboard_server, feed
from harness.worklog import run_command
from tests.test_worklog import sid

NOW = time.time()
SECRET = "mail-text-that-must-not-leak"
EVENTS = [
    {"op": "register", "by": "placeframe@m1", "machine": "m1", "desc": "x in /home/u/placeframe"},
    {"op": "register", "by": "harness@m1", "machine": "m1", "desc": "x in /home/u/discord_agent"},
    {"op": "register", "by": "helper@m2", "machine": "m2", "topics": ["app"]},
    {"op": "topic_parent", "by": "human:me", "topic": "app", "parent": "placeframe"},
    {"op": "add", "by": "placeframe@m1", "title": "Top item", "topic": "placeframe"},             # 1
    {"op": "add", "by": "placeframe@m1", "title": "Sub item", "topic": "app"},                    # 2
    {"op": "add", "by": "harness@m1", "title": "Other topic item", "topic": "harness"},           # 3
    {"op": "add", "by": "placeframe@m1", "title": "Prefixed item", "topic": "placeframe-nav"},  # 4
    {"op": "add", "by": "placeframe@m1", "title": "Blocked item", "topic": "placeframe"},          # 5
    {"op": "claim", "by": "helper@m2", "task": 2, "text": "working on the app"},
    {"op": "claim", "by": "harness@m1", "task": 3, "text": "harness work"},
    {"op": "claim", "by": "placeframe@m1", "task": 5},
    {"op": "block", "by": "placeframe@m1", "task": 5, "text": "needs the user's go-ahead to deploy"},
    {"op": "send", "by": "harness@m1", "to": "placeframe@m1", "text": SECRET, "task": 1},
    {"op": "lease", "by": "placeframe@m1", "res": "gpu", "ttl": 3600, "why": "lease-why-hidden"},
    {"op": "note", "by": "placeframe@m1", "task": 1, "text": "note-text-hidden"},
]


def write_db(path: Path) -> None:
    with sqlite3.connect(path) as db:
        db.execute("create table events(id integer primary key, json text not null)")
        for i, ev in enumerate(EVENTS):
            db.execute("insert into events values (?, ?)", (sid(NOW - 600 + i, i), json.dumps(ev)))


class Base:
    def make_files(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.keys = self.dir / "feed_keys.json"
        self.db = self.dir / "worklog.db"
        write_db(self.db)
        for target, name, value in ((config, "FEED_KEYS_FILE", self.keys), (dashboard_server, "WORKLOG_DB", self.db)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)


class KeyTests(Base, unittest.TestCase):
    def setUp(self):
        self.make_files()

    def test_only_hash_is_stored(self):
        key = feed.add_key("do", "Placeframe", by="human:me")
        self.assertTrue(key.startswith(feed.KEY_PREFIX))
        text = self.keys.read_text()
        self.assertNotIn(key, text)
        self.assertEqual(self.keys.stat().st_mode & 0o777, 0o600)
        name, rec = feed.lookup(key)
        self.assertEqual((name, rec["topic"]), ("do", "placeframe"))
        self.assertIsNone(feed.lookup(key + "x"))
        self.assertIsNone(feed.lookup(""))

    def test_duplicate_and_revoke(self):
        key = feed.add_key("do", "placeframe")
        with self.assertRaises(ValueError):
            feed.add_key("do", "placeframe")
        self.assertTrue(feed.revoke_key("do"))
        self.assertIsNone(feed.lookup(key))
        self.assertFalse(feed.revoke_key("do"))
        new = feed.add_key("do", "placeframe")  # a revoked name may be used again
        self.assertIsNone(feed.lookup(key))
        self.assertIsNotNone(feed.lookup(new))

    def test_bad_input(self):
        for name, topic in (("", "placeframe"), ("a b", "placeframe"), ("ok", ""), ("ok", "/")):
            with self.assertRaises(ValueError):
                feed.add_key(name, topic)

    def test_wl_command(self):
        _, ev, read = run_command(None, "feed-key add do --topic placeframe", "human:me", set())
        self.assertEqual((ev["op"], ev["action"], ev["name"], ev["topic"]), ("feed_key", "add", "do", "placeframe"))
        ok, text = feed.command(ev)
        self.assertTrue(ok)
        key = text.split("\n")[1]
        self.assertIsNotNone(feed.lookup(key))
        ok, text = feed.command(run_command(None, "feed-key list", "human:me", set())[1])
        self.assertIn("do", text)
        self.assertNotIn(key, text)
        ok, text = feed.command(run_command(None, "feed-key revoke do", "human:me", set())[1])
        self.assertTrue(ok)
        self.assertIsNone(feed.lookup(key))


class ScopeTests(Base, unittest.TestCase):
    def setUp(self):
        self.make_files()
        self.feed = feed.build(dashboard_server.load_state(), "placeframe")

    def test_items_in_topic_and_subtopics_only(self):
        self.assertEqual(sorted(i["id"] for i in self.feed["items"]), [1, 2, 4, 5])
        self.assertEqual(self.feed["subtopics"], ["app"])
        sub = next(i for i in self.feed["items"] if i["id"] == 2)
        self.assertEqual((sub["topic_path"], sub["owner"], sub["state"], sub["status_text"]),
                         ("placeframe/app", "helper@m2", "claimed", "working on the app"))

    def test_blocked_on_user(self):
        item = next(i for i in self.feed["items"] if i["id"] == 5)
        self.assertEqual(item["state"], "blocked")
        self.assertIn("go-ahead", item["blocked_on_user"]["reason"])

    def test_agents_of_topic_only(self):
        agents = {a["name"]: a for a in self.feed["agents"]}
        self.assertEqual(set(agents), {"placeframe@m1", "helper@m2"})
        self.assertEqual((agents["helper@m2"]["state"], agents["helper@m2"]["claims"]), ("active", [2]))

    def test_no_other_data(self):
        text = json.dumps(self.feed)
        for hidden in (SECRET, "harness work", "Other topic item", "lease-why-hidden", "note-text-hidden", "/home/u"):
            self.assertNotIn(hidden, text)

    def test_other_scope(self):
        other = feed.build(dashboard_server.load_state(), "harness")
        self.assertEqual([i["id"] for i in other["items"]], [3])
        self.assertEqual([a["name"] for a in other["agents"]], ["harness@m1"])


class HttpTests(Base, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.make_files()
        self.key = feed.add_key("do", "placeframe")
        self.client = TestClient(TestServer(dashboard_server.make_feed_app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def get(self, key=None, path="/api/feed", **headers):
        if key is not None:
            headers["Authorization"] = f"Bearer {key}"
        return await self.client.get(path, headers=headers)

    async def test_auth_required(self):
        for key in (None, "", "wlf_wrong", self.key + "x"):
            response = await self.get(key)
            self.assertEqual(response.status, 401, key)
            self.assertNotIn("items", await response.text())
        response = await self.client.get("/api/feed", headers={"Authorization": f"Basic {self.key}"})
        self.assertEqual(response.status, 401)

    async def test_feed_and_etag(self):
        response = await self.get(self.key)
        self.assertEqual(response.status, 200)
        data = await response.json()
        self.assertEqual(sorted(i["id"] for i in data["items"]), [1, 2, 4, 5])
        tag = response.headers["ETag"]
        response = await self.get(self.key, **{"If-None-Match": tag})
        self.assertEqual(response.status, 304)

    async def test_other_topic_refused(self):
        response = await self.client.get("/api/feed?topic=harness", headers={"Authorization": f"Bearer {self.key}"})
        self.assertEqual(response.status, 403)
        response = await self.client.get("/api/feed?topic=placeframe", headers={"Authorization": f"Bearer {self.key}"})
        self.assertEqual(response.status, 200)

    async def test_revoke(self):
        self.assertEqual((await self.get(self.key)).status, 200)
        feed.revoke_key("do")
        self.assertEqual((await self.get(self.key)).status, 401)

    async def test_read_only(self):
        """The feed port serves GET /api/feed only: no writes, no dashboard routes."""
        auth = {"Authorization": f"Bearer {self.key}"}
        for method in ("post", "put", "delete", "patch"):
            response = await getattr(self.client, method)("/api/feed", headers=auth, json={"task": 1})
            self.assertEqual(response.status, 405, method)
        for path in ("/", "/x/state", "/x/", "/x/events", "/x/file", "/api/state"):
            self.assertEqual((await self.client.get(path, headers=auth)).status, 404, path)
        for path in ("/x/reply", "/x/add", "/x/drop", "/x/topic", "/x/focus", "/wl"):
            self.assertEqual((await self.client.post(path, headers=auth, json={})).status, 404, path)

    async def test_bad_days(self):
        for days in ("abc", "nan", "-1", "1000"):
            response = await self.client.get(f"/api/feed?days={days}", headers={"Authorization": f"Bearer {self.key}"})
            self.assertEqual(response.status, 400, days)


class DashboardPortTests(Base, unittest.IsolatedAsyncioTestCase):
    async def test_feed_on_dashboard_port(self):
        self.make_files()
        key = feed.add_key("do", "placeframe")
        client = TestClient(TestServer(dashboard_server.make_app("tok")),
                            headers={"Tailscale-User-Login": "me@example.com"})
        await client.start_server()
        self.addAsyncCleanup(client.close)
        self.assertEqual((await client.get("/api/feed")).status, 401)
        response = await client.get("/api/feed", headers={"Authorization": f"Bearer {key}"})
        self.assertEqual(response.status, 200)


if __name__ == "__main__":
    unittest.main()
