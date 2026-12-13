"""Focus (#571): a person asks a top-level agent to answer them first about one work item.

    .venv/bin/python -m unittest tests.test_focus
"""

import asyncio
import json
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import discord
from aiohttp.test_utils import TestClient, TestServer

from harness import bot, config, coordinator, dashboard_server, focus as focus_mod
from harness import worklog_dashboard
from harness import worklog_service as svc
from harness.worklog import FOCUS_IDLE_MIN, OPS, Worklog, run_command, summary
from tests.test_coordinator import FakeService, agent
from tests.test_update_queue import FakeControl, fake_turn
from tests.test_worklog import Log

ME = "jo@example.com"


class StateTests(unittest.TestCase):
    def setUp(self):
        self.log = Log()
        self.log.post(0, {"op": "register", "by": "pf@m"})
        self.log.wl(0, "pf@m", 'add "Cloudflare front end"')

    def focus(self, at=0.0):
        return self.log.state.focus_of("pf@m", self.log_t(at))

    def log_t(self, at):
        from tests.test_worklog import T0
        return T0 + at

    def test_start_stop(self):
        self.assertIn("focus", OPS)
        ok, text = self.log.wl(10, ME, "focus pf@m 1")
        self.assertTrue(ok, text)
        f = self.focus(11)
        self.assertEqual((f["task"], f["by"]), (1, ME))
        self.assertIsNotNone(self.log.state.focus_of("pf@m/sub-3", self.log_t(11)))  # a subagent's parent
        self.assertTrue(self.log.wl(20, ME, "focus pf@m off")[0])
        self.assertIsNone(self.focus(21))

    def test_expiry_and_renewal_by_the_persons_messages(self):
        self.log.wl(0, ME, "focus pf@m 1 --minutes 10")
        self.assertIsNotNone(self.focus(9 * 60))
        self.assertIsNone(self.focus(10 * 60 + 1))
        self.log.wl(0, ME, "focus pf@m 1")  # default idle time
        self.log.wl(25 * 60, ME, 'send pf@m "a question" --task 1')
        self.assertIsNotNone(self.focus((25 + FOCUS_IDLE_MIN - 1) * 60))
        self.log.wl(30 * 60, "other@m", 'send pf@m "agent mail"')  # an agent's mail does not renew
        self.assertIsNone(self.focus((25 + FOCUS_IDLE_MIN) * 60 + 1))

    def test_renewal_keeps_since_and_refuses_bad_input(self):
        self.log.wl(0, ME, "focus pf@m 1")
        self.log.wl(100, ME, "focus pf@m 1")
        self.assertEqual(self.focus(101)["since"], self.log_t(0))
        self.assertFalse(self.log.wl(1, ME, "focus pf@m 99")[0])
        self.assertFalse(self.log.wl(1, ME, "focus nobody@m 1")[0])
        self.assertFalse(self.log.wl(1, ME, f"focus {ME} 1")[0])  # a person is no agent

    def test_command_and_summary(self):
        self.log.wl(0, ME, "focus pf@m 1")
        text, ev, _ = run_command(self.log.state, "focus", ME, set(), now=self.log_t(1))
        self.assertIsNone(ev)
        self.assertIn("pf@m: #1 for jo@example.com", text)
        status, _, _ = run_command(self.log.state, "status", ME, set(), now=self.log_t(1))
        self.assertIn("Focus (the agent answers this person first)", status)
        _, ev, _ = run_command(self.log.state, "interrupt pf@m", ME, set())
        self.assertEqual(ev, {"op": "interrupt", "by": ME, "agent": "pf@m"})
        self.assertIn("🎯 pf@m focuses on #1", summary({"op": "focus", "by": ME, "agent": "pf@m", "task": 1}))


