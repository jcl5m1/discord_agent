"""Standalone worklog dashboard server: token file, sender name, routes.

    .venv/bin/python -m unittest tests.test_dashboard_server
"""

import asyncio
import json
import os
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from harness import dashboard_history, dashboard_server

TAILNET = {"Tailscale-User-Login": "me@example.com"}  # as Tailscale Serve adds it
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


class AccessLogTests(unittest.TestCase):
    def test_redact(self):
        from harness.access_log import redact
        token = "A" * 16 + "b-_" * 6
        self.assertEqual(redact(f"/{token}/state"), "/<redacted>/state")
        self.assertEqual(redact(f"/?token={token}"), "/")
        self.assertEqual(redact("/api/feed"), "/api/feed")

    def test_logger_writes_no_token(self):
        from harness.access_log import RedactingAccessLogger
        token = "Zz9_-" * 6
        logger = mock.Mock()
        RedactingAccessLogger(logger, "").log(
            SimpleNamespace(remote="127.0.0.1", method="GET", path=f"/{token}/file", path_qs=f"/{token}/file?x={token}"),
            SimpleNamespace(status=200), 0.01)
        text = logger.info.call_args.args[0] % logger.info.call_args.args[1:]
        self.assertNotIn(token, text)
        self.assertIn("/<redacted>/file", text)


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
        self.client = TestClient(TestServer(dashboard_server.make_app("tok")), headers=TAILNET)
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_routes(self):
        response = await self.client.get("/tok/")
        self.assertEqual(response.status, 200)
        self.assertIn("text/html", response.headers["Content-Type"])
        response = await self.client.get("/tok/state")
        self.assertEqual(response.status, 200)
        self.assertIn("tasks", json.loads(await response.text()))

    async def test_wrong_or_missing_token_gets_no_data(self):
        """#1422 (audit S2): no route answers without the token; "/" does not give it."""
        response = await self.client.get("/", allow_redirects=False)
        self.assertEqual(response.status, 404)
        self.assertNotIn("Location", response.headers)
        self.assertNotIn("tok", await response.text())
        gets = ("/", "/old/", "/old/state", "/old/events", "/old/file?path=/etc/passwd", "/old/history",
                "/toke/state", "/to/state", "/tokx/state", "/TOK/state", "/state", "/events", "/x/tok/state",
                "/%74ok/state/../../x/state", "/\u00e9/state", "/?token=wrong", "/?token=",
                "/old/task?num=1", "/old/search?q=x", "/task?num=1", "/search?q=x")
        for path in gets:
            response = await self.client.get(path, allow_redirects=False)
            self.assertEqual(response.status, 404, path)
            self.assertEqual(await response.text(), "Not found", path)
            self.assertNotIn("Set-Cookie", response.headers, path)
        with mock.patch.object(dashboard_server.subprocess, "run") as run:
            for name in ("reply", "focus", "drop", "topic", "area", "add"):
                for prefix in ("old", "toke", "x/tok"):
                    response = await self.client.post(f"/{prefix}/{name}", json={"title": "x", "topic": "a"})
                    self.assertEqual(response.status, 404, (prefix, name))
        run.assert_not_called()

    async def test_old_link_and_cookie_go_to_the_page(self):
        response = await self.client.get("/?token=tok", allow_redirects=False)
        self.assertEqual((response.status, response.headers["Location"]), (302, "/tok/"))
        response = await self.client.get("/tok/state")
        morsel = response.cookies[dashboard_server.COOKIE]
        self.assertEqual(morsel.value, dashboard_server.cookie_value("tok"))
        self.assertNotIn("tok", morsel.value.replace(dashboard_server.cookie_value("tok"), ""))
        self.assertTrue(morsel["httponly"] and morsel["secure"])
        self.assertEqual(morsel["samesite"], "Lax")
        self.client.session.cookie_jar.clear()
        response = await self.client.get("/", allow_redirects=False,
                                         headers={"Cookie": f"{dashboard_server.COOKIE}={dashboard_server.cookie_value('tok')}"})
        self.assertEqual((response.status, response.headers["Location"]), (302, "/tok/"))
        self.client.session.cookie_jar.clear()
        response = await self.client.get("/", allow_redirects=False,
                                         headers={"Cookie": f"{dashboard_server.COOKIE}=wrong"})
        self.assertEqual(response.status, 404)
        self.assertNotEqual(dashboard_server.cookie_value("tok"), dashboard_server.cookie_value("other"))

    async def test_feed_route_keeps_its_own_key_check(self):
        response = await self.client.get("/api/feed")
        self.assertEqual(response.status, 401)

    def test_compare_is_constant_time(self):
        with mock.patch.object(dashboard_server.hmac, "compare_digest", wraps=dashboard_server.hmac.compare_digest) as cmp:
            self.assertTrue(dashboard_server._same("tok", "tok"))
            self.assertFalse(dashboard_server._same("\udcff", "tok"))
        self.assertEqual(cmp.call_count, 2)

    def test_empty_token_is_refused(self):
        with self.assertRaises(ValueError):
            dashboard_server.make_app("")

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
                self.assertEqual(set(data["agents"]), {"agents_working", "subagents_working", "idle"})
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


    async def test_wl_timeout_gives_json(self):
        """#1068: a hung harness (here: a frozen unit) gives JSON with the reason, not a plain 500."""
        hung = subprocess.TimeoutExpired(["wl"], 60)
        with mock.patch.object(dashboard_server.subprocess, "run", side_effect=hung), \
                mock.patch("harness.service.freezer_state", return_value="frozen"):
            response = await self.client.post("/tok/add", json={"title": "x", "topic": "a"})
            self.assertEqual(response.status, 504)
            data = json.loads(await response.text())
            self.assertFalse(data["ok"])
            self.assertIn("no answer from the harness in 60 s", data["text"])
            self.assertIn("check the list before you try again", data["text"])
            self.assertIn("systemctl --user thaw discord-agent.service", data["text"])
            for path, body in (("topic", {"topic": "a", "note": "n"}), ("focus", {"agent": "a@m", "off": True})):
                response = await self.client.post(f"/tok/{path}", json=body)
                self.assertEqual(response.status, 504, path)
                self.assertFalse(json.loads(await response.text())["ok"])
        with mock.patch.object(dashboard_server.subprocess, "run", side_effect=hung), \
                mock.patch("harness.service.freezer_state", return_value="running"):
            response = await self.client.post("/tok/add", json={"title": "x", "topic": "a"})
            self.assertIn("busy or hung", json.loads(await response.text())["text"])

    async def test_wl_start_failure_and_other_errors_give_json(self):
        with mock.patch.object(dashboard_server.subprocess, "run", side_effect=FileNotFoundError("no python")):
            response = await self.client.post("/tok/add", json={"title": "x", "topic": "a"})
            self.assertEqual(response.status, 502)
            self.assertIn("could not start", json.loads(await response.text())["text"])
        with mock.patch.object(dashboard_server.subprocess, "run", side_effect=RuntimeError("boom")):
            response = await self.client.post("/tok/add", json={"title": "x", "topic": "a"})
            self.assertEqual(response.status, 500)
            data = json.loads(await response.text())
            self.assertEqual((data["ok"], data["text"]), (False, "the dashboard server failed: RuntimeError: boom"))

    async def test_follow_up_timeout_keeps_the_result(self):
        """A drop that worked stays ok when the message to the owner then times out."""
        with sqlite3.connect(dashboard_server.WORKLOG_DB) as db:
            db.execute("insert into events values (1, ?)", (json.dumps({"op": "add", "by": "a@m", "title": "Plan"}),))
            db.execute("insert into events values (2, ?)", (json.dumps({"op": "claim", "by": "b@m", "task": 1}),))
        done = subprocess.CompletedProcess([], 0, stdout="dropped #1", stderr="")
        with mock.patch.object(dashboard_server.subprocess, "run",
                               side_effect=[done, subprocess.TimeoutExpired(["wl"], 60)]) as run, \
                mock.patch("harness.service.freezer_state", return_value="running"):
            response = await self.client.post("/tok/drop", json={"task": 1})
            self.assertEqual(response.status, 200)
            self.assertTrue(json.loads(await response.text())["ok"])
            self.assertEqual(run.call_count, 2)


