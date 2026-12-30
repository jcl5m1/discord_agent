"""The worklog across two simulated bots sharing one fake #worklog channel.

    .venv/bin/python -m unittest tests.test_worklog_service
"""

import asyncio
import faulthandler
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from aiohttp import ClientSession

from harness import config
from harness import worklog_service as svc
from harness.worklog import LEASE_YIELD_GRACE, TEXT_MAX, decode, encode, split_event, summary

EPOCH_MS = 1420070400000
ROOT = Path(__file__).resolve().parent.parent
# A test of the two bots takes a few seconds. If one takes this long, it hangs: print every stack and stop
# the run, so a hang fails fast instead of blocking the run (#1557).
TEST_TIMEOUT = 120


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Msg:
    seq = 0

    def __init__(self, content, bot_id):
        Msg.seq += 1
        self.id = (int(time.time() * 1000) - EPOCH_MS) << 22 | Msg.seq
        self.content, self.author = content, NS(bot=True, id=bot_id)

    async def edit(self, content=None):
        self.content = content


class Channel:
    """One #worklog shared by every bot; each hears new messages after its own delay."""

    id, name = 999, "worklog"

    def __init__(self):
        self.msgs, self.subs = [], []

    async def send(self, content, bot_id=0):
        assert len(content.encode("utf-16-le")) // 2 <= 2000, "Discord refuses a message this long"
        m = Msg(content, bot_id)
        self.msgs.append(m)
        loop = asyncio.get_running_loop()
        for service, delay in self.subs:
            loop.call_later(delay, lambda s=service: asyncio.ensure_future(s.ingest(m)))
        return m

    async def history(self, limit=None, after=None, oldest_first=True):
        for m in sorted(self.msgs, key=lambda m: m.id):
            if not after or m.id > after.id:
                yield m


class BotView:
    """The channel as one bot sees it (its sends are tagged with its id)."""

    def __init__(self, channel, bot_id):
        self.channel, self.bot_id, self.id, self.name = channel, bot_id, channel.id, channel.name

    async def send(self, content):
        return await self.channel.send(content, self.bot_id)

    def history(self, **kw):
        return self.channel.history(**kw)


class TwoBotBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        faulthandler.dump_traceback_later(TEST_TIMEOUT, exit=True)
        self.addCleanup(faulthandler.cancel_dump_traceback_later)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # post() reads SETTLE at call time (#1557: a default argument kept 2.5 s, and the module took 15 min)
        p = mock.patch.object(svc, "SETTLE", 0.4)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(config, "WORKLOG_LEASE_FLAG_DIR", Path(self.tmp.name) / "lease_yield")
        p.start()
        self.addCleanup(p.stop)
        # The code defaults, not the live .env: in the coordinator's act mode (#1115) the .env sets
        # WORKLOG_CLAIM_CLOCK=0 and WORKLOG_STALL_HOURS=0, which turn off the claim clock and stall notes
        # that these tests check (#1271). A test of act mode patches the flag itself.
        for key, value in {"WORKLOG_CLAIM_CLOCK": True, "WORKLOG_STALL_HOURS": 3.0,
                           "WORKLOG_STALL_GRACE_MIN": 60.0, "WORKLOG_CHANNEL_ECHO": False,
                           "WORKLOG_OFFERS": True, "WORKLOG_DISPATCH": True}.items():
            p = mock.patch.object(config, key, value)
            p.start()
            self.addCleanup(p.stop)
        self.channel = Channel()
        self.delivered, self.notified = [], []
        self.a = await self.bot(1)
        self.b = await self.bot(2)
        self.channel.subs = [(self.a, 0.05), (self.b, 0.15)]  # b hears everything later
        await self.a.register("alice@m1", 101, "s1", "claude in /x")
        await self.b.register("bob@m2", 202, "s2", "kimi in /y")
        await asyncio.sleep(0.3)  # a register does not wait (#2706): let each bot hear the other's

    async def bot(self, bot_id):
        port = free_port()

        async def deliver(worker, sender, text):
            self.delivered.append((bot_id, worker, sender, text))

        async def notify(worker, text):
            self.notified.append((bot_id, worker, text))

        with mock.patch.object(config, "DATA_DIR", Path(self.tmp.name) / str(bot_id)), \
                mock.patch.object(config, "WORKLOG_PORT", port):
            s = svc.WorklogService(NS(user=NS(id=bot_id)), deliver, notify)
            s.machine = f"m{bot_id}"
            await s.start(NS(text_channels=[BotView(self.channel, bot_id)]))
        return s