class CoordinatorTests(unittest.TestCase):
    def test_no_dispatch_to_an_agent_in_focus(self):
        now = time.time()
        service = FakeService()
        service.focus_of = lambda worker, at: service.state.focus_of(worker, at)
        service.event({"op": "register", "by": "cl@m", "bot": 1, "desc": "claude in /p/proj"}, now - 3600)
        service.event({"op": "add", "by": "user", "title": "x", "topic": "proj"}, now - 600)
        with mock.patch.object(config, "WORKLOG_DISPATCH_AFTER", 60), \
                mock.patch.object(config, "WORKLOG_DISPATCH_MAX", 0):
            self.assertEqual(len(coordinator.plan(service, [agent("cl@m")], now).assign), 1)
            service.event({"op": "focus", "by": ME, "agent": "cl@m", "task": 1}, now - 60)
            self.assertEqual(coordinator.plan(service, [agent("cl@m")], now).assign, [])


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.inst = NS(name="pf", channel_id=1, stopped=False)
        self.channel = mock.MagicMock(spec=discord.TextChannel)
        self.channel.send = mock.AsyncMock()
        self.state = Worklog()
        self.focus = None
        wl = NS(channel=None, ready=NS(is_set=lambda: True), focus_of=lambda w, now=None: self.focus,
                state=self.state, run=mock.AsyncMock(return_value=(True, "ok")))
        self.wl = wl
        self.turns = mock.AsyncMock(return_value=True)
        for p in [
            mock.patch.object(focus_mod, "PATH", self.tmp / "held.json"),
            mock.patch.object(bot, "_active_turns", {}),
            mock.patch.object(bot, "worklog", wl),
            mock.patch.object(bot, "_worker", lambda inst: "pf@m"),
            mock.patch.object(bot, "_instance_for_worker", lambda w: self.inst),
            mock.patch.object(bot.client, "get_channel", lambda cid: self.channel),
            mock.patch.object(bot, "on_message_simple", self.turns),
            mock.patch.object(config, "WORKLOG_CHANNEL_ECHO", False),
            mock.patch.object(config, "STEER_RUNNING_TURNS", True),
        ]:
            p.start()
            self.addCleanup(p.stop)

    def start_focus(self):
        self.focus = {"task": 125, "by": ME, "since": time.time(), "until": time.time() + 1800, "minutes": 30}

    async def test_agent_mail_waits_and_is_delivered_when_the_focus_ends(self):
        self.start_focus()
        await bot._worklog_deliver("pf@m", "beta@m", "agent mail")
        await bot._worklog_deliver("pf@m", "harness:offer", "You have no claimed work item, and #4 is open")
        await bot._worklog_deliver("pf@m", "harness", "Check in on #9 within 5 minutes")
        await asyncio.sleep(0)
        self.turns.assert_not_awaited()
        self.assertEqual(focus_mod.held_workers(), ["pf@m"])
        self.focus = None
        await bot._release_focus_hold("pf@m")
        await asyncio.sleep(0)
        self.assertEqual(self.turns.await_count, 3)
        self.assertEqual(focus_mod.held_workers(), [])

    async def test_the_persons_message_is_steered_first_with_the_priority_marker(self):
        self.start_focus()
        turn = fake_turn("pf")
        bot._active_turns[1] = turn
        await bot._worklog_deliver("pf@m", ME, "(re #125) is this token right?")
        sent = turn["control"].sent
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].startswith(focus_mod.priority_tag(125)), sent[0])
        self.assertIn("is this token right?", sent[0])

    async def test_a_discord_message_in_focus_gets_the_marker_and_renews(self):
        self.start_focus()
        self.focus["until"] = time.time() + 60  # under half of the idle time left: renew
        turn = fake_turn("pf")
        bot._active_turns[1] = turn
        message = mock.MagicMock()
        message.content, message.id, message.author.bot, message.guild = "question", 5, False, object()
        message.channel = self.channel
        message.add_reaction = mock.AsyncMock()
        with mock.patch.object(bot.store, "get", lambda cid: self.inst):
            await bot.on_message(message)
        await asyncio.sleep(0)
        self.assertTrue(turn["control"].sent[0].startswith(focus_mod.priority_tag(125)))
        self.wl.run.assert_awaited_once()
        self.assertEqual(self.wl.run.await_args.args[0][:3], ["focus", "pf@m", "125"])

    async def test_focus_start_posts_a_line_and_the_prompt_once(self):
        self.state.workers["pf@m"] = NS(name="pf@m")
        self.state.tasks[125] = NS(title="Cloudflare front end")
        self.start_focus()
        turn = fake_turn("pf")
        bot._active_turns[1] = turn
        await bot._on_focus({"op": "focus", "by": ME, "agent": "pf@m", "task": 125})
        self.assertIn("🎯 focus on #125 for jo@example.com", self.channel.send.await_args.args[0])
        self.assertTrue(turn["control"].sent[0].startswith(focus_mod.FOCUS_TAG))
        self.focus["since"] -= 60  # a renewal later: no second prompt
        await bot._on_focus({"op": "focus", "by": ME, "agent": "pf@m", "task": 125})
        self.assertEqual(len(turn["control"].sent), 1)

    async def test_interrupt_only_on_request(self):
        self.assertIn("runs no turn", bot._wl_interrupt("pf@m", ME))
        bot._active_turns[1] = dict(fake_turn("pf"), control=None)
        with mock.patch.object(bot.store, "get", lambda cid: self.inst):
            self.assertIn("interrupted", bot._wl_interrupt("pf@m", ME))
        self.assertTrue(bot._active_turns[1]["interrupt"].is_set())