def worklog_events(steps, start: float = 1.8e9):
    """Event rows (id, json) for (argv, who) steps, made with the wl commands."""
    from harness.worklog import Worklog, run_command
    state, rows = Worklog(), []
    for i, (argv, who) in enumerate(steps):
        event_id = snowflake(start + i)
        ev = run_command(state, argv, who, set())[1]
        assert ev is not None, argv
        state.apply(event_id, ev)
        rows.append((event_id, json.dumps(ev)))
    return rows


FINISHED = [(["add", "--topic=harness", "--desc=" + "d" * 500, "Old work"], "a@m"), (["claim", "1"], "a@m"),
            (["note", "1", "first note about nvme stalls"], "a@m"), (["send", "a@m", "a question", "--task", "1"], "human:me"),
            (["note", "1", "second note"], "a@m"), (["done", "1", "r" * 400], "a@m"),
            (["add", "--topic=harness", "Live work"], "a@m"), (["note", "2", "live note"], "a@m")]


class StateTests(unittest.IsolatedAsyncioTestCase):
    """#2403: the state is kept in memory, made in a thread, small (finished items partial), gzipped, cached."""

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "worklog.db"
        with sqlite3.connect(self.db) as conn:
            conn.execute("create table events(id integer primary key, json text not null)")
        patcher = mock.patch.object(dashboard_server, "WORKLOG_DB", self.db)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(TestServer(dashboard_server.make_app("tok")), headers=TAILNET)
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def insert(self, rows):
        with sqlite3.connect(self.db) as conn:
            conn.executemany("insert into events values (?, ?)", rows)

    def test_store_reads_only_new_events(self):
        rows = worklog_events(FINISHED)
        self.insert(rows[:3])
        store = dashboard_server.EventStore()
        self.assertEqual(store.read(lambda st, evs: (len(evs), sorted(st.tasks))), (3, [1]))
        self.assertEqual(store.version, 1)
        store.read(lambda st, evs: None)
        self.assertEqual(store.version, 1)  # no change: no new state
        self.insert(rows[3:])
        with mock.patch.object(dashboard_server, "Worklog", side_effect=AssertionError("full replay")):
            tasks = store.read(lambda st, evs: {n: t.status for n, t in st.tasks.items()})
        self.assertEqual(tasks, {1: "done", 2: "open"})
        self.assertEqual(store.version, 2)

    def test_store_reads_all_again_after_an_out_of_order_event(self):
        rows = worklog_events(FINISHED)
        self.insert(rows[:2] + rows[3:])
        store = dashboard_server.EventStore()
        store.read(lambda st, evs: None)
        self.insert(rows[2:3])  # an older event that came in late
        evs = store.read(lambda st, evs: [e for e, _ in evs])
        self.assertEqual(evs, [e for e, _ in rows])
        replay = dashboard_server.Worklog()
        for event_id, payload in rows:
            replay.apply(event_id, json.loads(payload))
        self.assertEqual(store.read(lambda st, _: st.tasks[1].notes), replay.tasks[1].notes)

    def test_store_keeps_the_last_state_when_the_database_is_locked(self):
        self.insert(worklog_events(FINISHED))
        store = dashboard_server.EventStore()
        store.read(lambda st, evs: None)
        with mock.patch.object(dashboard_server.sqlite3, "connect", side_effect=sqlite3.OperationalError("locked")), \
                self.assertLogs("discord_agent.dashboard", "WARNING"):
            self.assertEqual(store.read(lambda st, _: sorted(st.tasks)), [1, 2])

    async def test_light_state_task_and_search(self):
        self.insert(worklog_events(FINISHED))
        response = await self.client.get("/tok/state", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Content-Encoding"], "gzip")
        self.assertEqual(response.headers["Cache-Control"], "no-cache")
        tasks = {t["num"]: t for t in json.loads(await response.text())["tasks"]}
        done, live = tasks[1], tasks[2]
        self.assertTrue(done["partial"])
        self.assertEqual((done["notes"], done["thread"], done["thread_n"]), ([], [], 1))
        self.assertGreaterEqual(done["notes_n"], 2)
        self.assertEqual(len(done["desc"]), dashboard_server.LIGHT_TEXT)
        self.assertEqual(len(done["result"]), dashboard_server.LIGHT_TEXT)
        self.assertNotIn("partial", live)
        self.assertEqual(live["notes"][-1]["text"], "live note")
        # The same answer again: 304 with the ETag.
        response = await self.client.get("/tok/state", headers={"If-None-Match": response.headers["ETag"]})
        self.assertEqual(response.status, 304)
        # All of a finished work item.
        response = await self.client.get("/tok/task?num=1")
        full = json.loads(await response.text())
        self.assertEqual(full["desc"], "d" * 500)
        self.assertEqual(full["result"], "r" * 400)
        self.assertEqual(full["thread"][0]["text"], "a question")
        self.assertIn("first note about nvme stalls", [n["text"] for n in full["notes"]])
        for bad in ("99", "x", ""):
            response = await self.client.get(f"/tok/task?num={bad}")
            self.assertEqual(response.status, 404, bad)
        # The search finds the text of finished work items that the light state leaves out.
        for query, nums in (("NVMe Stalls", [1]), ("a question", [1]), ("rrrr", [1]), ("live note", [2]), ("", [])):
            response = await self.client.get("/tok/search", params={"q": query})
            self.assertEqual(json.loads(await response.text())["nums"], nums, query)

    async def test_small_first_load(self):
        """#2697: only the last note of each work item, no messages, no workers, and the finished work items of
        the last RECENT seconds; older=1 gives the old ones, and the search counts them."""
        now = time.time()
        steps = FINISHED + [(["note", "2", "second live note"], "a@m"), (["send", "a@m", "live question", "--task", "2"], "human:me")]
        old = worklog_events(steps, start=now - dashboard_server.RECENT - 3600)
        recent = worklog_events(steps + [(["add", "--topic=docs", "New work"], "a@m"), (["done", "3", "new result"], "a@m")],
                                start=now - 60)[len(steps):]
        self.insert(old + recent)
        get = lambda query: self.client.get("/tok/state" + query, headers={"Accept-Encoding": "gzip"})
        data = json.loads(await (await get("?statuses=open,done")).text())
        self.assertNotIn("workers", data)
        tasks = {t["num"]: t for t in data["tasks"]}
        self.assertEqual(sorted(tasks), [2, 3])  # #1 is done and old
        self.assertEqual((data["older"], data["older_loaded"]), ({"done": 1}, False))
        live = tasks[2]
        self.assertTrue(live["partial"])
        self.assertEqual(([n["text"] for n in live["notes"]], live["thread"]), (["second live note"], []))
        self.assertEqual((live["notes_n"], live["thread_n"]), (2, 1))
        data = json.loads(await (await get("?statuses=open,done&older=1")).text())
        self.assertEqual((sorted(t["num"] for t in data["tasks"]), data["older"], data["older_loaded"]), ([1, 2, 3], {}, True))
        self.assertEqual(json.loads(await (await get("?statuses=open")).text())["older"], {})
        # The search finds the old item and tells that the state without older=1 leaves it out.
        found = json.loads(await (await self.client.get("/tok/search", params={"q": "nvme", "statuses": "done"})).text())
        self.assertEqual((found["nums"], found["older"]), ([1], 1))
        # The route "task" gives all of an open work item.
        full = json.loads(await (await self.client.get("/tok/task?num=2")).text())
        self.assertEqual(([n["text"] for n in full["notes"]][-2:], full["thread"][0]["text"]),
                         (["live note", "second live note"], "live question"))

    async def test_page_is_gzipped_and_cached(self):
        response = await self.client.get("/tok/", headers={"Accept-Encoding": "gzip"})
        self.assertEqual((response.status, response.headers["Content-Encoding"]), (200, "gzip"))
        self.assertEqual(response.headers["Cache-Control"], "no-cache")
        self.assertIn("text/html", response.headers["Content-Type"])
        self.assertIn("Worklog dashboard", await response.text())
        again = await self.client.get("/tok/", headers={"If-None-Match": response.headers["ETag"]})
        self.assertEqual(again.status, 304)
        self.assertEqual((await self.client.get("/wrong/", headers={"If-None-Match": response.headers["ETag"]})).status, 404)

    async def test_state_of_selected_statuses(self):
        """#2406: statuses=... sends only those work items, the counts of all, and a cache entry per filter."""
        self.insert(worklog_events(FINISHED + [(["add", "--topic=docs", "Blocked work"], "a@m"),
                                               (["block", "3", "waits for a test"], "a@m")]))
        get = lambda query, **kw: self.client.get("/tok/state" + query, headers={"Accept-Encoding": "gzip", **kw})
        response = await get("?statuses=open,blocked")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Content-Encoding"], "gzip")
        data = json.loads(await response.text())
        self.assertEqual(data["statuses"], ["blocked", "open"])
        self.assertEqual(sorted(t["num"] for t in data["tasks"]), [2, 3])
        self.assertEqual({k: data["counts"][k] for k in ("open", "blocked", "done", "dropped", "total")},
                         {"open": 1, "blocked": 1, "done": 1, "dropped": 0, "total": 3})
        self.assertEqual(data["topic_names"], ["docs", "harness"])
        tag = response.headers["ETag"]
        # The same filter in another order: the same answer (304); another filter: another answer.
        self.assertEqual((await get("?statuses=blocked,open,bogus", **{"If-None-Match": tag})).status, 304)
        done = await get("?statuses=done", **{"If-None-Match": tag})
        self.assertEqual(done.status, 200)
        self.assertNotEqual(done.headers["ETag"], tag)
        # #3 waits for the user: the To-do has it, so it comes with every filter.
        self.assertEqual([t["num"] for t in json.loads(await done.text())["tasks"]], [1, 3])
        none = json.loads(await (await get("?statuses=")).text())
        self.assertEqual(([t["num"] for t in none["tasks"]], none["counts"]["total"]), ([3], 3))
        # All statuses: the same answer as no filter (all work items).
        every = await get("?statuses=" + ",".join(dashboard_server.STATUSES))
        plain = await get("")
        self.assertEqual(every.headers["ETag"], plain.headers["ETag"])
        self.assertEqual(len(json.loads(await plain.text())["tasks"]), 3)
        # The search gives the hits of the other statuses as counts.
        response = await self.client.get("/tok/search", params={"q": "work", "statuses": "open,blocked"})
        found = json.loads(await response.text())
        self.assertEqual((sorted(found["nums"]), found["others"]), ([2, 3], {"done": 1}))

    async def test_state_is_made_again_after_a_change(self):
        rows = worklog_events(FINISHED)
        self.insert(rows[:1])
        first = json.loads(await (await self.client.get("/tok/state")).text())
        self.assertEqual([t["num"] for t in first["tasks"]], [1])
        self.insert(rows[1:])
        second = json.loads(await (await self.client.get("/tok/state")).text())
        self.assertEqual([t["num"] for t in second["tasks"]], [1, 2])

    def test_state_answer_is_cached_for_its_ttl(self):
        self.insert(worklog_events(FINISHED))
        with mock.patch.object(dashboard_server, "snapshot", wraps=dashboard_server.snapshot) as snap:
            a = dashboard_server.state_answer(now=1000.0)
            b = dashboard_server.state_answer(now=1000.0 + dashboard_server.STATE_TTL - 1)
            c = dashboard_server.state_answer(now=1000.0 + dashboard_server.STATE_TTL)
        self.assertIs(a, b)
        self.assertIsNot(b, c)
        self.assertEqual(snap.call_count, 2)


class TailnetOnlyTests(unittest.IsolatedAsyncioTestCase):
    """The dashboard answers only requests through Tailscale Serve (never Funnel), on loopback only."""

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

    async def test_no_login_header_is_refused(self):
        for path in ("/tok/", "/tok/state", "/", "/?token=tok", "/api/feed", "/old/state"):
            response = await self.client.get(path, allow_redirects=False)
            self.assertEqual(response.status, 403, path)
            self.assertNotIn("Set-Cookie", response.headers, path)
        for headers in ({"Tailscale-User-Login": ""}, {"Tailscale-User-Login": "two words"}):
            self.assertEqual((await self.client.get("/tok/state", headers=headers)).status, 403)
        with mock.patch.object(dashboard_server.subprocess, "run") as run:
            response = await self.client.post("/tok/add", json={"title": "x", "topic": "a"})
            self.assertEqual(response.status, 403)
        run.assert_not_called()

    async def test_funnel_request_is_refused(self):
        response = await self.client.get("/tok/state", headers={**TAILNET, "Tailscale-Funnel-Request": "?1"})
        self.assertEqual(response.status, 403)

    async def test_right_login_and_token(self):
        self.assertEqual((await self.client.get("/tok/state", headers=TAILNET)).status, 200)
        self.assertEqual((await self.client.get("/old/state", headers=TAILNET)).status, 404)

    async def test_allowed_logins(self):
        with mock.patch.object(dashboard_server.config, "DASHBOARD_ALLOWED_LOGINS", frozenset({"me@example.com"})):
            self.assertEqual((await self.client.get("/tok/", headers={"Tailscale-User-Login": "Me@Example.com"})).status, 200)
            self.assertEqual((await self.client.get("/tok/", headers={"Tailscale-User-Login": "other@example.com"})).status, 403)

    async def test_named_login_opens_root_without_the_link(self):
        """#1670 (audit S2): after a token rotation an allowed login needs no link; others get no token."""
        with mock.patch.object(dashboard_server.config, "DASHBOARD_ALLOWED_LOGINS", frozenset({"me@example.com"})):
            response = await self.client.get("/", allow_redirects=False, headers={"Tailscale-User-Login": "Me@Example.com"})
            self.assertEqual((response.status, response.headers["Location"]), (302, "/tok/"))
            response = await self.client.get("/", allow_redirects=False, headers={"Tailscale-User-Login": "other@example.com"})
            self.assertEqual(response.status, 403)
            self.assertNotIn("tok", await response.text())
        with mock.patch.object(dashboard_server.config, "DASHBOARD_ALLOWED_LOGINS", frozenset()):
            response = await self.client.get("/", allow_redirects=False, headers=TAILNET)
            self.assertEqual(response.status, 404)
            self.assertNotIn("Location", response.headers)

    def test_rotate_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "data" / "dashboard_token"
            path.parent.mkdir()
            path.write_text("old-token")
            with mock.patch("builtins.print") as out:
                dashboard_server.rotate_token(path)
            new = path.read_text()
            self.assertNotEqual(new, "old-token")
            self.assertGreaterEqual(len(new), 20)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            out.assert_not_called()
            self.assertEqual(dashboard_server.load_token(path, Path(tmp) / "none"), new)

    def test_loopback_only(self):
        for host in ("127.0.0.1", "::1", "localhost", "127.0.0.2"):
            self.assertTrue(dashboard_server.is_loopback(host), host)
        for host in ("0.0.0.0", "", "::", "100.64.0.1", "192.168.1.5", "example.com"):
            self.assertFalse(dashboard_server.is_loopback(host), host)
        with mock.patch.object(dashboard_server.config, "DASHBOARD_HOST", "0.0.0.0"):
            with self.assertRaises(SystemExit):
                asyncio.run(dashboard_server.serve())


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

    def test_agent_counts_and_gaps(self):
        samples = [(100.0, 2, 1, ()), (160.0, 3, 0, ()), (1000.0, 1, 1, ())]
        out = dashboard_history.agent_counts(samples, [50.0, 150.0, 200.0, 600.0, 1000.0], 60)
        # 600: the last sample is 440 s old (more than SAMPLE_MAX_AGE): no point.
        self.assertEqual(out, {"working": [None, 2, 3, None, 1], "idle": [None, 1, 0, None, 1]})

    def test_summarize_states(self):
        # Working: a turn runs in the foreground. A turn that only waits for its subagents is idle.
        line = json.loads(idle_line(5, "busy", "background", "idle", "limit", "dormant", "stopped"))
        self.assertEqual(dashboard_history.summarize(line), (5.0, 1, 4, ("a0@m", "a1@m", "a2@m", "a3@m", "a4@m")))
        self.assertIsNone(dashboard_history.summarize({"agents": []}))

    def test_subagents_from_worklog_activity(self):
        t = self.NOW
        hb = "provider process active; automatic heartbeat"
        events = [
            (snowflake(t - 3000, 1), {"op": "add", "by": "a0@m", "title": "One"}),
            (snowflake(t - 3000, 2), {"op": "add", "by": "a0@m", "title": "Two"}),
            # sub-1 claims #1 and then only heartbeats keep it: idle after 10 min, but it holds a claim.
            (snowflake(t - 2500), {"op": "claim", "by": "a0@m/sub-1", "task": 1, "text": "start"}),
            (snowflake(t - 300), {"op": "checkin", "by": "a0@m/sub-1", "task": 1, "text": hb}),
            # sub-2 works: a note 2 min ago.
            (snowflake(t - 120), {"op": "note", "by": "a0@m/sub-2", "task": 2, "text": "built the APK"}),
            # sub-3 only says it waits: not working; it had real activity 20 min ago, so it is idle.
            (snowflake(t - 1200), {"op": "send", "by": "a0@m/sub-3", "to": "a0@m", "text": "started"}),
            (snowflake(t - 60), {"op": "checkin", "by": "a0@m/sub-3", "task": 2, "text": "waits for the build"}),
            # A dispatch claim in the agent's name is not its work; other agents' subagents do not count.
            (snowflake(t - 100), {"op": "claim", "by": "a0@m/sub-4", "task": 2, "text": "dispatched by the harness"}),
            (snowflake(t - 100, 1), {"op": "note", "by": "zz@m/sub-1", "task": 2, "text": "x"}),
        ]
        items, subs, per_agent = dashboard_history.replay(events, [t - 2000, t], {"a0@m"})
        self.assertEqual(subs, {"working": [1, 1], "idle": [0, 3]})  # at t: sub-2 works; sub-1, sub-3, sub-4 idle
        self.assertEqual(per_agent, {"a0@m": 1})
        self.assertEqual(items["claimed"], [1, 2])

    def _task_file(self, session: str, name: str, age: float, subagent: bool = True) -> None:
        tasks = self.dir / "claude-1000" / "-home-x" / session / "tasks"
        tasks.mkdir(parents=True, exist_ok=True)
        path = tasks / f"{name}.output"
        if subagent:
            (self.dir / "subagents").mkdir(exist_ok=True)
            target = self.dir / "subagents" / f"agent-{name}.jsonl"
            target.write_text("{}\n")  # the content is never read
            os.utime(target, (self.NOW - age, self.NOW - age))
            path.symlink_to(target)
        else:
            path.write_text("")
            os.utime(path, (self.NOW - age, self.NOW - age))

    def test_live_subagents_from_task_files(self):
        self._task_file("s1", "a1", 30)
        self._task_file("s1", "a2", 200)
        self._task_file("s1", "a3", 3600)  # ended an hour ago
        self._task_file("s1", "b1", 5, subagent=False)  # a background shell command
        self._task_file("s2", "a4", 5)  # a session of no known agent
        self.assertEqual(dashboard_history.live_subagents({"s1": "a0@m"}, self.NOW, self.dir), {"a0@m": 2})
        events = [(1, {"op": "register", "by": "a0@m", "session": "s0"}),
                  (2, {"op": "register", "by": "a0@m", "session": "s1"}),
                  (3, {"op": "register", "by": "a0@m/sub-1", "session": "s9"})]
        self.assertEqual(dashboard_history.sessions_of(events), {"s0": "a0@m", "s1": "a0@m"})

    def test_build_totals_add_task_files(self):
        path = self.dir / (time.strftime("%Y-%m", time.localtime(self.NOW)) + ".jsonl")
        path.write_text(idle_line(self.NOW - 30, "background", "busy"))
        events = [(snowflake(self.NOW - 3600), {"op": "add", "by": "a0@m", "title": "One"}),
                  (snowflake(self.NOW - 60), {"op": "note", "by": "a0@m/sub-1", "task": 1, "text": "x"})]
        for name in ("a1", "a2", "a3"):
            self._task_file("s1", name, 20)
        data = dashboard_history.build(events, dashboard_history.SampleReader(self.dir), "24h", self.NOW,
                                       sessions={"s1": "a0@m"}, root=self.dir)
        # wl shows 1 working subagent of a0, the task files 3: 3 working subagents.
        self.assertEqual(data["agents"]["subagents_working"][-1], 3)
        self.assertEqual((data["agents"]["agents_working"][-1], data["agents"]["idle"][-1]), (1, 1))
        self.assertEqual(data["totals"], {"agents": 2, "subagents": 3, "working": 4, "idle": 1,
                                          "subagents_working": {"a0@m": 3}})

    def test_sample_reader_reads_only_new_lines(self):
        t = self.NOW
        path = self.dir / (time.strftime("%Y-%m", time.localtime(t)) + ".jsonl")
        path.write_text(idle_line(t - 120, "busy", "idle") + "not json\n" + idle_line(t - 60, "idle", "idle")
                        + '{"t": ')  # the last line is being written
        reader = dashboard_history.SampleReader(self.dir)
        two = ("a0@m", "a1@m")
        self.assertEqual(reader.samples(t - 3600, t), [(t - 120, 1, 1, two), (t - 60, 0, 2, two)])
        with open(path, "a") as f:
            f.write(f"{t - 30}" + ', "agents": [{"s": "busy"}]}\n')
        self.assertEqual(reader.samples(t - 3600, t)[-1], (t - 30, 1, 0, ()))
        self.assertEqual(reader.samples(t - 100, t), [(t - 120, 1, 1, two), (t - 60, 0, 2, two), (t - 30, 1, 0, ())])

    def test_build(self):
        path = self.dir / (time.strftime("%Y-%m", time.localtime(self.NOW)) + ".jsonl")
        path.write_text(idle_line(self.NOW - 30, "busy", "idle", "stopped"))
        events = [(snowflake(self.NOW - 3600), {"op": "add", "by": "a@m", "title": "One"})]
        data = dashboard_history.build(events, dashboard_history.SampleReader(self.dir), "24h", self.NOW)
        self.assertEqual((data["window"], data["step"], data["windows"]), ("24h", 300, ["24h", "7d"]))
        self.assertEqual(len(data["times"]), len(data["items"]["open"]))
        self.assertEqual(data["items"]["open"][-1], 1)
        self.assertEqual(data["items"]["open"][0], 0)
        self.assertEqual((data["agents"]["agents_working"][-1], data["agents"]["idle"][-1]), (1, 1))
        self.assertIsNone(data["agents"]["agents_working"][0])
        self.assertIsNone(data["agents"]["idle"][0])


if __name__ == "__main__":
    unittest.main()


class SharedFilesTests(unittest.IsolatedAsyncioTestCase):
    """#2408: /f/<files token>/<channel>/<path> serves DATA_DIR/files/ as real pages on the tailnet."""

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "files"
        (self.root / "chan" / "reports").mkdir(parents=True)
        (self.root / "chan" / "reports" / "r.html").write_text("<!doctype html><p>report é</p>")
        (self.root / "chan" / "chart.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
        (self.root / "chan" / "notes.md").write_text("# notes")
        (self.root / "chan" / "a b.png").write_bytes(b"\x89PNG")
        (self.root / "chan" / ".secret").write_text("hidden")
        (self.root / "harness-2" / "worklog").mkdir(parents=True)
        (self.root / "harness-2" / "worklog" / ".preview_token").write_text("old-token")
        (self.base / "outside.txt").write_text("outside")
        (self.base / "outside").mkdir()
        (self.base / "outside" / "x.html").write_text("outside")
        (self.root / "chan" / "escape.txt").symlink_to(self.base / "outside.txt")
        (self.root / "chan" / "escape_dir").symlink_to(self.base / "outside")
        (self.root / "chan" / "to_dot").symlink_to(self.root / "chan" / ".secret")
        (self.root / "chan" / "inside.html").symlink_to(self.root / "chan" / "reports" / "r.html")
        for patcher in (mock.patch.object(dashboard_server.files, "FILES_DIR", self.root),
                        mock.patch.object(dashboard_server, "WORKLOG_DB", self.base / "worklog.db")):
            patcher.start()
            self.addCleanup(patcher.stop)
        with sqlite3.connect(self.base / "worklog.db") as conn:
            conn.execute("create table events(id integer primary key, json text not null)")
        self.client = TestClient(TestServer(dashboard_server.make_app("tok", "ftok")), headers=TAILNET)
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def get(self, path, **kw):
        return await self.client.get(path, allow_redirects=False, **kw)

    async def test_html_is_a_sandboxed_page(self):
        response = await self.get("/f/ftok/chan/reports/r.html")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Content-Type"], "text/html; charset=utf-8")
        self.assertEqual(response.headers["Content-Security-Policy"], "sandbox allow-scripts allow-popups")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
        self.assertIn("report é", await response.text())
        self.assertNotIn("Set-Cookie", response.headers)  # never the dashboard cookie
        response = await self.client.head("/f/ftok/chan/reports/r.html")
        self.assertEqual(response.status, 200)

    async def test_other_types(self):
        for path, ctype in (("chart.svg", "image/svg+xml"), ("notes.md", "text/plain; charset=utf-8"),
                            ("a%20b.png", "image/png"), ("inside.html", "text/html; charset=utf-8")):
            response = await self.get(f"/f/ftok/chan/{path}")
            self.assertEqual(response.status, 200, path)
            self.assertEqual(response.headers["Content-Type"], ctype, path)
            self.assertEqual(response.headers["Content-Security-Policy"], "sandbox allow-scripts allow-popups", path)
            self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff", path)

    async def test_folder_index(self):
        response = await self.get("/f/ftok/chan")
        self.assertEqual((response.status, response.headers["Location"]), (302, "/f/ftok/chan/"))
        response = await self.get("/f/ftok")
        self.assertEqual((response.status, response.headers["Location"]), (302, "/f/ftok/"))
        response = await self.get("/f/ftok/chan/")
        self.assertEqual(response.status, 200)
        self.assertIn("sandbox", response.headers["Content-Security-Policy"])
        text = await response.text()
        self.assertIn('href="reports/"', text)
        self.assertIn('href="a%20b.png"', text)
        self.assertNotIn(".secret", text)
        response = await self.get("/f/ftok/")
        self.assertIn('href="chan/"', await response.text())

    async def test_no_path_outside_the_folder_and_no_dotfiles(self):
        for path in ("/f/ftok/../outside.txt", "/f/ftok/%2e%2e/outside.txt", "/f/ftok/chan/..%2f..%2foutside.txt",
                     "/f/ftok/chan/escape.txt", "/f/ftok/chan/escape_dir/", "/f/ftok/chan/escape_dir/x.html",
                     "/f/ftok/chan/.secret", "/f/ftok/chan/to_dot", "/f/ftok/harness-2/worklog/.preview_token",
                     "/f/ftok/chan/missing.html", "/f/ftok/%2Fetc/passwd", "/f/ftok//etc/passwd",
                     "/f/ftok/chan/..%5c..%5coutside.txt"):
            response = await self.get(path)
            self.assertEqual(response.status, 404, path)
            body = await response.text()
            self.assertNotIn("outside", body, path)
            self.assertNotIn("hidden", body, path)

    async def test_tokens_are_separate(self):
        for path in ("/f/tok/chan/reports/r.html", "/f/wrong/chan/reports/r.html", "/f/ftokx/chan/", "/f/",
                     "/f/ftok%00/chan/", "/ftok/state", "/ftok/", "/f/FTOK/chan/"):
            response = await self.get(path)
            self.assertEqual(response.status, 404, path)
            self.assertNotIn("Set-Cookie", response.headers, path)
        response = await self.get("/tok/state")
        self.assertEqual(response.status, 200)  # the dashboard still works
        with self.assertRaises(ValueError):
            dashboard_server.make_app("tok", "tok")
        with self.assertRaises(ValueError):
            dashboard_server.make_app("tok", "")
        # Without a files token there is no files route.
        client = TestClient(TestServer(dashboard_server.make_app("tok")), headers=TAILNET)
        await client.start_server()
        self.addAsyncCleanup(client.close)
        self.assertEqual((await client.get("/f/ftok/chan/reports/r.html")).status, 404)

    async def test_tailnet_checks(self):
        path = "/f/ftok/chan/reports/r.html"
        for headers in ({"Tailscale-User-Login": ""}, {**TAILNET, "Tailscale-Funnel-Request": "?1"}):
            response = await self.client.get(path, headers=headers, skip_auto_headers=())
            self.assertEqual(response.status, 403, headers)
        async with TestClient(TestServer(dashboard_server.make_app("tok", "ftok"))) as bare:
            self.assertEqual((await bare.get(path)).status, 403)
        with mock.patch.object(dashboard_server.config, "DASHBOARD_ALLOWED_LOGINS", frozenset({"boss@example.com"})):
            self.assertEqual((await self.get(path)).status, 403)
            self.assertEqual((await self.get(path, headers={"Tailscale-User-Login": "boss@example.com"})).status, 200)

    async def test_files_token_is_redacted_in_the_access_log(self):
        from harness.access_log import redact
        ftok = "Q" * 32
        self.assertEqual(redact(f"/f/{ftok}/chan/reports/r.html"), "/f/<redacted>/chan/reports/r.html")


class FilesTokenTests(unittest.TestCase):
    def test_made_once_and_kept(self):
        from harness import files
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "data" / "dashboard_files_token"
            token = files.load_files_token(path)
            self.assertGreaterEqual(len(token), 20)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(files.load_files_token(path), token)


class AnswerBlockTests(unittest.IsolatedAsyncioTestCase):
    """#2701: a reply or "Done" on a blocked work item takes it off the To-do queue and tells its agent."""

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "worklog.db"
        with sqlite3.connect(self.db) as conn:
            conn.execute("create table events(id integer primary key, json text not null)")
        patcher = mock.patch.object(dashboard_server, "WORKLOG_DB", self.db)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(TestServer(dashboard_server.make_app("tok")), headers=TAILNET)
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def blocked(self, owner, reason, owner_age=0.0, parent_age=None):
        steps = [(["add", "--topic=harness", "Install"], owner), (["claim", "1"], owner), (["block", "1", reason], owner)]
        rows = worklog_events(steps, start=time.time() - owner_age - 10)
        if parent_age is not None:
            rows += worklog_events([(["note", "1", "parent here"], owner.split("/")[0])],
                                   start=time.time() - parent_age)
        with sqlite3.connect(self.db) as conn:
            conn.executemany("insert into events values (?, ?)", rows)

    async def post(self, path, body):
        calls = []

        def run(cmd, **kwargs):
            calls.append((cmd[cmd.index("--as") + 1], cmd[cmd.index("--as") + 2:]))
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        with mock.patch.object(dashboard_server.subprocess, "run", side_effect=run):
            response = await self.client.post(f"/tok/{path}", json=body)
            data = json.loads(await response.text())
            await dashboard_server.settle()  # the hand back runs after the answer (#2704)
            return response.status, data, calls

    async def test_reply_unblocks_to_the_live_owner(self):
        self.blocked("a@m", "Run: `sudo true` and run: `sudo false`")
        status, data, calls = await self.post("reply", {"task": 1, "text": "it failed: E: boom"})
        self.assertEqual((status, data["unblocked"]), (200, "claimed by a@m"))
        self.assertEqual(calls[0], ("me@example.com", ["note", "1", "[user reply] it failed: E: boom"]))
        self.assertEqual(calls[1], ("a@m", ["claim", "1", "the user replied to the block"]))
        who, argv = calls[2]
        self.assertEqual((who, argv[:2], argv[3:]), ("me@example.com", ["send", "a@m"], ["--task", "1"]))
        self.assertIn("it failed: E: boom", argv[2])
        self.assertIn("#1 is claimed by you now", argv[2])
        self.assertEqual(len(calls), 3)

    async def test_reply_answers_before_the_hand_back(self):
        """#2704: the route answers after the note; the claim and the message run in the background."""
        self.blocked("a@m", "Run: `sudo true`")
        calls = []
        gate = threading.Event()

        def run(cmd, **kwargs):
            calls.append(cmd[cmd.index("--as") + 2])
            if cmd[cmd.index("--as") + 2] != "note":
                gate.wait(5)
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        with mock.patch.object(dashboard_server.subprocess, "run", side_effect=run):
            response = await self.client.post("/tok/reply", json={"task": 1, "text": "ok"})
            data = json.loads(await response.text())
            self.assertEqual((response.status, data["unblocked"]), (200, "claimed by a@m"))
            self.assertEqual(calls[0], "note")
            self.assertNotIn("send", calls)  # the claim waits for the gate: the answer came first
            gate.set()
            await dashboard_server.settle()
        self.assertEqual(calls, ["note", "claim", "send"])

    async def test_reply_for_an_ended_subagent_goes_to_its_parent(self):
        self.blocked("a@m/sub-2", "Run: `sudo true`", owner_age=3 * 3600, parent_age=60)
        status, data, calls = await self.post("reply", {"task": 1, "text": "done it", "command": "`sudo true`"})
        self.assertEqual(data["unblocked"], "claimed by a@m")
        self.assertEqual(calls[0][1], ["note", "1", "[user reply] About `sudo true`: done it"])
        self.assertEqual(calls[1], ("a@m", ["claim", "1", "the user replied to the block"]))
        self.assertIn("Your subagent a@m/sub-2 blocked #1 'Install' and has ended", calls[2][1][2])

    async def test_reply_with_nobody_live_opens_the_item(self):
        self.blocked("a@m/sub-2", "Run: `sudo true`", owner_age=3 * 3600, parent_age=3 * 86400)
        _, data, calls = await self.post("reply", {"task": 1, "text": "ok"})
        self.assertEqual(data["unblocked"], "open")
        self.assertEqual(calls[1][1][0::3], ["release", "--force"])
        self.assertEqual(calls[2][1][:2], ["send", "a@m"])
        self.assertIn("#1 is open again", calls[2][1][2])

    async def test_answers_for_a_dead_owner_go_to_the_creator(self):
        """#2709: the owner and its parent ended days ago: the creator's live main agent gets the item."""
        def seed():
            old, now = time.time() - 9 * 86400, time.time()
            rows = worklog_events([(["note", "1", "x"], "b@m/sub-9")], start=old - 60) + worklog_events(
                [(["add", "--topic=harness", "Install"], "c@m/monitor"), (["claim", "1"], "b@m/sub-9"),
                 (["block", "1", "Run: `sudo true` and run: `sudo false`"], "b@m/sub-9")], start=old)
            last = max(i for i, _ in rows)
            register = json.dumps({"op": "register", "by": "c@m", "bot": 5, "machine": "m"})
            rows.append((max(last + 1, int((now - 1420070400) * 1000) << 22), register))
            with sqlite3.connect(self.db) as conn:
                conn.execute("delete from events")
                conn.executemany("insert into events values (?, ?)", rows)

        seed()
        _, data, calls = await self.post("reply", {"task": 1, "text": "ok"})
        self.assertEqual(data["unblocked"], "claimed by c@m")
        self.assertEqual(calls[1][0], "c@m")
        self.assertIn("its main agent does not run", calls[2][1][2])
        with mock.patch.object(dashboard_server.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0, stdout="ok", stderr="")) as run:
            out = await asyncio.to_thread(dashboard_server.command_done, 1, "me@x", "sudo true",
                                          "Ran in the dashboard terminal on msi: exit 1", "", False, "E: boom")
        argvs = [c.args[0][c.args[0].index("--as") + 1:] for c in run.call_args_list]
        self.assertIn("c@m was told", out["text"])
        self.assertEqual([a[:2] for a in argvs], [["me@x", "note"], ["me@x", "note"], ["c@m", "claim"], ["c@m", "block"],
                                                  ["me@x", "send"]])
        # Done with a command left and a comment: the same rule, after the answer.
        _, data, calls = await self.post("command-done", {"task": 1, "command": "sudo true", "text": "fine"})
        self.assertEqual(data["did"], "left")
        self.assertEqual([argv[0] for _, argv in calls], ["note", "note", "claim", "block", "send"])

    async def test_done_waits_for_each_command(self):
        self.blocked("a@m", "Run: `sudo true` and run: `sudo false`")
        status, data, calls = await self.post("command-done", {"task": 1, "command": "sudo true"})
        self.assertEqual((status, data["did"]), (200, "left"))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1][:2], ["note", "1"])
        self.assertTrue(calls[0][1][2].startswith("[user done] Done on the dashboard: the user ran it. "
                                                  "Command: `sudo true`."), calls[0][1][2])
        status, data, calls = await self.post("command-done", {"task": 1, "command": "rm -rf /"})
        self.assertEqual((status, calls), (409, []))
        status, data, calls = await self.post("command-done", {"task": "1", "command": "sudo true"})
        self.assertEqual((status, calls), (400, []))

    async def test_done_of_the_last_command_unblocks(self):
        self.blocked("a@m", "Run: `sudo true`")
        status, data, calls = await self.post("command-done", {"task": 1, "command": "sudo true", "text": "fine"})
        self.assertEqual((status, data["did"]), (200, "claimed by a@m"))
        self.assertTrue(calls[0][1][2].endswith("\nReply: fine"))
        self.assertEqual(calls[1], ("a@m", ["claim", "1", "the user did the blocked command"]))
        self.assertIn("Reply: fine", calls[2][1][2])

    async def test_terminal_failure_keeps_the_block(self):
        self.blocked("a@m", "Run: `sudo true`")
        with mock.patch.object(dashboard_server.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0, stdout="ok", stderr="")) as run:
            out = await asyncio.to_thread(dashboard_server.command_done, 1, "me@x", "sudo true",
                                          "Ran in the dashboard terminal on msi: exit 1", "", False, "E: boom")
        argvs = [c.args[0][c.args[0].index("--as") + 2:] for c in run.call_args_list]
        self.assertEqual(out["did"], "failed")
        self.assertEqual([a[0] for a in argvs], ["note", "send"])
        self.assertTrue(argvs[0][2].startswith("[terminal failed] Ran in the dashboard terminal on msi: exit 1."))
        self.assertIn("E: boom", argvs[1][2])
        self.assertIn("#1 stays blocked", argvs[1][2])