class TwoBotTests(TwoBotBase):
    async def test_on_done_runs_on_the_bot_of_the_agent(self):
        """#872: `wl done` of one of this bot's agents (or its subagent) starts the shared-checkout fast-forward
        there; the other bot does not run it."""
        got = {1: [], 2: []}
        self.a.on_done = lambda ev: got[1].append(ev["task"])
        self.b.on_done = lambda ev: got[2].append(ev["task"])
        await self.a.run(["add", "Fix"], "alice@m1")
        await self.a.run(["claim", "1"], "alice@m1/sub-3")
        await self.a.run(["done", "1", "fixed"], "alice@m1/sub-3")
        await asyncio.sleep(0.5)
        self.assertEqual(got, {1: [1], 2: []})

    async def test_a_note_does_not_wait_and_a_claim_waits_for_its_echo(self):
        """#2706: each `wl note` took 2.5 s (SETTLE). A note, send or check-in gives its outcome when this bot has
        applied it. A claim waits until this bot hears it on the gateway plus ECHO_MARGIN, not all of SETTLE."""
        await self.a.run(["add", "Fix"], "alice@m1")
        with mock.patch.object(svc, "SETTLE", 3.0):
            for argv, applied in ((["note", "1", "started"], lambda: self.a.state.tasks[1].notes[-1][2] == "started"),
                                  (["send", "bob@m2", "hi"], lambda: self.a.state.messages[-1].text == "hi")):
                t0 = time.monotonic()
                ok, text = await self.a.run(argv, "alice@m1")
                self.assertTrue(ok, text)
                self.assertLess(time.monotonic() - t0, 0.2)
                self.assertTrue(applied())  # read-your-writes: the event is applied before the answer
            t0 = time.monotonic()
            ok, text = await self.a.run(["claim", "1"], "alice@m1")
            took = time.monotonic() - t0
        self.assertTrue(ok, text)
        self.assertGreaterEqual(took, svc.ECHO_MARGIN)  # a hears its posts after 0.05 s
        self.assertLess(took, 1.0)

    async def test_a_claim_with_no_echo_waits_settle(self):
        """#2706: a bot that does not hear its own post (gateway down) waits all of SETTLE before a claim is
        confirmed, as before."""
        await self.a.run(["add", "Fix"], "alice@m1")
        self.channel.subs = [(self.b, 0.15)]
        t0 = time.monotonic()
        ok, _ = await self.a.run(["claim", "1"], "alice@m1")
        self.assertTrue(ok)
        self.assertGreaterEqual(time.monotonic() - t0, svc.SETTLE)

    async def test_a_late_refusal_tells_the_sender(self):
        """#2706: a check-in does not wait. If an earlier event from another machine arrives late and refuses it,
        the #worklog line is marked and the agent is told."""
        await self.a.run(["add", "Fix"], "alice@m1")
        await self.a.run(["claim", "1"], "alice@m1")
        early = Msg(encode({"op": "release", "by": "bob@m2", "task": 1, "force": True}, "bob releases #1"), 2)
        ok, text = await self.a.run(["checkin", "1", "tests run"], "alice@m1")
        self.assertTrue(ok, text)
        await self.a.ingest(early)  # older id than the check-in: a replay
        await asyncio.sleep(svc.SETTLE + 0.3)
        self.assertEqual(self.a.state.tasks[1].status, "open")
        told = [d for d in self.delivered if d[0] == 1 and d[1] == "alice@m1" and "refused after all" in d[3]]
        self.assertEqual(len(told), 1, self.delivered)
        self.assertIn("`wl checkin` on #1", told[0][3])
        line = next(m for m in self.channel.msgs if '"checkin"' in m.content)
        self.assertIn("❌ refused", line.content)

    async def test_no_release_while_the_view_is_stale(self):
        """#1115: a bot that woke from sleep released claims from a 30-hour-old view. While it resyncs it releases
        nothing; after the resync it releases only what is still lapsed."""
        await self.a.run(["add", "Long job"], "alice@m1")
        await self.a.run(["claim", "1"], "alice@m1")
        await asyncio.sleep(0.5)
        later = time.time() + 3 * 3600
        self.a.syncing = True
        with mock.patch.object(svc.time, "time", lambda: later):
            await self.a._check_claims()
        await asyncio.sleep(0.5)
        self.assertEqual(self.a.state.tasks[1].status, "claimed")
        self.a.syncing = False
        with mock.patch.object(svc.time, "time", lambda: later):
            await self.a._check_claims()
        await asyncio.sleep(0.5)
        self.assertEqual(self.a.state.tasks[1].status, "open")

    async def test_claim_clock_off_keeps_lapsed_claims(self):
        """#1115 act mode: WORKLOG_CLAIM_CLOCK=0, the coordinator releases claims, not the harness."""
        await self.a.run(["add", "Long job"], "alice@m1")
        await self.a.run(["claim", "1"], "alice@m1")
        await asyncio.sleep(0.5)
        later = time.time() + 3 * 3600
        with mock.patch.object(config, "WORKLOG_CLAIM_CLOCK", False), mock.patch.object(svc.time, "time",
                                                                                         lambda: later):
            await self.a._check_claims()
        await asyncio.sleep(0.5)
        self.assertEqual(self.a.state.tasks[1].status, "claimed")

    async def test_coordinator_lease_covers_another_machine(self):
        """#1811: the coordinator on m1 covers m2 (act). Bot b posts its agent view for it, and its own dispatch,
        offers and claim clock stand down (no double dispatch). When the lease ends, they run again."""
        why = "worklog coordinator (#1811): act on m1,m2"
        ok, _ = await self.a.run(["lease", "wlcoord", "--ttl", "1800", "--why", why], "coordinator@m1")
        self.assertTrue(ok)
        await asyncio.sleep(0.5)
        now = time.time()
        self.assertEqual(self.b.state.coord_cover(now), {"m1": "act", "m2": "act"})
        self.assertTrue(self.b.coordinated(now))
        view = {"agents": [{"n": "bob@m2", "s": "idle", "b": ["sub-1"]}], "working": [], "jobs": {"7": int(now)}}
        self.assertTrue(await self.b.publish_agents(view, now))
        self.assertFalse(await self.b.publish_agents(view, now + 60))  # at most once per WORKLOG_AGENTS_MIN_S
        self.assertFalse(await self.b.publish_agents(view, now + 300))  # no change: again after WORKLOG_AGENTS_EVERY_S
        self.assertFalse(await self.a.publish_agents(view, now))  # the coordinator's own machine reads its own file
        await asyncio.sleep(0.5)
        got = self.a.state.machine_views["m2"]
        self.assertEqual((got["agents"][0]["n"], got["jobs"]), ("bob@m2", {7: float(int(now))}))
        calls = []

        async def called(name):
            calls.append(name)

        for name in ("_check_claims", "_dispatch_work", "_offer_work"):
            setattr(self.b, name, lambda name=name: called(name))
        await self.b._duty_once()
        self.assertEqual(calls, [])
        later = time.time() + 1900  # the lease ended: the coordinator stopped
        with mock.patch.object(svc.time, "time", lambda: later):
            self.assertFalse(self.b.coordinated())
            await self.b._duty_once()
            self.assertFalse(await self.b.publish_agents(view, later))
        self.assertEqual(calls, ["_check_claims", "_dispatch_work", "_offer_work"])

    async def test_agents_event_only_from_the_bot_of_its_machine(self):
        ok, text = await self.b.post({"op": "agents", "by": "bob@m2", "machine": "m2", "agents": []}, settle=0.3)
        self.assertFalse(ok)
        self.assertIn("harness@<machine>", text)

    async def test_coordinator_messages_pass_wake_limit(self):
        """#1115: WAKE_LIMIT left 427 messages unread on 12-08; the coordinator's dispatches always go out."""
        with mock.patch.object(svc, "WAKE_LIMIT", 1):
            await self.a.run(["send", "alice@m1", "one"], "bob@m2")
            await self.a.run(["send", "alice@m1", "two"], "bob@m2")
            await self.a.run(["send", "alice@m1", "dispatch"], "coordinator@m1")
            await asyncio.sleep(0.5)
        got = [(w, s, t) for _, w, s, t in self.delivered if w == "alice@m1"]
        self.assertEqual([t for _, _, t in got], ["one", "dispatch"])  # "two" stays in the inbox

    async def test_wake_limit_messages_are_delivered_later(self):
        """#2637: WAKE_LIMIT left agent mail in the inbox and nothing gave it to the agent later. The duty loop
        now delivers the held messages in one delivery when the limit lets the agent wake; a restart keeps them."""
        with mock.patch.object(svc, "WAKE_LIMIT", 1):
            await self.a.run(["send", "alice@m1", "one"], "bob@m2")
            await self.a.run(["send", "alice@m1", "two"], "bob@m2")
            await self.a.run(["send", "alice@m1", "three", "--task", "7"], "carol@m3")
            await asyncio.sleep(0.5)
            self.assertEqual([t for _, w, _, t in self.delivered if w == "alice@m1"], ["one"])
            await self.a.deliver_wake_held()  # the limit still holds them
            self.assertEqual(len([d for d in self.delivered if d[1] == "alice@m1"]), 1)
            self.assertEqual(len(self.a._wake_held()["alice@m1"]), 2)
            later = time.time() + 3601
            with mock.patch.object(svc.time, "time", lambda: later):
                await self.a.deliver_wake_held()
                await self.a.deliver_wake_held()  # only once
        got = [d for d in self.delivered if d[1] == "alice@m1"]
        self.assertEqual(len(got), 2)
        _, _, sender, text = got[1]
        self.assertEqual(sender, "harness")
        self.assertIn("2 worklog message(s)", text)
        self.assertIn("bob@m2: two", text)
        self.assertIn("carol@m3 re #7: three", text)
        self.assertEqual(self.a._wake_held(), {})
        ok, inbox = await self.a.run(["inbox"], "alice@m1")  # the delivery marks nothing read
        self.assertIn("two", inbox)

    async def test_wake_held_skips_read_messages_and_retries_a_failed_delivery(self):
        with mock.patch.object(svc, "WAKE_LIMIT", 1):
            await self.a.run(["send", "alice@m1", "one"], "bob@m2")
            await self.a.run(["send", "alice@m1", "two"], "bob@m2")
            await asyncio.sleep(0.5)
            later = time.time() + 3601

            async def broken(worker, sender, text):
                raise RuntimeError("bot busy")

            deliver, self.a.deliver = self.a.deliver, broken
            with mock.patch.object(svc.time, "time", lambda: later):
                await self.a.deliver_wake_held()
            self.assertEqual(len(self.a._wake_held()["alice@m1"]), 1)  # kept for the next duty turn
            self.a.deliver = deliver
            await self.a.run(["inbox"], "alice@m1")  # the agent read its inbox itself
            with mock.patch.object(svc.time, "time", lambda: later + 3601):
                await self.a.deliver_wake_held()
        self.assertEqual([t for _, w, _, t in self.delivered if w == "alice@m1"], ["one"])
        self.assertEqual(self.a._wake_held(), {})

    async def test_simultaneous_claims_one_winner_everywhere(self):
        await self.a.run(["add", "Speed up reconstructor", "--files", "r.py"], "alice@m1")
        (oa, _), (ob, tb) = await asyncio.gather(self.a.run(["claim", "1"], "alice@m1"),
                                                 self.b.run(["claim", "1"], "bob@m2"))
        self.assertNotEqual(oa, ob)
        await asyncio.sleep(0.3)
        winner = "alice@m1" if oa else "bob@m2"
        self.assertEqual(self.a.state.tasks[1].owner, winner)
        self.assertEqual(self.b.state.tasks[1].owner, winner)
        self.assertTrue(any(m.content.startswith("❌ refused") for m in self.channel.msgs))

    async def test_link_job_is_checked_on_the_bot_that_polls_it(self):
        """#850: `wl link N --job ID` with no job folder is refused; a reconstruction id links its job folder."""
        jobs = Path(self.tmp.name) / "jobs"
        (jobs / "0cd733e254a4" / "work").mkdir(parents=True)
        (jobs / "0cd733e254a4" / "job.json").write_text('{"state": "running"}')
        (jobs / "0cd733e254a4" / "work" / "reconstruct.json").write_text(
            '{"reconstruction_id": "47683ac6-eb33-49d8-b8fa-178e2e2fe319"}')
        await self.a.run(["add", "Build"], "alice@m1")
        with mock.patch.object(config, "IDLEMON_JOB_DIRS", [str(jobs)]):
            ok, text = await self.a.run(["link", "1", "--job", "deadbeef00"], "alice@m1")
            self.assertFalse(ok)
            self.assertIn("Nothing linked", text)
            self.assertIn("reconstruction id", text)
            self.assertEqual(self.a.state.tasks[1].links, [])
            ok, text = await self.a.run(["link", "1", "--job", "47683ac6"], "alice@m1")
            self.assertTrue(ok, text)
            self.assertIn("reconstruction 47683ac6 is job 0cd733e254a4", text)
            self.assertEqual([x["target"] for x in self.a.state.tasks[1].links], ["0cd733e254a4"])
            ok, _ = await self.a.run(["link", "1", "--off", "--job", "nope"], "alice@m1")
            self.assertFalse(ok)  # --off is not checked against the job folders: there is no such link

    async def test_feed_key_local_only_and_not_posted(self):
        keys = Path(self.tmp.name) / "feed_keys.json"
        with mock.patch.object(config, "FEED_KEYS_FILE", keys):
            posted = len(self.channel.msgs)
            ok, text = await self.a.run(["feed-key", "add", "do", "--topic", "placeframe"], "human:me")
            self.assertFalse(ok)  # /worklog in Discord: the key would be posted
            self.assertFalse(keys.exists())
            ok, text = await self.a.run(["feed-key", "add", "do", "--topic", "placeframe"], "human:me", private=True)
            self.assertTrue(ok)
            key = text.split("\n")[1]
            self.assertNotIn(key, keys.read_text())
            self.assertEqual(len(self.channel.msgs), posted)  # no worklog event
            self.assertTrue((await self.a.run(["feed-key", "revoke", "do"], "human:me"))[0])

    async def test_checkin_updates_dashboard_without_chat_repost_and_mail_delivered(self):
        await self.b.run(["add", "Rebase", "--topic", "harness", "--files", "x.py"], "bob@m2")
        await self.b.run(["claim", "1"], "bob@m2")
        ok, _ = await self.b.run(["checkin", "1", "rebased onto main, tests running"], "bob@m2")
        self.assertTrue(ok)
        await self.a.run(["send", "bob@m2", "ping me when done", "--task", "1"], "alice@m1")
        await asyncio.sleep(0.3)
        self.assertEqual(self.notified, [])
        self.assertEqual(self.delivered, [(2, "bob@m2", "alice@m1", "(re #1) ping me when done")])

        async with ClientSession() as client:
            async with client.get(f"{self.b.url}/state") as response:
                self.assertEqual(response.status, 403)
            async with client.get(
                f"{self.b.url}/state", headers={"X-Worklog-Token": self.b.token}
            ) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                data = await response.json()
            async with client.get(f"{self.b.url}/?token={self.b.token}") as response:
                self.assertEqual(response.status, 200)
                self.assertIn("text/html", response.content_type)
                self.assertIn("Cache-Control", response.headers)
                html = await response.text()
        self.assertEqual(data["tasks"][0]["progress"], "rebased onto main, tests running")
        self.assertEqual(data["tasks"][0]["topic"], "harness")
        self.assertIn("WORKLOG", html.upper())
        with mock.patch.object(config, "PUBLIC_BASE_URL", "https://agents.example.com"):
            self.assertEqual(
                self.b.dashboard_url(), f"https://agents.example.com/agents/_worklog/{self.b.token}/"
            )

    async def test_dashboard_reply_persists_and_immediately_notifies_owner(self):
        await self.b.run(["add", "Review blocked work", "--topic", "harness"], "bob@m2")
        await self.b.run(["claim", "1"], "bob@m2")

        async with ClientSession() as client:
            async with client.post(
                f"{self.b.url}/reply", json={"task": 1, "text": "Is this still blocked?"}
            ) as response:
                self.assertEqual(response.status, 403)
            for body in (
                {"task": 1, "text": " "}, {"task": True, "text": "invalid"},
                {"task": "1", "text": "invalid"}, {"task": 999, "text": "missing"},
            ):
                async with client.post(
                    f"{self.b.url}/reply", json=body, headers={"X-Worklog-Token": self.b.token}
                ) as response:
                    self.assertEqual(response.status, 400)
            async with client.post(
                f"{self.b.url}/reply", json={"task": 1, "text": "  Is this still blocked?  "},
                headers={"X-Worklog-Token": self.b.token},
            ) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                reply = await response.json()
            async with client.get(
                f"{self.b.url}/state", headers={"X-Worklog-Token": self.b.token}
            ) as response:
                data = await response.json()

        self.assertTrue(reply["ok"])
        self.assertEqual(reply["thread"]["text"], "Is this still blocked?")
        message = self.b.state.messages[-1]
        self.assertEqual((message.task, message.sender, message.to, message.text),
                         (1, "human:dashboard", "bob@m2", "Is this still blocked?"))
        self.assertEqual(data["tasks"][0]["thread"][-1], reply["thread"])
        self.assertEqual(self.delivered, [
            (2, "bob@m2", "human:dashboard", "(re #1) Is this still blocked?"),
        ])

    async def test_dashboard_reply_to_a_blocked_item_takes_it_off_the_queue(self):
        """#2701: a reply to a block is a note; the item goes back to its owner, who gets the reply."""
        await self.b.run(["add", "Install", "--topic", "harness"], "bob@m2")
        await self.b.run(["claim", "1"], "bob@m2")
        await self.b.run(["block", "1", "Run: `sudo true`"], "bob@m2")
        async with ClientSession() as client:
            async with client.post(f"{self.b.url}/reply", json={"task": 1, "text": "it failed: E: boom"},
                                   headers={"X-Worklog-Token": self.b.token}) as response:
                self.assertEqual(response.status, 200)
                reply = await response.json()
        self.assertEqual(reply["unblocked"], "claimed by bob@m2")
        task = self.b.state.tasks[1]
        self.assertEqual((task.status, task.owner), ("claimed", "bob@m2"))
        self.assertIn(("human:dashboard", "[user reply] it failed: E: boom"), [n[1:] for n in task.notes])
        message = self.b.state.messages[-1]
        self.assertEqual((message.task, message.sender, message.to), (1, "human:dashboard", "bob@m2"))
        self.assertIn("it failed: E: boom", message.text)

    async def test_dashboard_reply_to_an_open_item_is_a_note_on_the_item(self):
        await self.b.run(["add", "Open work", "--topic", "harness"], "bob@m2")
        headers = {"X-Worklog-Token": self.b.token}

        async with ClientSession() as client:
            async with client.post(f"{self.b.url}/reply", json={"task": 1, "text": "  Extra context  "},
                                   headers=headers) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                reply = await response.json()
            async with client.post(f"{self.b.url}/reply", json={"task": 1, "text": "from a person"},
                                   headers={**headers, "Tailscale-User-Login": "jo@example.com"}) as response:
                self.assertEqual(response.status, 200)
            async with client.get(f"{self.b.url}/state", headers=headers) as response:
                data = await response.json()

        self.assertTrue(reply["ok"])
        self.assertIsNone(reply["thread"])  # no message: nobody is notified
        notes = self.b.state.tasks[1].notes
        self.assertEqual(notes[0][1:], ("human:dashboard", "[comment] Extra context"))
        self.assertEqual(notes[1][1:], ("jo@example.com", "[comment] from a person"))
        self.assertEqual(data["tasks"][0]["notes"][0]["text"], "[comment] Extra context")
        self.assertEqual(self.b.state.tasks[1].status, "open")
        self.assertEqual(self.delivered, [])

    async def reply_as(self, num, text, login="jo@example.com"):
        headers = {"X-Worklog-Token": self.b.token, "Tailscale-User-Login": login}
        async with ClientSession() as client:
            async with client.post(f"{self.b.url}/reply", json={"task": num, "text": text},
                                   headers=headers) as response:
                return response.status, await response.json()

    async def test_dashboard_reply_on_a_done_item_reopens_it(self):
        # #447: "done" but not finished. The reply reopens the item, stays on it as a
        # [reopened] note, and goes to the agent that did it.
        await self.b.run(["add", "Fix the button", "--topic", "harness"], "jo@example.com")
        await self.b.run(["claim", "1"], "bob@m2")
        await self.b.run(["done", "1", "fixed"], "bob@m2")
        await self.b.run(["pass", "1", "not mine"], "alice@m1")
        await asyncio.sleep(0.3)
        status, reply = await self.reply_as(1, "  The button still does nothing.  ")
        await asyncio.sleep(0.3)
        self.assertEqual(status, 200)
        self.assertTrue(reply["ok"])
        self.assertEqual((reply["reopened"], reply["status"], reply["agent"]), (True, "open", "bob@m2"))
        for bot in (self.a, self.b):
            task = bot.state.tasks[1]
            self.assertEqual((task.status, task.owner, task.passes), ("open", "", {}))
            self.assertEqual(task.notes[-1][1:], ("jo@example.com", "[reopened] The button still does nothing."))
            self.assertEqual(bot.state.ready()[0].num, 1)
        message = self.b.state.messages[-1]
        self.assertEqual((message.sender, message.to, message.task), ("jo@example.com", "bob@m2", 1))
        self.assertIn("was done; jo@example.com reopened it", message.text)
        self.assertIn("The reply: The button still does nothing.", message.text)
        self.assertEqual([(w, s) for _, w, s, _ in self.delivered], [("bob@m2", "jo@example.com")])

    async def test_dashboard_reply_on_a_dropped_item_reopens_it(self):
        await self.b.run(["add", "Old idea", "--topic", "harness"], "bob@m2")
        await self.b.run(["claim", "1"], "bob@m2")
        await self.b.run(["checkin", "1", "started"], "bob@m2")
        await self.b.run(["release", "1"], "bob@m2")
        await self.b.run(["drop", "1", "not needed", "--force"], "jo@example.com")  # the person is now its owner
        await asyncio.sleep(0.3)
        self.assertEqual(self.b.state.tasks[1].owner, "jo@example.com")
        status, reply = await self.reply_as(1, "We need it after all.")
        await asyncio.sleep(0.3)
        self.assertEqual((status, reply["agent"]), (200, "bob@m2"))  # the agent of the last check-in
        task = self.a.state.tasks[1]
        self.assertEqual((task.status, task.owner), ("open", ""))
        self.assertEqual(task.notes[-1][2], "[reopened] We need it after all.")
        self.assertEqual(self.b.state.messages[-1].to, "bob@m2")

    async def test_dashboard_reply_on_a_done_item_with_no_agent_only_reopens(self):
        await self.b.run(["add", "Manual", "--topic", "harness"], "jo@example.com")
        await self.b.run(["done", "1", "did it"], "jo@example.com")
        await asyncio.sleep(0.3)
        status, reply = await self.reply_as(1, "Not quite.")
        await asyncio.sleep(0.3)
        self.assertEqual((status, reply["ok"], reply["agent"]), (200, True, None))
        self.assertEqual(self.b.state.tasks[1].status, "open")
        self.assertEqual(self.b.state.tasks[1].notes[-1][2], "[reopened] Not quite.")
        self.assertEqual(self.delivered, [])

    async def test_long_wl_send_is_delivered_once_and_whole(self):
        text = "".join(f"step {i}: `x` = \"y\" 🧩\n" for i in range(450)).strip()
        self.assertGreater(len(text), 9000)
        ok, outcome = await self.a.run(["send", "bob@m2", text], "alice@m1")
        self.assertTrue(ok, outcome)
        await asyncio.sleep(0.3)
        self.assertEqual(self.delivered, [(2, "bob@m2", "alice@m1", text)])
        self.assertGreater(sum("part" in m.content for m in self.channel.msgs), 1)
        for bot in (self.a, self.b):
            self.assertEqual(bot.state.messages[-1].text, text)

    async def test_long_message_whose_part_arrives_late_is_delivered_after_replay(self):
        now = time.time()
        events = split_event({"op": "send", "by": "alice@m1", "to": "bob@m2", "text": "z" * 4000})
        msgs = [NS(id=(int(now * 1000) - EPOCH_MS) << 22 | (900 + i), author=NS(bot=True, id=1),
                   content=encode(ev, line)) for i, (ev, line) in enumerate(events)]
        for m in msgs[1:] + msgs[:1]:  # the first part arrives last
            await self.b.ingest(m)
        self.assertEqual(self.delivered, [(2, "bob@m2", "alice@m1", "z" * 4000)])

    async def test_discord_error_is_an_answer_not_an_exception(self):
        async def refuse(content):
            raise svc.discord.HTTPException(NS(status=400, reason="Bad Request"),
                                            "In content: Must be 2000 or fewer in length.")

        with mock.patch.object(self.a.channel, "send", refuse):
            ok, text = await self.a.run(["send", "bob@m2", "hi"], "alice@m1")
        self.assertFalse(ok)
        self.assertIn("Discord refused", text)

    async def test_long_dashboard_reply_and_limit(self):
        await self.b.run(["add", "Debug", "--topic", "harness"], "bob@m2")
        await self.b.run(["claim", "1"], "bob@m2")
        text = "\n".join(f"{i}: µ=3° × 2 ± 0.1 ≤ 5 → |a| < b > c, axes (-x, z, y) `x`"
                         for i in range(160))  # about 9,000 characters, as pasted from a session
        headers = {"X-Worklog-Token": self.b.token}
        async with ClientSession() as client:
            async with client.post(f"{self.b.url}/reply", json={"task": 1, "text": "x" * (TEXT_MAX + 1)},
                                   headers=headers) as response:
                self.assertEqual(response.status, 400)
            async with client.post(f"{self.b.url}/reply", json={"task": 1, "text": text},
                                   headers=headers) as response:
                self.assertEqual(response.status, 200)
                reply = await response.json()
        self.assertEqual(reply["thread"]["text"], text.strip())
        self.assertEqual(self.delivered, [(2, "bob@m2", "human:dashboard", "(re #1) " + text.strip())])

    async def test_dashboard_drop_drops_task_and_tells_owner(self):
        await self.b.run(["add", "Stale work", "--topic", "harness"], "bob@m2")
        await self.b.run(["claim", "1"], "bob@m2")
        await self.b.run(["add", "No owner", "--topic", "harness"], "bob@m2")
        auth = {"X-Worklog-Token": self.b.token}

        async with ClientSession() as client:
            async with client.post(f"{self.b.url}/drop", json={"task": 1}) as response:
                self.assertEqual(response.status, 403)
            for body in ({"task": "1"}, {"task": True}, {"task": 999}, {"task": 1, "reason": 5},
                         {"task": 1, "reason": "x" * 2001}):
                async with client.post(f"{self.b.url}/drop", json=body, headers=auth) as response:
                    self.assertEqual(response.status, 400, body)
            self.assertEqual(self.b.state.tasks[1].status, "claimed")
            async with client.post(f"{self.b.url}/drop", json={"task": 1, "reason": " Not needed now "},
                                   headers=auth) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertTrue((await response.json())["ok"])
            async with client.post(f"{self.b.url}/drop", json={"task": 1}, headers=auth) as response:
                self.assertEqual(response.status, 409)
            async with client.post(f"{self.b.url}/drop", json={"task": 2}, headers=auth) as response:
                self.assertEqual(response.status, 200)

            task = self.b.state.tasks[1]
            self.assertEqual((task.status, task.owner), ("dropped", "bob@m2"))
            self.assertEqual(task.notes[-1][1:], ("human:dashboard", "[dropped] Not needed now"))
            self.assertEqual(self.b.state.tasks[2].status, "dropped")
            self.assertEqual(self.b.state.tasks[2].notes[-1][2], "[dropped] Dropped from the dashboard")

            # A reply on a dropped item reopens it (#447) and goes to its agent.
            async with client.post(f"{self.b.url}/reply", json={"task": 1, "text": "Why dropped?"},
                                   headers={**auth, "Tailscale-User-Login": "jo@example.com"}) as response:
                self.assertEqual(response.status, 200)
                self.assertTrue((await response.json())["reopened"])

        self.assertEqual(self.b.state.tasks[1].status, "open")
        self.assertEqual(self.delivered[0], (
            2, "bob@m2", "human:dashboard",
            "(re #1) The user dropped #1 from the dashboard. Stop work on it. Reason: Not needed now"))
        self.assertEqual(self.delivered[1][1:3], ("bob@m2", "jo@example.com"))
        self.assertIn("The reply: Why dropped?", self.delivered[1][3])

    async def test_update_all_reaches_every_bot_and_collects_results(self):
        calls = []

        def on_update(service):
            async def run(req, request):
                calls.append((service.machine, req, request["force"]))
                await service.report_update(req, True, "pulled; restarting", "aaa", "bbb")
            return run

        self.a.on_update, self.b.on_update = on_update(self.a), on_update(self.b)
        self.assertEqual(self.a.bot_machines(), {"m1", "m2"})
        ok, _ = await self.a.post({"op": "update", "by": "human:tester", "force": True,
                                   "machine": "m1", "channel": 55})
        self.assertTrue(ok)
        await asyncio.sleep(1.0)
        req = next(iter(self.a.state.updates))
        self.assertEqual(sorted(calls), [("m1", req, True), ("m2", req, True)])
        for service in (self.a, self.b):
            u = service.state.updates[req]
            self.assertEqual((u["machine"], u["channel"], u["by"]), ("m1", 55, "human:tester"))
            self.assertEqual(sorted(u["results"]), ["m1", "m2"])
            self.assertEqual(u["results"]["m2"]["new"], "bbb")
        self.assertEqual(self.a.missed_updates(), [])

        # A bot that starts later (it was offline) runs the request it missed, once.
        late = []

        async def late_update(req, request):
            late.append(req)

        with mock.patch.object(svc.WorklogService, "_serve", mock.AsyncMock()):
            c = await self.bot(3)
        c.machine = "m3"
        self.assertEqual(c.missed_updates(), [req])
        c.on_update = late_update
        c._start_update(req)
        await asyncio.sleep(0.05)
        self.assertEqual(late, [req])
        self.assertEqual(c.missed_updates(now=time.time() + svc.UPDATE_CATCH_UP + 1), [])

    async def test_wl_update_asks_every_bot_and_runs_here_once(self):
        calls, cancels = [], []

        def on_update(service):
            async def run(req, request):
                calls.append((service.machine, req, request["force"], request["by"]))
                await service.report_update(req, True, "pulled; restarting", "aaa", "bbb")
            return run

        async def cancel(who):
            cancels.append(who)
            return "dropped here"

        self.a.on_update, self.b.on_update = on_update(self.a), on_update(self.b)
        self.a.on_update_cancel = cancel
        self.assertEqual(await self.a.run(["update", "--status"], ""), (True, "(no update request yet)"))
        ok, text = await self.a.run(["update"], "alice@m1")
        self.assertTrue(ok, text)
        req = next(iter(self.a.state.updates))
        self.assertIn(f"update request {req}:", text)
        self.assertIn("Asked: m1, m2", text)
        self.assertIn("wl update --status", text)
        await asyncio.sleep(1.0)
        # The poster's own event comes back from the gateway too: it runs once on each machine.
        self.assertEqual(sorted(calls), [("m1", req, False, "alice@m1"), ("m2", req, False, "alice@m1")])
        await self.a.ingest(next(m for m in self.channel.msgs if m.id == req))
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.a.state.updates[req]["machine"], "m1")
        ok, status = await self.a.run(["update", "--status"], "alice@m1")
        self.assertTrue(ok)
        self.assertIn(f"update request {req}: alice@m1", status)
        self.assertIn("ok   m1 aaa -> bbb: pulled; restarting", status)
        self.assertIn("ok   m2 aaa -> bbb: pulled; restarting", status)
        self.assertNotIn("no answer", status)

        # --force: a person, or an agent of the harness topic; not other agents.
        ok, text = await self.a.run(["update", "--force"], "alice@m1")
        self.assertFalse(ok)
        self.assertIn("harness topic", text)
        self.assertEqual(len(self.a.state.updates), 1)
        ok, _ = await self.a.run(["update", "--force", "--as", "harness-2@m1/sub-1"], "alice@m1")
        self.assertTrue(ok)
        ok, _ = await self.a.run(["update", "--force"], "human:jo")
        self.assertTrue(ok)
        await asyncio.sleep(1.0)
        forced = sorted(r for r, u in self.a.state.updates.items() if u["force"])
        self.assertEqual(len(forced), 2)
        self.assertEqual([u["by"] for r, u in sorted(self.a.state.updates.items())][1:],
                         ["harness-2@m1/sub-1", "human:jo"])
        self.assertEqual(sum(1 for c in calls if c[0] == "m1"), 3)  # each request ran here once

        # --cancel stays on this machine: no event.
        before = len(self.channel.msgs)
        self.assertEqual(await self.a.run(["update", "--cancel"], "alice@m1"), (True, "dropped here"))
        self.assertEqual(cancels, ["alice@m1"])
        self.assertEqual(len(self.channel.msgs), before)

    async def test_update_event_posted_by_a_script_with_this_bots_token_runs_here(self):
        """#560: an update event this bot did not post through its API (a script that used this
        machine's token) still reaches it through the gateway, and runs once."""
        calls = []

        async def run(req, request):
            calls.append(req)

        self.a.on_update = run
        ev = {"op": "update", "by": "harness-2@m1", "force": False, "machine": "m1"}
        m = await self.channel.send(encode(ev, summary(ev)), 1)
        await asyncio.sleep(0.5)
        await self.a.ingest(m)  # the same message again (a resync): not run again
        self.assertEqual(calls, [m.id])

    async def test_dashboard_topic_note_and_link_from_tailscale_user(self):
        auth = {"X-Worklog-Token": self.b.token, "Tailscale-User-Login": "jo@example.com"}
        async with ClientSession() as client:
            for body in ({"note": "x"}, {"topic": " ", "note": "x"}, {"topic": "a", "note": 5},
                         {"topic": "a", "note": "x" * 4001}, {"topic": "a"},
                         {"topic": "a", "link": "ftp://nope"}):
                async with client.post(f"{self.b.url}/topic", json=body, headers=auth) as response:
                    self.assertEqual(response.status, 400, body)
            async with client.post(f"{self.b.url}/topic", json={"topic": "Harness", "note": "Use /update all"},
                                   headers=auth) as response:
                self.assertEqual(response.status, 200)
            async with client.post(f"{self.b.url}/topic", json={"topic": "harness", "link": "https://h.ts.net/",
                                                                "label": "Worklog"}, headers=auth) as response:
                self.assertEqual(response.status, 200)
            async with client.post(f"{self.b.url}/area", json={"area": "harness", "note": "old endpoint"},
                                   headers=auth) as response:
                self.assertEqual(response.status, 200)  # the old endpoint still works
        await asyncio.sleep(0.3)
        for service in (self.a, self.b):
            info = service.state.topics["harness"]
            self.assertEqual(info["links"], {"Worklog": "https://h.ts.net/"})
            self.assertEqual(info["notes"][0][1:], ("jo@example.com", "Use /update all"))
            self.assertEqual(info["notes"][1][1:], ("jo@example.com", "old endpoint"))

    async def test_dashboard_add_creates_open_work_item_for_topic(self):
        auth = {"X-Worklog-Token": self.b.token, "Tailscale-User-Login": "jo@example.com"}
        async with ClientSession() as client:
            async with client.post(f"{self.b.url}/add", json={"title": "x", "topic": "a"}) as response:
                self.assertEqual(response.status, 403)
            for body in ({"topic": "a"}, {"title": " ", "topic": "a"}, {"title": "x"}, {"title": "x", "topic": " "},
                         {"title": "x" * 201, "topic": "a"}, {"title": "x", "topic": "a" * 61},
                         {"title": "x", "topic": "a", "desc": "d" * (TEXT_MAX + 1)}, {"title": "x", "topic": "a", "prio": 4},
                         {"title": "x", "topic": "a", "prio": "1"}, {"title": 5, "topic": "a"}, ["x"]):
                async with client.post(f"{self.b.url}/add", json=body, headers=auth) as response:
                    self.assertEqual(response.status, 400, body)
            async with client.post(f"{self.b.url}/add", headers=auth,
                                   json={"title": " -Fix the mapper ", "desc": "--see notes", "topic": "mapper",
                                         "prio": 1}) as response:
                self.assertEqual(response.status, 200)
                data = await response.json()
            async with client.post(f"{self.b.url}/add", headers=auth,
                                   json={"title": "Legacy body", "area": "mapper"}) as response:
                self.assertEqual(response.status, 200)  # the old body field still works
            async with client.post(f"{self.b.url}/add", headers=auth,
                                   json={"title": "Plan", "topic": "a", "desc": "p" * TEXT_MAX}) as response:
                self.assertEqual(response.status, 200)  # a description of the limit
        self.assertTrue(data["ok"], data)
        num = data["num"]
        self.assertIsInstance(num, int)
        self.assertIn(f"added #{num}", data["text"])
        await asyncio.sleep(0.3)
        for service in (self.a, self.b):
            task = service.state.tasks[num]
            self.assertEqual((task.title, task.desc, task.topic, task.prio, task.status, task.owner, task.created_by),
                             ("-Fix the mapper", "--see notes", "mapper", 1, "open", "", "jo@example.com"))

    async def test_dashboard_events_stream_a_notice_after_each_change(self):
        async with ClientSession() as client:
            async with client.get(f"{self.b.url}/events") as response:
                self.assertEqual(response.status, 403)
            async with client.get(f"{self.b.url}/events", headers={"X-Worklog-Token": self.b.token}) as response:
                self.assertEqual(response.headers["Content-Type"], "text/event-stream")
                self.assertEqual(await response.content.readline(), b"retry: 3000\n")
                await response.content.readline()
                await self.a.run(["add", "Live task", "--topic", "harness"], "alice@m1")
                line = await asyncio.wait_for(response.content.readline(), 5)
                self.assertTrue(line.startswith(b"data: "), line)

    async def test_message_to_a_subagent_reaches_its_parent(self):
        await self.b.run(["add", "Sub work", "--topic", "harness"], "bob@m2/sub-1")
        self.delivered.clear()
        ok, _ = await self.a.run(["send", "bob@m2/sub-1", "Is this still blocked?", "--task", "1"], "jo@example.com")
        self.assertTrue(ok)
        await asyncio.sleep(0.4)
        self.assertEqual(self.delivered, [
            (2, "bob@m2", "jo@example.com", "(re #1) (to bob@m2/sub-1) Is this still blocked?"),
        ])

    async def test_status_passes_through_active_turn_details(self):
        self.a.activity = lambda w: "turn running 40m, last output 35m ago" if w == "alice@m1" else None
        ok, text = await self.a.run(["status", "--all"], "")
        self.assertIn("alice@m1", text)
        self.assertIn("turn running 40m, last output 35m ago", text)

    async def test_terminal_sessions_lapsed_claim_released_once(self):
        await self.a.run(["add", "Migrate hdd"], "alice@m1")
        await self.b.run(["claim", "1"], "term@m2")  # a terminal session using bot b's wl
        await asyncio.sleep(0.3)
        later = time.time() + svc.CHECKIN_EVERY + 60
        with mock.patch.object(svc.time, "time", return_value=later):
            self.assertEqual(self.a._orphans(later), [])  # b posted the claim: b's job
            await asyncio.gather(self.a._check_claims(), self.b._check_claims())
        await asyncio.sleep(0.3)
        task = self.a.state.tasks[1]
        self.assertEqual((task.status, task.owner), ("open", ""))
        mail = [m for m in self.a.state.messages if m.to == "term@m2"]
        self.assertEqual(len(mail), 1)
        self.assertIn("released", mail[0].text)

    async def test_subagent_claim_of_another_bots_agent_is_not_released_here(self):  # #1115
        await self.a.run(["add", "Long job"], "alice@m1")
        await self.a.run(["claim", "1"], "alice@m1/sub-1")
        await asyncio.sleep(0.3)
        later = time.time() + 3 * svc.CHECKIN_EVERY
        self.assertEqual(self.b._orphans(later), [])  # alice runs on bot a: bot b never releases it
        self.assertEqual([t.num for t in self.a._orphans(later)], [1])

    async def subagents(self):
        for sub in ("alice@m1/sub-1", "alice@m1/sub-2"):  # a subagent is known after its first event
            await self.a.run(["add", f"work of {sub}"], sub)
        await asyncio.sleep(0.3)

    async def test_mail_never_returns_to_the_sending_session(self):
        await self.subagents()
        await self.a.run(["send", "alice@m1/sub-1", "start on the parser"], "alice@m1")  # agent -> own subagent
        await self.a.run(["send", "alice@m1/sub-2", "I changed x.py"], "alice@m1/sub-1")  # sibling subagent
        await asyncio.sleep(0.3)
        self.assertEqual([d for d in self.delivered if d[1] == "alice@m1"], [])
        self.assertEqual(len([m for m in self.a.state.messages if m.to.startswith("alice@m1/")]), 2)

    async def test_subagent_mail_reaches_its_parent_and_others_reach_the_parent(self):
        await self.subagents()
        await self.a.run(["send", "alice@m1", "tests pass"], "alice@m1/sub-1")  # subagent -> parent
        await self.b.run(["send", "alice@m1/sub-1", "rebase done"], "bob@m2")  # other agent -> x/sub-N
        await asyncio.sleep(0.3)
        self.assertEqual([d[1:] for d in self.delivered if d[1] == "alice@m1"], [
            ("alice@m1", "alice@m1/sub-1", "tests pass"),
            ("alice@m1", "bob@m2", "(to alice@m1/sub-1) rebase done"),
        ])

    async def test_active_overdue_claim_is_kept_without_notice_spam(self):
        await self.a.run(["add", "Keep active turn", "--topic", "x"], "alice@m1")
        await self.a.run(["claim", "1"], "alice@m1")
        await asyncio.sleep(0.3)
        self.a.active = lambda worker: worker == "alice@m1"
        claimed_at = self.a.state.tasks[1].checkin_at
        later = claimed_at + svc.CHECKIN_EVERY + 1
        with mock.patch.object(svc.time, "time", return_value=later):
            await self.a._check_claims()
            await self.a._check_claims()

        task = self.a.state.tasks[1]
        self.assertGreater(task.checkin_at, claimed_at)
        self.assertFalse(task.lapsed(time.time()))
        self.assertEqual((task.status, task.owner), ("claimed", "alice@m1"))
        # The heartbeat needs nothing from the agent: no message, so no stale reminder turn later.
        self.assertEqual([d for d in self.delivered if d[:3] == (1, "alice@m1", "harness")], [])

        self.a.idle_for = lambda worker: 20 * 60
        self.assertEqual(self.a._offer_plan(later), [])
        ok, outcome = await self.b.run(["claim", "1"], "bob@m2")
        self.assertFalse(ok)
        self.assertIn("held by alice@m1", outcome)
        self.assertEqual(self.a.state.tasks[1].owner, "alice@m1")

    async def test_active_overdue_claim_releases_and_offers_after_cleanup(self):
        await self.a.run(["add", "Finish active turn", "--topic", "x"], "alice@m1")
        await self.a.run(["claim", "1"], "alice@m1")
        await asyncio.sleep(0.3)
        self.a.active = lambda worker: True
        later = self.a.state.tasks[1].checkin_at + svc.CHECKIN_EVERY + 1
        with mock.patch.object(svc.time, "time", return_value=later):
            await self.a._check_claims()
            await self.a._check_claims()
            await self.a._check_claims()
        self.assertEqual([d for d in self.delivered if d[:3] == (1, "alice@m1", "harness")], [])

        self.a.active = lambda worker: False
        later = self.a.state.tasks[1].checkin_at + svc.CHECKIN_EVERY + 1
        with mock.patch.object(svc.time, "time", return_value=later), \
                mock.patch.object(config, "WORKLOG_CHANNEL_ECHO", True):
            await self.a._check_claims()
            await self.a._check_claims()
        task = self.a.state.tasks[1]
        self.assertEqual((task.status, task.owner), ("open", ""))
        releases = [n for n in self.notified if n[:2] == (1, "alice@m1") and "released" in n[2]]
        self.assertEqual(len(releases), 1)
        self.assertIn("no check-in", releases[0][2])

        self.a.idle_for = lambda worker: svc.OFFER_AFTER
        self.assertEqual([(w, t.num) for w, t in self.a._offer_plan(later)], [("alice@m1", 1)])
        self.a.idle_for = lambda worker: svc.OFFER_AFTER - 1
        self.assertEqual(self.a._offer_plan(later), [])

    async def test_heartbeat_only_claim_prompts_then_goes_back_to_the_pool(self):
        # Agent-stall fix (12-07): a running process is not progress.
        await self.a.run(["add", "Heartbeat only", "--topic", "x"], "alice@m1")
        await self.a.run(["claim", "1"], "alice@m1")
        await asyncio.sleep(0.3)
        self.a.active = lambda worker: True
        reports = []

        async def report(text):
            reports.append(text)
        self.a.report = report
        t0 = self.a.state.tasks[1].claimed_at
        with mock.patch.object(svc.time, "time", return_value=t0 + 2 * 3600):
            await self.a._check_claims()
        self.assertEqual([d for d in self.delivered if d[:3] == (1, "alice@m1", "harness")], [])
        with mock.patch.object(svc.time, "time", return_value=t0 + 3 * 3600 + 60):
            await self.a._check_claims()
            await self.a._check_claims()  # one prompt only
        prompts = [d for d in self.delivered if d[:3] == (1, "alice@m1", "harness")]
        self.assertEqual(len(prompts), 1)
        self.assertIn("[Worklog: stalled claims]", prompts[0][3])
        self.assertIn("only automatic heartbeats", prompts[0][3])
        self.assertEqual(self.a.state.tasks[1].status, "claimed")
        self.assertEqual(len(reports), 1)
        with mock.patch.object(svc.time, "time", return_value=t0 + 4 * 3600 + 120):
            await self.a._check_claims()
        task = self.a.state.tasks[1]
        self.assertEqual((task.status, task.owner), ("open", ""))
        self.assertIn("released", self.delivered[-1][3])
        self.assertIn("released from alice@m1", reports[-1])

    async def test_waits_check_ins_prompt_and_release_but_real_progress_keeps_the_claim(self):
        await self.a.run(["add", "Waits for an update", "--topic", "x"], "alice@m1")
        await self.a.run(["add", "Real work", "--topic", "x"], "alice@m1")
        await self.a.run(["claim", "1"], "alice@m1")
        await self.a.run(["claim", "2"], "alice@m1")
        await asyncio.sleep(0.3)
        t0 = self.a.state.tasks[1].claimed_at
        for h in (1, 2, 3):
            with mock.patch.object(svc.time, "time", return_value=t0 + h * 3600):
                await self.a.run(["checkin", "1", "waits for harness update to start"], "alice@m1")
                await self.a.run(["checkin", "2", f"step {h} of the build done"], "alice@m1")
        with mock.patch.object(svc.time, "time", return_value=t0 + 3 * 3600 + 60):
            await self.a._check_claims()
        prompts = [d for d in self.delivered if d[:3] == (1, "alice@m1", "harness")]
        self.assertEqual(len(prompts), 1)
        self.assertIn("#1 (alice@m1)", prompts[0][3])
        self.assertNotIn("#2", prompts[0][3])
        self.assertIn("waits for harness update", prompts[0][3])
        with mock.patch.object(svc.time, "time", return_value=t0 + 4 * 3600 + 120):
            await self.a.run(["checkin", "1", "waits for harness update to start"], "alice@m1")
            await self.a.run(["checkin", "2", "step 4 of the build done"], "alice@m1")
            await self.a._check_claims()
        self.assertEqual(self.a.state.tasks[1].status, "open")
        self.assertEqual((self.a.state.tasks[2].status, self.a.state.tasks[2].owner), ("claimed", "alice@m1"))

    async def test_stall_note_goes_to_the_work_items_creator(self):
        await self.a.register("main@m1", 103, "s3", "claude in /z")
        await self.a.run(["add", "Made by main", "--topic", "x"], "main@m1")
        await self.a.run(["claim", "1"], "alice@m1")
        await asyncio.sleep(0.3)
        self.a.active = lambda worker: True
        t0 = self.a.state.tasks[1].claimed_at
        with mock.patch.object(svc.time, "time", return_value=t0 + 3 * 3600 + 60):
            await self.a._check_claims()
            await asyncio.sleep(0.3)
        to_main = [d for d in self.delivered if d[:2] == (1, "main@m1")]
        self.assertEqual(len(to_main), 1)
        self.assertIn("no progress", to_main[0][3])

    async def test_released_claim_is_not_posted_in_the_channel_by_default(self):
        await self.a.run(["add", "Lapse quietly", "--topic", "x"], "alice@m1")
        await self.a.run(["claim", "1"], "alice@m1")
        await asyncio.sleep(0.3)
        self.a.active = lambda worker: False
        later = self.a.state.tasks[1].checkin_at + svc.CHECKIN_EVERY + 1
        self.assertFalse(config.WORKLOG_CHANNEL_ECHO)
        with mock.patch.object(svc.time, "time", return_value=later):
            await self.a._check_claims()
        self.assertEqual(self.a.state.tasks[1].status, "open")  # the dashboard shows the release
        self.assertEqual(self.notified, [])

    async def test_block_on_the_user_is_not_posted_by_default(self):
        await self.a.run(["add", "Needs a decision", "--topic", "x"], "alice@m1")
        await self.a.run(["claim", "1"], "alice@m1")
        await self.a.run(["block", "1", "Needs user OK: delete the old backups?"], "alice@m1")
        await asyncio.sleep(0.3)
        self.assertFalse(config.WORKLOG_CHANNEL_ECHO)  # the dashboard To-do shows it
        self.assertEqual(self.notified, [])

    @mock.patch.object(config, "WORKLOG_CHANNEL_ECHO", True)
    async def test_block_on_the_user_is_posted_in_the_agents_channel(self):
        await self.a.run(["add", "Needs a decision", "--topic", "x"], "alice@m1")
        await self.a.run(["claim", "1"], "alice@m1")
        ok, _ = await self.a.run(["block", "1", "Needs user OK: delete the old backups?"], "alice@m1")
        self.assertTrue(ok)
        await asyncio.sleep(0.3)
        self.assertEqual(len(self.notified), 1)
        bot_id, worker, text = self.notified[0]
        self.assertEqual((bot_id, worker), (1, "alice@m1"))  # only the bot that runs the agent
        self.assertIn("#1 Needs a decision waits for you", text)
        self.assertIn("delete the old backups?", text)

    @mock.patch.object(config, "WORKLOG_CHANNEL_ECHO", True)
    async def test_block_by_a_subagent_is_posted_in_its_parents_channel(self):
        await self.a.run(["add", "Sub work", "--topic", "x"], "alice@m1/sub-1")
        await self.a.run(["claim", "1"], "alice@m1/sub-1")
        await self.a.run(["block", "1", "run: sudo reboot"], "alice@m1/sub-1")
        await asyncio.sleep(0.3)
        self.assertEqual([n[:2] for n in self.notified], [(1, "alice@m1")])

    @mock.patch.object(config, "WORKLOG_CHANNEL_ECHO", True)
    async def test_block_on_other_work_items_is_not_posted(self):
        await self.a.run(["add", "First"], "alice@m1")
        await self.a.run(["add", "Second", "--after", "1"], "alice@m1")
        await self.a.run(["claim", "2"], "alice@m1")
        await self.a.run(["block", "2", "waits for #1"], "alice@m1")
        await asyncio.sleep(0.3)
        self.assertEqual(self.a.state.tasks[2].status, "blocked")
        self.assertEqual(self.notified, [])

    async def test_idle_agents_are_offered_open_tasks_once(self):
        await self.a.run(["add", "Fix lists", "--prio", "1", "--topic", "x"], "alice@m1")
        await self.a.run(["add", "Port tool", "--prio", "1"], "alice@m1")  # no topic: offered to nobody
        await self.a.run(["add", "Other project", "--prio", "1", "--topic", "y"], "alice@m1")
        await asyncio.sleep(0.3)
        self.a.idle_for = lambda w: 20 * 60
        self.assertEqual(self.a._offer_plan(time.time()), [])  # just added: its creator may add dependencies
        later = time.time() + svc.OFFER_NEW_AFTER + 1
        plan = self.a._offer_plan(later)
        self.assertEqual([(w, t.num) for w, t in plan], [("alice@m1", 1)])  # "x" is in alice's folder /x
        with mock.patch.object(svc.time, "time", return_value=later):
            await self.a._offer_work()
        self.assertEqual(self.delivered[-1][:3], (1, "alice@m1", "harness:offer"))
        self.assertIn("wl claim 1", self.delivered[-1][3])
        self.assertEqual(self.a._offer_plan(later), [])  # one offer per agent per OFFER_GAP
        self.a.idle_for = lambda w: 60  # idle only a minute: no offer
        self.a._offered.clear()
        self.assertEqual(self.a._offer_plan(later), [])

    async def test_idle_agents_are_offered_work_in_subtopics(self):
        await self.a.run(["add", "Sub work", "--prio", "1", "--topic", "z"], "alice@m1")
        await asyncio.sleep(0.3)
        self.a.idle_for = lambda w: 20 * 60
        later = time.time() + svc.OFFER_NEW_AFTER + 1
        self.assertEqual(self.a._offer_plan(later), [])  # "z" is not alice's topic
        await self.a.run(["topic-parent", "z", "x"], "alice@m1")  # "x" (alice's folder) is above it now
        await asyncio.sleep(0.3)
        self.assertEqual([(w, t.num) for w, t in self.a._offer_plan(later)], [("alice@m1", 1)])
        with mock.patch.object(svc.time, "time", return_value=later):
            await self.a._offer_work()
        self.assertIn("(p1, x/z)", self.delivered[-1][3])

    async def test_after_a_restart_the_agent_hears_of_its_subagents_claims(self):
        await self.b.run(["add", "Long build"], "bob@m2")
        await self.b.run(["claim", "1"], "bob@m2/sub-1")
        await self.b.run(["add", "Other"], "bob@m2")
        await self.b.run(["claim", "2"], "bob@m2")  # the agent's own claim: not listed
        await asyncio.sleep(0.3)
        self.b.started_at = self.a.started_at = time.time() + 1  # the restart came after the claims
        self.assertEqual({w: [t.num for t in ts] for w, ts in self.b.orphaned_subagents().items()},
                         {"bob@m2": [1]})
        self.assertEqual(self.a.orphaned_subagents(), {})  # bob runs on bot b
        await self.b._after_restart(delay=0)
        (bot, worker, sender, text) = self.delivered[-1]
        self.assertEqual((bot, worker, sender), (2, "bob@m2", "harness"))
        self.assertIn("#1 Long build (held by bob@m2/sub-1", text)
        # #849: the new subagent claims again first, so a live agent with the same name makes wl warn it.
        self.assertIn("`wl claim <id> --as <name>` first", text)

    async def test_after_a_restart_live_subagents_are_not_called_stopped(self):
        # #849: a subagent that claimed or checked in after the restart runs: the reminder must not name it.
        await self.b.run(["add", "Old build"], "bob@m2")
        await self.b.run(["add", "New build"], "bob@m2")
        await self.b.run(["add", "Checked in"], "bob@m2")
        await self.b.run(["claim", "1"], "bob@m2/sub-1")
        await self.b.run(["claim", "3"], "bob@m2/sub-3")
        await asyncio.sleep(0.3)
        restart = time.time()
        await asyncio.sleep(0.05)
        await self.b.run(["claim", "2"], "bob@m2/sub-2")  # started after the restart
        await self.b.run(["checkin", "3", "still running"], "bob@m2/sub-3")  # survived: it checked in
        await asyncio.sleep(0.3)
        with mock.patch.object(self.b, "started_at", restart):
            self.assertEqual({w: [t.num for t in ts] for w, ts in self.b.orphaned_subagents().items()},
                             {"bob@m2": [1]})
            await self.b._after_restart(delay=0)
        text = self.delivered[-1][3]
        self.assertIn("#1 Old build", text)
        self.assertNotIn("#2 New build", text)
        self.assertNotIn("#3 Checked in", text)
        self.assertIn("still run", text)

    async def test_after_a_restart_no_reminder_when_every_subagent_is_live(self):
        await self.b.run(["add", "New build"], "bob@m2")
        await self.b.run(["claim", "1"], "bob@m2/sub-1")  # after this process started
        await asyncio.sleep(0.3)
        self.assertEqual(self.b.orphaned_subagents(), {})
        n = len(self.delivered)
        await self.b._after_restart(delay=0)
        self.assertEqual(len(self.delivered), n)

    async def test_claim_warns_when_a_live_agent_has_the_same_name(self):
        # #849: a second subagent with the same --as name claims the item of a live one: warn it.
        await self.b.run(["add", "Build"], "bob@m2")
        ok, text = await self.b.run(["claim", "1"], "bob@m2/sub-1")
        self.assertTrue(ok, text)
        self.assertNotIn("warning", text)
        await asyncio.sleep(0.3)
        ok, text = await self.b.run(["claim", "1"], "bob@m2/sub-1")
        self.assertTrue(ok, text)
        self.assertIn("warning: bob@m2/sub-1 already holds #1", text)
        self.assertIn("probably live", text)
        await asyncio.sleep(0.3)
        # The holder's last check-in is older than the restart (the restart stopped it): no warning.
        with mock.patch.object(self.b, "started_at", time.time() + 1):
            ok, text = await self.b.run(["claim", "1"], "bob@m2/sub-1")
        self.assertTrue(ok, text)
        self.assertNotIn("warning", text)
        # Another name, or the agent itself: no warning (the claim rules handle those).
        self.assertEqual(self.b.live_name_warning("bob@m2/sub-2", 1), "")
        self.assertEqual(self.b.live_name_warning("bob@m2", 1), "")

    async def test_block_warns_about_a_sudo_command_without_a_clear_end(self):
        # #2714: the dashboard gives no button for it, so the agent must correct the text at once.
        await self.b.run(["add", "Build"], "bob@m2")
        await self.b.run(["claim", "1"], "bob@m2")
        ok, text = await self.b.run(["block", "1", "run: sudo sh /x/y.sh on the VPS"], "bob@m2")
        self.assertTrue(ok, text)
        self.assertIn("warning: the end of this sudo command is not clear", text)
        ok, text = await self.b.run(["block", "1", "On the VPS run: `sudo sh /x/y.sh`. It installs y."], "bob@m2")
        self.assertTrue(ok, text)
        self.assertNotIn("warning", text)

    async def test_late_event_triggers_replay(self):
        now = time.time()
        sid = lambda t, s: (int(t * 1000) - EPOCH_MS) << 22 | s  # noqa: E731
        add = NS(id=sid(now, 900), author=NS(bot=True, id=9), content=encode(
            {"op": "add", "by": "x", "title": "t"}, "x"))
        late = NS(id=sid(now + 1, 901), author=NS(bot=True, id=9), content=encode(
            {"op": "claim", "by": "bob@m2", "task": 1}, summary({"op": "claim", "by": "bob@m2", "task": 1})))
        early = NS(id=sid(now + 1, 902), author=NS(bot=True, id=9), content=encode(
            {"op": "claim", "by": "alice@m1", "task": 1}, "x"))
        for m in (add, early, late):  # `late` has the earlier id but arrives last
            await self.a.ingest(m)
        self.assertEqual(self.a.state.tasks[1].owner, "bob@m2")

    async def test_lease_yield_flag_file_exit_code_and_waiter_notice(self):
        """#993: a user-test request on a research lease: the flag file, `wl lease-check` exit 3, and the
        requester's notice when the holder does not yield in time."""
        env = {**os.environ, **self.a.env_for("alice@m1")}
        env["WORKLOG_URL"] = self.a.url

        def wl(*args):
            return subprocess.run([sys.executable, str(ROOT / "bin" / "wl"), *args],
                                  env=env, capture_output=True, text=True, timeout=30)

        flag = config.WORKLOG_LEASE_FLAG_DIR / "phone"
        r = await asyncio.to_thread(wl, "lease", "phone", "--prio", "research", "--as", "bob@m2/sub-lat")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual((await asyncio.to_thread(wl, "lease-check", "phone")).returncode, 0)
        r = await asyncio.to_thread(wl, "yield", "phone", "--why", "#954 install")
        self.assertEqual(r.returncode, 1, r.stdout)  # not leased yet
        self.assertIn("Yield requested", r.stdout)
        await asyncio.sleep(0.3)
        r = await asyncio.to_thread(wl, "lease-check", "phone", "--as", "bob@m2/sub-lat")
        self.assertEqual(r.returncode, 3, r.stdout)
        self.assertIn("restore the app network", r.stdout)
        self.assertTrue(flag.is_file())
        self.assertEqual(json.loads(flag.read_text())["by"], "alice@m1")
        # bob's bot delivers the YIELD message to bob (the parent of the subagent)
        self.assertTrue(any(d[0] == 2 and d[1] == "bob@m2" and "YIELD phone" in d[3] for d in self.delivered))
        # the grace ends with no release: the flag goes, and alice's bot tells alice once
        later = time.time() + LEASE_YIELD_GRACE + 5
        self.a.sync_lease_flags(later)
        self.assertFalse(flag.exists())
        await self.a._tell_lease_waiters(later)
        await self.a._tell_lease_waiters(later)
        await self.b._tell_lease_waiters(later)
        told = [d for d in self.delivered if "did not yield in time" in d[3]]
        self.assertEqual([(d[0], d[1]) for d in told], [(1, "alice@m1")])

    async def test_wl_command_end_to_end(self):
        env = {**os.environ, **self.a.env_for("alice@m1")}
        env["WORKLOG_URL"] = self.a.url

        def wl(*args, **extra):
            return subprocess.run([sys.executable, str(ROOT / "bin" / "wl"), *args],
                                  env={**env, **extra}, capture_output=True, text=True, timeout=30)

        r = await asyncio.to_thread(wl, "add", "Profile the API", "--prio", "1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = await asyncio.to_thread(wl, "claim", "1", "starting with py-spy")
        self.assertIn("claimed #1", r.stdout)
        r = await asyncio.to_thread(wl, "checkin", "1", " ".join(["word"] * 11))
        self.assertEqual(r.returncode, 1)
        r = await asyncio.to_thread(wl, "status")
        self.assertIn("alice@m1", r.stdout)
        r = await asyncio.to_thread(wl, "status", WORKLOG_TOKEN="wrong")
        self.assertEqual((r.returncode, r.stdout.strip()), (1, "bad worklog token"))


class DispatchTests(TwoBotBase):
    """Active dispatch: a matching open work item is claimed for an idle agent and
    started as a turn (#406), under the concurrency, backoff and file-overlap rules."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.a.idle_for = lambda w: 20 * 60

    async def add(self, title, topic="x", **options):
        argv = ["add", title, "--topic", topic]
        for key, value in options.items():
            argv += [f"--{key}", str(value)]
        ok, text = await self.a.run(argv, "alice@m1")
        self.assertTrue(ok, text)
        await asyncio.sleep(0.3)

    async def test_idle_agent_gets_a_matching_task_dispatched_and_claimed(self):
        await self.add("Fix lists", prio=1)
        later = time.time() + svc.OFFER_NEW_AFTER + 1
        self.assertEqual([(w, t.num) for w, t in self.a._dispatch_plan(later)], [("alice@m1", 1)])
        with mock.patch.object(svc.time, "time", return_value=later):
            await self.a._dispatch_work()
        task = self.a.state.tasks[1]
        self.assertEqual((task.status, task.owner), ("claimed", "alice@m1"))
        self.assertEqual(task.progress, "dispatched by the harness")
        self.assertEqual(task.notes[-1][2], "[dispatched] to alice@m1 (attempt 1)")
        self.assertEqual(self.a._dispatch_attempts(1), (later, 1))
        (bot, worker, sender, text) = self.delivered[-1]
        self.assertEqual((bot, worker, sender), (1, "alice@m1", "harness:dispatch"))
        self.assertIn("Work item #1 (p1, x) is claimed for you: Fix lists", text)
        self.assertIn("--as alice@m1/sub-1", text)
        self.assertIn('wl done 1 "<result>"', text)
        self.assertIn("wl release 1", text)
        self.assertEqual(self.a._dispatch_plan(later + 2 * svc.OFFER_GAP), [])  # it holds the claim now

    async def test_deferred_item_is_not_dispatched_or_offered_until_its_time(self):
        later = time.time() + svc.OFFER_NEW_AFTER + 1
        until = later + 3600
        await self.add("Later", until=time.strftime("%Y-%m-%dT%H:%M", time.gmtime(until + 60)))
        await self.add("Now")
        await self.a.run(["defer", "2", "--until", time.strftime("%Y-%m-%dT%H:%M", time.gmtime(until + 60))],
                         "alice@m1")
        await asyncio.sleep(0.3)
        for bot in (self.a, self.b):  # every machine has the same "not before" time
            self.assertTrue(bot.state.tasks[1].until > until and bot.state.tasks[2].until > until)
        self.assertEqual(self.a._dispatch_plan(later), [])
        self.a.idle_for = lambda worker: svc.OFFER_AFTER
        self.assertEqual(self.a._offer_plan(later), [])
        self.assertEqual([(w, t.num) for w, t in self.a._dispatch_plan(until + 120)], [("alice@m1", 1)])
        await self.a.run(["defer", "2", "--clear"], "alice@m1")
        await asyncio.sleep(0.3)
        self.assertEqual([t.num for t in self.b.state.ready(now=later)], [2])

    async def test_dispatch_respects_topic_matching(self):
        await self.add("Other project", topic="y")  # not alice's topic
        await self.a.run(["add", "No topic"], "alice@m1")  # no topic: dispatched to nobody
        await asyncio.sleep(0.3)
        later = time.time() + svc.OFFER_NEW_AFTER + 1
        self.assertEqual(self.a._dispatch_plan(later), [])
        self.assertEqual(self.delivered, [])

    async def test_dispatch_skips_files_a_claimed_task_touches(self):
        await self.add("Busy file", files="x.py")
        await self.a.run(["claim", "1"], "alice@m1")
        await self.add("Same file", files="x.py,y.py")
        await self.add("Free file", files="z.py")
        self.assertTrue(self.a.state.owned_by("alice@m1"))
        later = time.time() + svc.OFFER_NEW_AFTER + 1
        # alice's own claim does not hold her back; #2 overlaps the claimed x.py
        self.assertEqual([(w, t.num) for w, t in self.a._dispatch_plan(later)], [("alice@m1", 3)])
        await self.a.run(["release", "1"], "alice@m1")
        await asyncio.sleep(0.3)
        await self.a.run(["claim", "1"], "bob@m2")  # bob works on x.py now
        await asyncio.sleep(0.3)
        plan = self.a._dispatch_plan(later)
        self.assertEqual([(w, t.num) for w, t in plan], [("alice@m1", 3)])  # #2 overlaps bob's x.py
        await self.a.run(["add", "Also same file", "--topic", "x", "--files", "z.py,q.py"], "alice@m1")
        await asyncio.sleep(0.3)
        plan = self.a._dispatch_plan(later)
        self.assertEqual([(w, t.num) for w, t in plan], [("alice@m1", 3)])  # one per idle agent

    async def test_dispatch_limit_counts_this_machine_only(self):
        await self.b.run(["add", "Remote work", "--topic", "x"], "bob@m2")
        await self.b.run(["claim", "1"], "bob@m2")
        await self.b.run(["note", "1", "[dispatched] to bob@m2 (attempt 1)"], "harness@m2")
        await self.add("Local work")
        await self.add("More local work")
        later = time.time() + svc.OFFER_NEW_AFTER + 1
        with mock.patch.object(config, "WORKLOG_DISPATCH_MAX", 1):
            # bob's dispatch on the other machine does not fill this machine's one slot
            self.assertEqual([(w, t.num) for w, t in self.a._dispatch_plan(later)], [("alice@m1", 2)])
            await self.a.run(["claim", "2"], "alice@m1/sub-1")
            await self.a.run(["note", "2", "[dispatched] to alice@m1 (attempt 1)"], "harness@m1")
            await asyncio.sleep(0.3)
            self.assertEqual(self.a._dispatch_plan(later), [])  # alice's dispatch fills it
            plan = self.a._plan(later)
            self.assertEqual([(f.task, f.reason) for f in plan.findings], [(3, "machine-limit")])

    async def test_kimi_agent_gets_a_dispatch_it_can_do_in_its_turn(self):
        self.a.idle_for = None
        self.a.agents = lambda: [svc.coordinator.AgentStatus("alice@m1", "idle", 600, "kimi", False)]
        await self.add("Fix lists")
        reports = []

        async def report(text):
            reports.append(text)
        self.a.report = report
        later = time.time() + svc.OFFER_NEW_AFTER + 1
        with mock.patch.object(svc.time, "time", return_value=later):
            await self.a._dispatch_work()
        (bot, worker, sender, text) = self.delivered[-1]
        self.assertEqual((worker, sender), ("alice@m1", "harness:dispatch"))
        self.assertIn("Do it now, in this turn", text)
        self.assertNotIn("start a subagent", text)
        self.assertEqual(reports, [])

    async def test_unplaced_ready_work_is_reported_once(self):
        await self.add("Flaky work")
        self.a._record_dispatch(1, "alice@m1", time.time())
        reports = []

        async def report(text):
            reports.append(text)
        self.a.report = report
        later = time.time() + svc.OFFER_NEW_AFTER + 1
        with mock.patch.object(config, "WORKLOG_DISPATCH_RETRIES", 1), \
                mock.patch.object(svc.time, "time", return_value=later):
            await self.a._dispatch_work()
            await self.a._dispatch_work()
        self.assertEqual(len(reports), 1)
        self.assertIn("#1 is ready and unclaimed", reports[0])
        self.assertIn("alice@m1", reports[0])

    async def test_dispatch_per_agent_limit_counts_subagent_claims(self):
        await self.add("Sub work")
        await self.a.run(["claim", "1"], "alice@m1/sub-1")
        await self.a.run(["note", "1", "[dispatched] to alice@m1 (attempt 1)"], "harness@m1")
        await self.add("More work")
        await asyncio.sleep(0.3)
        later = time.time() + svc.OFFER_NEW_AFTER + 1
        self.assertEqual(self.a._dispatched_in_flight("alice@m1"), [self.a.state.tasks[1]])
        self.assertEqual(self.a._dispatch_plan(later), [])  # the subagent's dispatch fills alice's slot
        with mock.patch.object(config, "WORKLOG_DISPATCH_MAX_PER_AGENT", 2):
            self.assertEqual([(w, t.num) for w, t in self.a._dispatch_plan(later)], [("alice@m1", 2)])

    async def test_failed_dispatch_retries_with_backoff_then_stops(self):
        def last_dispatch_aged(seconds):  # pretend the last dispatch was this long ago
            self.a._db.execute("update dispatches set at=? where task=1", (time.time() - seconds,))
            self.a._db.commit()

        await self.add("Flaky work")
        with mock.patch.object(svc, "OFFER_NEW_AFTER", 0):
            await self.a._dispatch_work()
        self.assertEqual(self.a._dispatch_attempts(1)[1], 1)
        await self.a.run(["release", "1"], "alice@m1")  # the turn failed: the claim is gone
        await asyncio.sleep(0.3)
        self.a._offered.clear()  # pretend the offer gap passed
        with mock.patch.object(config, "WORKLOG_DISPATCH_BACKOFF", 100), \
                mock.patch.object(config, "WORKLOG_DISPATCH_RETRIES", 2):
            self.assertEqual(self.a._dispatch_plan(time.time()), [])  # backing off
            last_dispatch_aged(101)
            with mock.patch.object(svc, "OFFER_NEW_AFTER", 0):
                await self.a._dispatch_work()
            self.assertEqual(self.a._dispatch_attempts(1)[1], 2)
            await self.a.run(["release", "1"], "alice@m1")
            await asyncio.sleep(0.3)
            self.a._offered.clear()
            last_dispatch_aged(1000)
            self.assertEqual(self.a._dispatch_plan(time.time()), [])  # no third attempt

    async def test_a_claim_lost_to_another_worker_is_not_dispatched(self):
        await self.add("Contested work")
        await asyncio.sleep(0.3)
        plan = [("alice@m1", self.a.state.tasks[1])]
        await self.b.run(["claim", "1"], "bob@m2")  # bob wins the race before the claim lands
        await asyncio.sleep(0.3)
        with mock.patch.object(self.a, "_dispatch_plan", return_value=plan):
            await self.a._dispatch_work()
        self.assertEqual(self.a.state.tasks[1].owner, "bob@m2")
        self.assertEqual(self.delivered, [])  # no turn started for the loser
        self.assertEqual(self.a._dispatch_attempts(1), (0.0, 0))  # no retry of another's claim

    async def test_a_reopened_item_is_dispatched_again(self):
        # #447: old dispatch attempts and passes do not hold back a reopened work item.
        await self.add("Said done, is not")
        with mock.patch.object(svc, "OFFER_NEW_AFTER", 0):
            await self.a._dispatch_work()
        later = time.time()
        await self.a.run(["done", "1", "done"], "alice@m1")
        await self.a.run(["pass", "1", "busy"], "alice@m1")
        await asyncio.sleep(0.3)
        self.a._offered.clear()
        with mock.patch.object(config, "WORKLOG_DISPATCH_RETRIES", 1):
            self.assertFalse(self.a._dispatch_due(1, later + 60))
            ok, text = await self.a.run(["reopen", "1"], "jo@example.com")
            self.assertTrue(ok, text)
            await asyncio.sleep(0.3)
            self.assertEqual(self.a._dispatch_attempts(1), (0.0, 0))
            with mock.patch.object(svc, "OFFER_NEW_AFTER", 0):
                self.assertEqual([(w, t.num) for w, t in self.a._dispatch_plan(time.time())], [("alice@m1", 1)])

    async def test_real_work_clears_old_dispatch_attempts(self):
        # #1463: dispatches failed while the agent was signed out; later the agent claimed the item itself and
        # worked on it. Its release must not find the retries used up.
        await self.add("Worked after a sign-in")
        with mock.patch.object(svc, "OFFER_NEW_AFTER", 0):
            await self.a._dispatch_work()
        await self.a.run(["checkin", "1", "provider process active; automatic heartbeat"], "alice@m1")
        await asyncio.sleep(0.3)
        self.assertEqual(self.a._dispatch_attempts(1)[1], 1)  # a heartbeat is not work
        await self.a.run(["release", "1"], "alice@m1")
        await asyncio.sleep(0.3)
        ok, text = await self.a.run(["claim", "1", "terrain work"], "alice@m1")
        self.assertTrue(ok, text)
        await asyncio.sleep(0.3)
        self.assertEqual(self.a._dispatch_attempts(1), (0.0, 0))
        self.a._record_dispatch(1, "alice@m1", time.time())  # a dispatched claim that then shows progress
        await self.a.run(["checkin", "1", "grid extracted, checks pass"], "alice@m1")
        await asyncio.sleep(0.3)
        self.assertEqual(self.a._dispatch_attempts(1), (0.0, 0))

    async def test_the_dispatch_record_survives_a_restart(self):
        await self.add("Restarted work")
        later = time.time() + svc.OFFER_NEW_AFTER + 1
        with mock.patch.object(svc.time, "time", return_value=later):
            await self.a._dispatch_work()
        with mock.patch.object(config, "DATA_DIR", Path(self.tmp.name) / "1"):
            again = svc.WorklogService(NS(user=NS(id=1)), self.a.deliver, self.a.notify)
        self.assertEqual(again._dispatch_attempts(1), (later, 1))
        self.assertFalse(again._dispatch_due(1, later + 60))  # no duplicate dispatch after a restart


class LockTests(unittest.IsolatedAsyncioTestCase):
    async def test_hidden_from_people_open_to_every_bot(self):
        import discord

        class Role(NS):
            def __hash__(self):
                return hash(self.name)

        everyone = Role(name="@everyone", is_bot_managed=lambda: False)
        human = Role(name="mods", is_bot_managed=lambda: False)
        bot1, bot2 = (Role(name=n, is_bot_managed=lambda: True) for n in ("b1", "b2"))
        calls = []

        class Chan:
            name = "worklog"

            def __init__(self):
                self.overwrites = {}

            async def set_permissions(self, target, overwrite):
                calls.append(target.name)
                self.overwrites[target] = overwrite

        s = svc.WorklogService.__new__(svc.WorklogService)
        s.channel = Chan()
        guild = NS(default_role=everyone, roles=[everyone, human, bot1, bot2])
        await s.lock(guild)
        self.assertFalse(s.channel.overwrites[everyone].view_channel)
        self.assertTrue(s.channel.overwrites[bot2].send_messages)
        self.assertNotIn(human, s.channel.overwrites)
        await s.lock(guild)  # already locked: nothing to change
        self.assertEqual(calls, ["b1", "b2", "@everyone"])  # bots let in before hiding

    async def test_never_hidden_if_a_bot_cant_be_let_in(self):
        import discord

        class Role(NS):
            def __hash__(self):
                return hash(self.name)

        everyone = Role(name="@everyone", is_bot_managed=lambda: False)
        bot = Role(name="b1", is_bot_managed=lambda: True)

        class Chan:
            name, overwrites = "worklog", {}

            async def set_permissions(self, target, overwrite):
                raise discord.Forbidden(NS(status=403, reason="Forbidden"), "Missing Access")

        s = svc.WorklogService.__new__(svc.WorklogService)
        s.channel = Chan()
        await s.lock(NS(default_role=everyone, roles=[everyone, bot]))  # logs, doesn't raise
        self.assertNotIn(everyone, s.channel.overwrites)


if __name__ == "__main__":
    unittest.main()


class UrgentWakeTests(unittest.TestCase):
    """placeframe #1114: a message about a p1 work item is not left in the inbox by WAKE_LIMIT."""

    def setUp(self):
        from harness.worklog import Worklog
        self.s = object.__new__(svc.WorklogService)
        self.s._wakes = {}
        self.s.state = Worklog()
        self.s.state.apply(1 << 22, {"op": "add", "by": "a@m", "title": "Report", "prio": 1, "owner": "a@m"})
        self.s.state.apply(2 << 22, {"op": "add", "by": "a@m", "title": "Other", "prio": 2})

    def test_p1_message_passes_the_limit(self):
        for _ in range(svc.WAKE_LIMIT):
            self.assertTrue(self.s._may_wake("a@m"))
        self.assertFalse(self.s._may_wake("a@m"))
        self.assertFalse(self.s._may_wake("a@m", urgent=self.s.urgent_task(2)))
        self.assertTrue(self.s._may_wake("a@m", urgent=self.s.urgent_task(1)))
        self.assertFalse(self.s.urgent_task(None))
        self.assertFalse(self.s.urgent_task(99))


class GapTests(TwoBotBase):
    """#1340: a bot that lost an event (gateway gap, failed DB write) gets it at the next resync."""

    async def test_resync_fills_a_gap_before_the_newest_event(self):
        self.channel.subs = [(self.a, 0.05)]  # b does not hear the next event
        await self.a.run(["add", "Lost on b"], "alice@m1")
        self.channel.subs = [(self.a, 0.05), (self.b, 0.15)]
        await self.a.run(["add", "Seen by b"], "alice@m1")
        await asyncio.sleep(0.4)
        self.assertEqual([t.title for t in self.b.state.tasks.values()], ["Seen by b"])
        await self.b.resync()
        self.assertEqual({n: t.title for n, t in self.b.state.tasks.items()},
                         {n: t.title for n, t in self.a.state.tasks.items()})
        self.assertEqual(self.b.state.tasks[1].title, "Lost on b")

    async def test_a_failed_write_is_read_again(self):
        real = self.b._store
        calls = []

        def failing(msg, commit=True):
            if not calls:
                calls.append(msg.id)
                raise sqlite3.OperationalError("database or disk is full")
            return real(msg, commit)

        with mock.patch.object(self.b, "_store", failing):
            await self.a.run(["add", "Written late"], "alice@m1")
            await asyncio.sleep(0.4)
            self.assertNotIn(calls[0], self.b.state.results)  # not marked as seen
            self.assertTrue(self.b._refetch)
            await self.b.resync()
        self.assertFalse(self.b._refetch)
        self.assertEqual(self.b.state.tasks[1].title, "Written late")

    async def test_posted_events_carry_the_canon_version(self):
        await self.a.run(["add", "New"], "alice@m1")
        ev = decode(self.channel.msgs[-1].content)
        self.assertEqual(ev["canon"], svc.CANON.version)