class FocusCommandTests(unittest.IsolatedAsyncioTestCase):
    """`/focus` with the `agent` option targets another live instance."""

    async def asyncSetUp(self):
        self.here = NS(name="pf", channel_id=1, stopped=False)
        self.there = NS(name="beta", channel_id=2, stopped=False)
        self.wl = NS(ready=NS(is_set=lambda: True),
                     worker_name=lambda n: f"{n}@m",
                     run=mock.AsyncMock(return_value=(True, "ok")),
                     focus_of=lambda w, now=None: None)
        for p in [
            mock.patch.object(bot, "worklog", self.wl),
            mock.patch.object(bot.store, "get", lambda cid: self.here if cid == 1 else None),
            mock.patch.object(bot.store, "all", lambda: [self.here, self.there]),
        ]:
            p.start()
            self.addCleanup(p.stop)

    def interaction(self):
        return NS(user=NS(name="jo"), channel_id=1,
                  response=NS(send_message=mock.AsyncMock(), defer=mock.AsyncMock()),
                  followup=NS(send=mock.AsyncMock()))

    async def test_without_the_option_the_channel_agent_is_focused(self):
        i = self.interaction()
        await bot.cmd_focus.callback(i, item="3")
        self.wl.run.assert_awaited_once_with(["focus", "pf@m", "3"], "human:jo")
        i.followup.send.assert_awaited_once_with("ok")

    async def test_the_agent_option_focuses_the_named_instance(self):
        i = self.interaction()
        await bot.cmd_focus.callback(i, item="7", minutes=15, agent="beta")
        self.wl.run.assert_awaited_once_with(["focus", "beta@m", "7", "--minutes", "15"], "human:jo")

    async def test_the_agent_option_ends_the_named_instances_focus(self):
        i = self.interaction()
        await bot.cmd_focus.callback(i, item="off", agent="beta")
        self.wl.run.assert_awaited_once_with(["focus", "beta@m", "off"], "human:jo")

    async def test_an_unknown_agent_is_refused(self):
        i = self.interaction()
        await bot.cmd_focus.callback(i, item="7", agent="nobody")
        self.wl.run.assert_not_awaited()
        self.assertIn("no live instance named 'nobody'", i.response.send_message.await_args.args[0])
        self.assertTrue(i.response.send_message.await_args.kwargs["ephemeral"])

    async def test_showing_the_named_agents_focus_names_it_in_the_hints(self):
        i = self.interaction()
        await bot.cmd_focus.callback(i, agent="beta")
        text = i.followup.send.await_args.args[0]
        self.assertIn("**beta** has no focus", text)
        self.assertIn("agent:beta", text)


class DashboardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "worklog.db"
        with sqlite3.connect(db) as conn:
            conn.execute("create table events(id integer primary key, json text not null)")
            conn.execute("insert into events values (1, ?)", (json.dumps({"op": "register", "by": "pf@m"}),))
            conn.execute("insert into events values (2, ?)", (json.dumps({"op": "add", "by": "pf@m", "title": "CF"}),))
            conn.execute("insert into events values (3, ?)",
                         (json.dumps({"op": "claim", "by": "pf@m/sub-2", "task": 1}),))
        patcher = mock.patch.object(dashboard_server, "WORKLOG_DB", db)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(TestServer(dashboard_server.make_app("tok")),
                                 headers={"Tailscale-User-Login": "me@example.com"})
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_reply_with_focus_and_the_focus_endpoint(self):
        done = subprocess.CompletedProcess([], 0, stdout="ok", stderr="")
        with mock.patch.object(dashboard_server.subprocess, "run", return_value=done) as run:
            response = await self.client.post("/tok/reply", json={"task": 1, "text": "q", "focus": True})
            self.assertEqual(response.status, 200)
            argvs = [c.args[0][4:] for c in run.call_args_list]
            self.assertEqual(argvs, [["focus", "pf@m", "1"], ["send", "pf@m/sub-2", "q", "--task", "1"]])
            run.reset_mock()
            for body, argv in (({"task": 1}, ["focus", "pf@m", "1"]),
                               ({"agent": "pf@m", "off": True}, ["focus", "pf@m", "off"]),
                               ({"agent": "pf@m", "interrupt": True}, ["interrupt", "pf@m"])):
                response = await self.client.post("/tok/focus", json=body)
                self.assertEqual(response.status, 200, body)
                self.assertEqual(run.call_args.args[0][4:], argv)
            run.reset_mock()
            response = await self.client.post("/tok/focus", json={"agent": "-x"})
            self.assertEqual(response.status, 400)
            run.assert_not_called()

    def test_snapshot_and_page(self):
        state = Worklog()
        state.apply(1 << 22, {"op": "register", "by": "pf@m"})
        state.apply(2 << 22, {"op": "add", "by": "pf@m", "title": "CF"})
        state.apply((int(time.time() * 1000) - 1420070400000) << 22, {"op": "focus", "by": ME, "agent": "pf@m", "task": 1})
        snap = worklog_dashboard.snapshot(state, "m")
        self.assertEqual(snap["tasks"][0]["focus_agent"], "pf@m")
        self.assertEqual(snap["focus"]["pf@m"]["task"], 1)
        page = worklog_dashboard.page()
        for text in ("Talk to ", "End focus", "Interrupt and answer", "busy in a tool call since"):
            self.assertIn(text, page)

    def test_service_routes_focus(self):
        self.assertTrue(hasattr(svc.WorklogService, "_dashboard_focus"))


class BriefTests(unittest.TestCase):
    def test_brief_rule(self):
        self.assertGreaterEqual(bot.BRIEF_VERSION, 18)
        self.assertIn("A message from the user (a person) comes before all other work", bot._HARNESS_BRIEF)
        self.assertIn("[The user asks you about #N", bot._HARNESS_BRIEF)
        self.assertTrue(focus_mod.priority_tag(7).startswith("[The user asks you about #7"))


if __name__ == "__main__":
    unittest.main()
