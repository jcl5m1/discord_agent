"""harness/idlemon.py: idle seconds, unclaimed time, the limits and the actions."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from harness import config, coordinator, idlemon
from harness.worklog import HEARTBEAT_TEXT, Worklog, is_activity, run_command

EPOCH_MS = 1420070400000
T0 = 1_800_000_000.0
MIN = 60.0
A = "a@m"  # an agent of this bot
B = "b@m"  # another agent of this bot


def sid(seconds: float, seq: int) -> int:
    return (int(seconds * 1000) - EPOCH_MS) << 22 | seq


class FakeService:
    """The parts of WorklogService that the idle monitor uses."""

    machine = "m"

    def __init__(self):
        self.state = Worklog()
        self.seq = 0
        self.now = T0
        self.delivered: list[tuple[str, str]] = []
        self.reports: list[str] = []
        self.wake_ok = True
        self.wake_calls: list[tuple[str, bool]] = []
        self.findings: list = []
        self.assign: list = []
        self.fallback: dict = {}
        self.created: list[tuple[int, str]] = []

    def at(self, t: float) -> "FakeService":
        self.now = T0 + t
        return self

    def apply(self, ev: dict) -> tuple[bool, str]:
        self.seq += 1
        return self.state.apply(sid(self.now, self.seq), ev)

    async def post(self, ev, settle=0):
        return self.apply(ev)

    def my_workers(self):
        return {A, B}

    def focus_of(self, worker, now=None):
        return None

    def _may_wake(self, worker, urgent=False):
        self.wake_calls.append((worker, urgent))
        return self.wake_ok or urgent

    async def deliver(self, worker, sender, text):
        self.delivered.append((worker, text))

    async def report(self, text):
        self.reports.append(text)

    def _plan(self, now):
        return coordinator.Plan(self.assign, self.findings, {}, self.fallback)

    async def _tell_creator(self, task, owner, text):
        self.created.append((task.num, text))


def agent_row(w, state="busy", idle=None, last_event=None, session="", bg_ok=True):
    return {"worker": w, "state": state, "idle": idle, "last_event": last_event, "turn_end": 0.0,
            "session": session, "bg_ok": bg_ok}


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # the tests use fixed limits; the live defaults (config.py) can change without breaking them
        for k, v in {"IDLEMON_CLAIM_IDLE_MIN": 60, "IDLEMON_CLAIM_GRACE_MIN": 30, "IDLEMON_P1_UNCLAIMED_MIN": 30,
                     "IDLEMON_P2_UNCLAIMED_MIN": 120, "IDLEMON_P3_UNCLAIMED_MIN": 0, "IDLEMON_ESCALATE_MIN": 60,
                     "IDLEMON_CAPACITY_REMIND_X": 4, "IDLEMON_CAPACITY_ESCALATE_X": 8}.items():
            p = mock.patch.object(config, k, v)
            p.start()
            self.addCleanup(p.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.root = self.dir / "tmp"
        self.svc = FakeService()
        self.svc.apply({"op": "register", "by": A, "topics": ["app"], "session": "s-a"})
        self.svc.apply({"op": "register", "by": B, "topics": ["other"]})
        self.monitor = idlemon.Monitor(self.dir / "idle", self.root)

    def task_file(self, session: str, name: str, changed: float) -> None:
        tasks = self.root / "claude-1000" / "-home-x" / session / "tasks"
        tasks.mkdir(parents=True, exist_ok=True)
        (self.root / "subagents").mkdir(parents=True, exist_ok=True)
        target = self.root / "subagents" / f"agent-{name}.jsonl"
        target.write_text("{}\n")
        os.utime(target, (changed, changed))
        (tasks / f"{name}.output").symlink_to(target)

    async def tick(self, t: float, agents=None, **kw) -> list[str]:
        self.svc.at(t)
        agents = agents if agents is not None else [agent_row(A, "idle", 0), agent_row(B, "idle", 0)]
        return await self.monitor.tick(self.svc, agents, self.svc.now, **kw)


class ActivityTests(unittest.TestCase):
    def test_is_activity(self):
        self.assertTrue(is_activity({"op": "note", "text": "built"}))
        self.assertTrue(is_activity({"op": "checkin", "text": "tests pass"}))
        self.assertFalse(is_activity({"op": "checkin", "text": HEARTBEAT_TEXT}))
        self.assertFalse(is_activity({"op": "checkin", "text": "waits for harness update"}))
        self.assertFalse(is_activity({"op": "claim", "text": "dispatched by the harness"}))
        self.assertFalse(is_activity({"op": "register"}))
        self.assertFalse(is_activity({"op": "release", "harness": True}))

    def test_worker_active_and_open_since(self):
        svc = FakeService()
        svc.at(0).apply({"op": "add", "by": A, "title": "One"})
        svc.at(10 * MIN).apply({"op": "claim", "by": f"{A}/sub-1", "task": 1, "text": "dispatched by the harness"})
        self.assertEqual(svc.state.workers[f"{A}/sub-1"].active, 0.0)  # the harness's claim is not its work
        svc.at(20 * MIN).apply({"op": "checkin", "by": f"{A}/sub-1", "task": 1, "text": HEARTBEAT_TEXT})
        self.assertEqual(svc.state.workers[f"{A}/sub-1"].active, 0.0)
        svc.at(30 * MIN).apply({"op": "note", "by": f"{A}/sub-1", "task": 1, "text": "found the cause"})
        self.assertAlmostEqual(svc.state.workers[f"{A}/sub-1"].active, T0 + 30 * MIN, places=0)
        self.assertAlmostEqual(svc.state.tasks[1].open_since, T0, places=0)
        svc.at(40 * MIN).apply({"op": "release", "by": f"{A}/sub-1", "task": 1, "family": True})
        self.assertAlmostEqual(svc.state.tasks[1].open_since, T0 + 40 * MIN, places=0)
        svc.at(50 * MIN).apply({"op": "drop", "by": A, "task": 1})
        svc.at(60 * MIN).apply({"op": "reopen", "by": A, "task": 1})
        self.assertAlmostEqual(svc.state.tasks[1].open_since, T0 + 60 * MIN, places=0)

    def test_wl_agents_command(self):
        state = Worklog()
        text, ev, _ = run_command(state, ["agents", "-n", "5"], A, set())
        self.assertEqual(ev, {"op": "agents", "by": A, "n": 5})
        self.assertIn("wl agents", run_command(state, "help", A, set())[0])


class MeasureTests(Base):
    def test_agent_idle_seconds(self):
        now = T0 + 100 * MIN
        rows = [agent_row(A, "busy", None, last_event=now - 30), agent_row(B, "background", 900.0)]
        snap = idlemon.measure(self.svc.state, rows, now, self.root)
        a, b = snap["agents"]
        self.assertEqual((a["state"], round(a["idle_s"])), ("working", 30))
        self.assertEqual((b["state"], round(b["idle_s"])), ("idle", 900))  # it only waits for its subagents

    def test_subagents_from_wl_and_task_files(self):
        self.svc.at(0).apply({"op": "add", "by": A, "title": "One", "topic": "app"})
        self.svc.at(80 * MIN).apply({"op": "claim", "by": f"{A}/sub-1", "task": 1, "text": "start"})
        self.svc.at(99 * MIN).apply({"op": "send", "by": f"{A}/sub-2", "to": A, "text": "started"})
        now = T0 + 100 * MIN
        snap = idlemon.measure(self.svc.state, [agent_row(A, "idle", 600.0, session="s-a")], now, self.root)
        subs = {s["name"]: s for s in snap["subagents"]}
        self.assertEqual(subs[f"{A}/sub-1"]["state"], "idle")  # 20 min since its claim
        self.assertEqual(subs[f"{A}/sub-1"]["item"], 1)
        self.assertEqual(subs[f"{A}/sub-2"]["state"], "working")
        self.assertEqual(snap["totals"], {"agents": 1, "subagents": 2, "working": 1, "idle": 2})
        # Three task files change now: sub-2 works by wl; the other two files are sub-1 and one unnamed.
        for name in ("x1", "x2", "x3"):
            self.task_file("s-a", name, now - 20)
        self.task_file("s-a", "old", now - 3 * 3600)
        snap = idlemon.measure(self.svc.state, [agent_row(A, "idle", 600.0, session="s-a")], now, self.root)
        self.assertEqual([s["state"] for s in snap["subagents"]], ["working"] * 3)
        self.assertEqual(snap["subagents"][-1]["source"], "task file")
        self.assertEqual(len(snap["subagents"]), 3)
        self.assertEqual(snap["agents"][0]["slots_free"], config.IDLEMON_SUBAGENT_CAP - 3)
        self.assertIn("1 agent, 3 subagents: 3 working, 1 idle", idlemon.text(snap))

    def test_task_files_mark_the_newest_quiet_subagents_first(self):
        for i, ago in enumerate((15, 20, 25), 1):  # three named subagents, quiet in wl for 15, 20, 25 min
            self.svc.at(100 * MIN - ago * MIN).apply({"op": "send", "by": f"{A}/sub-{i}", "to": A, "text": "x"})
        now = T0 + 100 * MIN
        self.task_file("s-a", "x1", now - 20)
        self.task_file("s-a", "x2", now - 20)
        snap = idlemon.measure(self.svc.state, [agent_row(A, "idle", 600.0, session="s-a")], now, self.root)
        states = {s["name"].split("/")[-1]: s["state"] for s in snap["subagents"]}
        self.assertEqual(states, {"sub-1": "working", "sub-2": "working", "sub-3": "idle"})  # no unnamed row
        self.assertEqual(snap["totals"]["subagents"], 3)

    def test_claim_idle_and_unclaimed_time(self):
        self.svc.at(0).apply({"op": "add", "by": A, "title": "One"})
        self.svc.at(0).apply({"op": "add", "by": A, "title": "Two"})
        self.svc.at(0).apply({"op": "add", "by": A, "title": "Three"})
        self.svc.at(10 * MIN).apply({"op": "claim", "by": A, "task": 1})
        self.svc.at(10 * MIN).apply({"op": "claim", "by": A, "task": 2})
        self.svc.at(50 * MIN).apply({"op": "checkin", "by": A, "task": 1, "text": HEARTBEAT_TEXT})
        now = T0 + 70 * MIN
        # A works (its turn writes output now), but it holds two claims: only progress on each item counts.
        snap = idlemon.measure(self.svc.state, [agent_row(A, "busy", last_event=now - 5)], now, self.root)
        claims = {c["n"]: c for c in snap["claims"]}
        self.assertEqual(round(claims[1]["idle_s"] / MIN), 60)
        self.assertEqual(claims[1]["kind"], "heartbeat")
        self.svc.at(60 * MIN).apply({"op": "release", "by": A, "task": 2})
        snap = idlemon.measure(self.svc.state, [agent_row(A, "busy", last_event=now - 5)], now, self.root)
        self.assertEqual(round(snap["claims"][0]["idle_s"]), 5)  # its only claim: its own activity counts
        unclaimed = {o["n"]: round(o["unclaimed_s"] / MIN) for o in snap["open"]}
        self.assertEqual(unclaimed, {2: 10, 3: 70})  # #2 counts from its release

    def test_view_falls_back_to_the_idle_sample(self):
        d = self.dir / "idle"
        d.mkdir()
        now = time.time()
        path = d / (time.strftime("%Y-%m", time.localtime(now)) + ".jsonl")
        path.write_text(json.dumps({"t": now - 30, "agents": [{"w": A, "s": "busy", "idle": None}]}) + "\n")
        snap = idlemon.view(self.svc.state, now, d, self.root)
        self.assertEqual(snap["agents"][0]["name"], A)
        (d / idlemon.SNAPSHOT).write_text(json.dumps({"t": now - 10, "agents": [], "marker": 1}))
        self.assertEqual(idlemon.view(self.svc.state, now, d, self.root)["marker"], 1)  # the bot's fresh one


class P1AgentClaimTests(Base):
    """placeframe #1114: a p1 report item given to the main agent (`wl add --owner`) kept only by heartbeats."""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(config, "IDLEMON_P1_AGENT_CLAIM_IDLE_MIN", 10)
        p.start()
        self.addCleanup(p.stop)
        self.svc.at(0).apply({"op": "add", "by": A, "title": "Web report", "topic": "app", "prio": 1, "owner": A})
        self.svc.at(5 * MIN).apply({"op": "checkin", "by": A, "task": 1, "text": HEARTBEAT_TEXT})

    def test_own_activity_is_not_progress_on_a_p1_claim(self):
        now = T0 + 9 * MIN
        snap = idlemon.measure(self.svc.state, [agent_row(A, "busy", last_event=now - 5)], now, self.root)
        c = snap["claims"][0]
        self.assertTrue(c["p1_agent"])
        self.assertEqual(round(c["idle_s"] / MIN), 9)  # its only claim, A is busy: still idle
        self.assertEqual(c["kind"], "heartbeat")

    async def test_prompt_after_ten_minutes_past_the_wake_limit(self):
        self.svc.wake_ok = False
        busy = [agent_row(A, "busy", last_event=T0 + 9 * MIN), agent_row(B, "idle", 0)]
        self.assertEqual(await self.tick(9 * MIN, busy), [])
        await self.tick(11 * MIN, [agent_row(A, "busy", last_event=T0 + 11 * MIN), agent_row(B, "idle", 0)])
        self.assertEqual(len(self.svc.delivered), 1)
        self.assertIn("#1", self.svc.delivered[0][1])
        self.assertIn((A, True), self.svc.wake_calls)

    async def test_a_subagent_note_is_progress(self):
        self.svc.at(8 * MIN).apply({"op": "note", "by": f"{A}/sub-1", "task": 1, "text": "cause found"})
        await self.tick(11 * MIN)
        self.assertEqual(self.svc.delivered, [])
        await self.tick(19 * MIN)
        self.assertEqual(len(self.svc.delivered), 1)  # 10 min after the subagent's note


class ClaimActionTests(Base):
    def setUp(self):
        super().setUp()
        self.svc.at(0).apply({"op": "add", "by": B, "title": "One", "topic": "app"})
        self.svc.at(0).apply({"op": "claim", "by": f"{A}/sub-1", "task": 1, "text": "start"})
        self.svc.at(0).apply({"op": "add", "by": B, "title": "Two", "topic": "app"})
        self.svc.at(0).apply({"op": "claim", "by": f"{A}/sub-2", "task": 2, "text": "start"})

    async def test_a_waits_claim_with_live_checkins_is_kept_not_released(self):
        # #1188: the holder of #1 checks in every <30 min that it waits (a window set by its agent).
        for t in (30, 59, 89, 118, 147):
            self.svc.at(t * MIN).apply({"op": "checkin", "by": f"{A}/sub-1", "task": 1,
                                        "text": "waiting for the prod window"})
        alerts = await self.tick(61 * MIN)  # the prompt, as for any idle claim
        self.assertEqual(len(self.svc.delivered), 1)
        self.assertIn("keeps checking in that it waits", self.svc.delivered[0][1])
        alerts = await self.tick(92 * MIN)  # the grace time is over
        self.assertEqual(self.svc.state.tasks[1].status, "claimed")  # kept: the hold is deliberate
        self.assertEqual(self.svc.state.tasks[2].status, "open")  # the quiet claim is released
        worker, text = self.svc.delivered[-1]
        self.assertEqual(worker, A)
        self.assertIn("claims that only wait", text)
        self.assertIn("#1", text)
        self.assertIn("wl defer", text)
        self.assertTrue(any("only wait" in a and "kept, not released" in a for a in alerts))
        await self.tick(120 * MIN)
        await self.tick(149 * MIN)
        self.assertEqual(sum("claims that only wait" in x for _, x in self.svc.delivered), 1)  # once per claim
        self.assertEqual(self.svc.state.tasks[1].status, "claimed")

    async def test_a_waits_claim_is_released_when_the_checkins_stop(self):
        for t in (30, 59, 89, 118):
            self.svc.at(t * MIN).apply({"op": "checkin", "by": f"{A}/sub-1", "task": 1,
                                        "text": "waiting for the prod window"})
        await self.tick(61 * MIN)
        await self.tick(92 * MIN)
        self.assertEqual(self.svc.state.tasks[1].status, "claimed")  # live check-ins: kept
        await self.tick(160 * MIN)  # no check-in for 42 min: the claim lapsed, the holder is gone
        self.assertEqual(self.svc.state.tasks[1].status, "open")
        self.assertIn("released", self.svc.state.tasks[1].notes[-1][2])

    async def test_waited_state_survives_a_restart(self):
        for t in (30, 59, 89, 118, 147):
            self.svc.at(t * MIN).apply({"op": "checkin", "by": f"{A}/sub-1", "task": 1,
                                        "text": "waiting for the prod window"})
        await self.tick(61 * MIN)
        await self.tick(92 * MIN)
        self.assertEqual(sum("claims that only wait" in x for _, x in self.svc.delivered), 1)
        self.monitor = idlemon.Monitor(self.dir / "idle", self.root)  # a harness restart
        await self.tick(120 * MIN)
        await self.tick(150 * MIN)
        self.assertEqual(sum("claims that only wait" in x for _, x in self.svc.delivered), 1)  # not again

    async def test_prompt_then_release_then_review(self):
        self.assertEqual(await self.tick(59 * MIN), [])  # under the limit
        alerts = await self.tick(61 * MIN)
        self.assertEqual(len(self.svc.delivered), 1)  # one prompt for both claims of A's subagents
        worker, text = self.svc.delivered[0]
        self.assertEqual(worker, A)
        self.assertIn("#1", text)
        self.assertIn("#2", text)
        self.assertIn("2 claim(s) with no progress", alerts[0])
        await self.tick(70 * MIN)
        self.assertEqual(len(self.svc.delivered), 1)  # not again
        alerts = await self.tick(92 * MIN)  # the grace time is over
        self.assertEqual(self.svc.state.tasks[1].status, "open")
        self.assertEqual(self.svc.state.tasks[2].status, "open")
        self.assertIn("claims released", self.svc.delivered[-1][1])
        self.assertEqual({n for n, _ in self.svc.created}, {1, 2})  # B, the creator, hears of it
        reviews = [t for t in self.svc.state.tasks.values() if t.title.startswith("[idlemon:claim-idle:subagent]")]
        self.assertEqual(len(reviews), 1)  # one review item for the cause, not one per release
        self.assertIn("root cause", reviews[0].desc)
        self.assertIn("preventive fix", reviews[0].desc)
        self.assertEqual(reviews[0].topic, "harness")
        self.assertTrue(any("Review work item" in a for a in alerts))

    async def test_progress_resets_the_clock(self):
        await self.tick(61 * MIN)
        self.svc.at(70 * MIN).apply({"op": "note", "by": f"{A}/sub-1", "task": 1, "text": "built"})
        await self.tick(92 * MIN)
        self.assertEqual(self.svc.state.tasks[1].status, "claimed")  # progress after the prompt
        self.assertEqual(self.svc.state.tasks[2].status, "open")

    async def test_wake_limit_postpones_the_prompt(self):
        self.svc.wake_ok = False
        await self.tick(61 * MIN)
        self.assertEqual(self.svc.delivered, [])
        await self.tick(95 * MIN)
        self.assertEqual(self.svc.state.tasks[1].status, "claimed")  # no release without a prompt first
        self.svc.wake_ok = True
        await self.tick(96 * MIN)
        self.assertEqual(len(self.svc.delivered), 1)

    async def test_repeat_of_a_cause_goes_into_its_review_item(self):
        await self.tick(61 * MIN)
        await self.tick(92 * MIN)
        n = len(self.svc.state.tasks)
        # Another subagent claim stalls later: the same cause.
        self.svc.at(93 * MIN).apply({"op": "claim", "by": f"{A}/sub-3", "task": 1, "text": "again"})
        await self.tick(154 * MIN)
        await self.tick(185 * MIN)
        self.assertEqual(len(self.svc.state.tasks), n)  # no new review item
        review = next(t for t in self.svc.state.tasks.values() if t.title.startswith("[idlemon:"))
        self.assertTrue(any("more event(s) of this cause" in text for _, _, text in review.notes))
        # Closed review item and the cause comes back: a new one names the old one.
        self.svc.at(186 * MIN).apply({"op": "done", "by": "harness@m", "task": review.num, "text": "fixed"})
        self.svc.at(187 * MIN).apply({"op": "claim", "by": f"{A}/sub-4", "task": 2, "text": "again"})
        await self.tick(248 * MIN)
        await self.tick(279 * MIN)
        new = [t for t in self.svc.state.tasks.values() if t.title.startswith("[idlemon:") and t.status == "open"]
        self.assertEqual(len(new), 1)
        self.assertIn(f"#{review.num}", new[0].desc)

    async def test_off(self):
        with mock.patch.object(config, "IDLEMON", False):
            self.assertEqual(await self.tick(200 * MIN), [])
        self.assertEqual(self.svc.delivered, [])
        self.assertTrue((self.dir / "idle" / idlemon.SNAPSHOT).exists())  # it still measures


class UnclaimedTests(Base):
    def add(self, prio: int, t: float = 0) -> int:
        self.svc.at(t).apply({"op": "add", "by": B, "title": f"p{prio} work", "topic": "app", "prio": prio})
        return len(self.svc.state.tasks)

    async def test_p1_over_limit_asks_an_agent_with_free_slots_then_reminds_then_escalates(self):
        n = self.add(1)
        self.svc.findings = [coordinator.Finding(n, "busy", [])]
        busy = [agent_row(A, "busy", last_event=None), agent_row(B, "idle", 0)]
        await self.tick(29 * MIN, busy)
        self.assertEqual(self.svc.delivered, [])  # under the p1 limit
        alerts = await self.tick(31 * MIN, busy)
        self.assertEqual(len(self.svc.delivered), 1)
        worker, text = self.svc.delivered[0]
        self.assertEqual(worker, A)  # the agent of the topic "app", busy but with free subagent slots
        self.assertIn("start a subagent", text)
        self.assertIn(f"#{n}", text)
        self.assertIn("asked to start a subagent", alerts[0])
        # #834: A works (progress), so a capacity wait is back-pressure: no reminder, no health agent,
        # no review item, until 4x the limit.
        for t in (60, 92, 119):
            await self.tick(t * MIN, busy)
        self.assertEqual((len(self.svc.delivered), self.svc.reports), (1, []))
        alerts = await self.tick(120 * MIN, busy)  # 4x the p1 limit: one reminder to the owning agent
        self.assertEqual(len(self.svc.delivered), 2)
        worker, text = self.svc.delivered[1]
        self.assertEqual(worker, A)
        self.assertIn("wait for a free slot", text)
        self.assertIn("reminded", alerts[0])
        self.assertEqual(self.svc.reports, [])
        self.assertFalse(any(t.title.startswith("[idlemon:") for t in self.svc.state.tasks.values()))
        await self.tick(200 * MIN, busy)
        self.assertEqual((len(self.svc.delivered), self.svc.reports), (2, []))
        await self.tick(240 * MIN, busy)  # 8x the p1 limit: the health agent and a review item
        self.assertEqual(len(self.svc.reports), 1)
        self.assertIn(f"#{n}", self.svc.reports[0])
        self.assertTrue(any(t.title.startswith("[idlemon:unclaimed:busy]") for t in self.svc.state.tasks.values()))
        await self.tick(300 * MIN, busy)
        self.assertEqual((len(self.svc.delivered), len(self.svc.reports)), (2, 1))  # escalated once

    async def test_capacity_wait_with_no_progress_reminds_the_owning_agent_not_the_health_agent(self):
        n = self.add(1)
        self.svc.findings = [coordinator.Finding(n, "agent-limit", [])]
        await self.tick(31 * MIN)  # A is idle with no activity: asked to start a subagent
        self.assertEqual([w for w, _ in self.svc.delivered], [A])
        await self.tick(90 * MIN)
        self.assertEqual(len(self.svc.delivered), 1)  # IDLEMON_ESCALATE_MIN after the ask not yet passed
        await self.tick(92 * MIN)  # no progress: the owning agent gets a reminder at once
        self.assertEqual([w for w, _ in self.svc.delivered], [A, A])
        self.assertIn("no progress by your agents", self.svc.delivered[1][1])
        self.assertEqual(self.svc.reports, [])
        self.assertFalse(any(t.title.startswith("[idlemon:") for t in self.svc.state.tasks.values()))
        await self.tick(239 * MIN)
        self.assertEqual(self.svc.reports, [])
        await self.tick(240 * MIN)
        self.assertEqual(len(self.svc.reports), 1)
        self.assertIn("WORKLOG_DISPATCH_MAX_PER_AGENT", self.svc.reports[0])

    async def test_a_recent_claim_by_a_subagent_is_progress(self):
        n = self.add(1)
        self.add(2)
        self.svc.findings = [coordinator.Finding(n, "busy", [])]
        await self.tick(31 * MIN)
        self.svc.at(80 * MIN).apply({"op": "claim", "by": f"{A}/sub-x", "task": n + 1})
        await self.tick(92 * MIN)
        self.assertEqual((len(self.svc.delivered), self.svc.reports), (1, []))
        await self.tick(141 * MIN)  # the claim is older than IDLEMON_ESCALATE_MIN (and 4x the limit passed)
        self.assertEqual(sum("wait for a free slot" in x for _, x in self.svc.delivered), 1)

    async def test_passed_item_asks_the_agent_that_last_worked_it(self):
        # #1263: A (topic "app") passed; B worked on it. The plan's fallback names B: B is asked, not escalated.
        n = self.add(1)
        self.svc.apply({"op": "pass", "by": A, "task": n, "text": "B owns it"})
        self.svc.findings = [coordinator.Finding(n, "busy", [])]
        self.svc.fallback = {n: B}
        busy = [agent_row(A, "idle", 0), agent_row(B, "busy", last_event=None)]
        await self.tick(31 * MIN, busy)
        self.assertEqual([w for w, _ in self.svc.delivered], [B])
        self.assertIn("start a subagent", self.svc.delivered[0][1])
        self.assertEqual(self.svc.reports, [])

    async def test_capacity_reminder_waits_for_the_wake_limit(self):
        n = self.add(1)
        self.svc.findings = [coordinator.Finding(n, "busy", [])]
        await self.tick(31 * MIN)
        self.svc.wake_ok = False
        await self.tick(92 * MIN)
        self.assertEqual(len(self.svc.delivered), 1)
        self.svc.wake_ok = True
        await self.tick(93 * MIN)
        self.assertEqual(len(self.svc.delivered), 2)

    async def test_p2_limit_is_longer(self):
        n = self.add(2)
        self.svc.findings = [coordinator.Finding(n, "busy", [])]
        await self.tick(100 * MIN)
        self.assertEqual(self.svc.delivered, [])
        await self.tick(121 * MIN)
        self.assertEqual(len(self.svc.delivered), 1)

    async def test_no_free_slot_or_self_ending_reason_sends_nothing(self):
        n = self.add(1)
        self.svc.findings = [coordinator.Finding(n, "busy", [])]
        with mock.patch.object(config, "IDLEMON_SUBAGENT_CAP", 0):
            await self.tick(40 * MIN)
        for reason in ("offered", "files", "backoff", "wake-limit"):
            self.svc.findings = [coordinator.Finding(n, reason, [A])]
            await self.tick(41 * MIN)
        self.assertEqual((self.svc.delivered, self.svc.reports), ([], []))

    async def test_no_agent_can_take_it_escalates_at_once(self):
        n = self.add(1)
        self.svc.findings = [coordinator.Finding(n, "retries", [A])]
        await self.tick(31 * MIN)
        self.assertEqual(self.svc.delivered, [])
        self.assertEqual(len(self.svc.reports), 1)
        self.assertIn("retries are used up", self.svc.reports[0])

    async def test_a_signed_out_agent_escalates_once_with_no_review_item(self):
        # #1463: only a person's sign-in ends it; the health agent tells the user. No review work item.
        n = self.add(1)
        self.svc.findings = [coordinator.Finding(n, "login", [])]
        await self.tick(31 * MIN)
        await self.tick(40 * MIN)
        self.assertEqual(len(self.svc.reports), 1)
        self.assertIn("sign in", self.svc.reports[0])
        self.assertFalse(any(t.title.startswith("[idlemon:") for t in self.svc.state.tasks.values()))
        self.svc.findings = [coordinator.Finding(n, "retries", [A])]
        await self.tick(41 * MIN)  # the same open period: escalated once only
        self.assertEqual(len(self.svc.reports), 1)

    async def test_nothing_while_an_update_is_pending(self):
        n = self.add(1)
        self.svc.findings = [coordinator.Finding(n, "busy", [])]
        await self.tick(31 * MIN, update_rec={"phase": "drain", "since": T0 + 30 * MIN, "held": []})
        self.assertEqual(self.svc.delivered, [])

    async def test_a_deferred_item_has_no_clock_until_its_time(self):
        n = self.add(1)
        self.svc.at(1 * MIN).apply({"op": "defer", "by": B, "task": n, "until": T0 + 60 * MIN})
        self.svc.findings = [coordinator.Finding(n, "busy", [])]
        await self.tick(59 * MIN)
        self.assertEqual(self.svc.delivered, [])  # deferred: not ready
        (o,) = idlemon.measure(self.svc.state, [], T0 + 59 * MIN, self.root)["open"]
        self.assertFalse(o["ready"])
        self.assertNotIn(f"#{n}", idlemon.text(idlemon.measure(self.svc.state, [], T0 + 59 * MIN, self.root)))
        await self.tick(80 * MIN)
        self.assertEqual(self.svc.delivered, [])  # ready since 60 min: unclaimed 20 min, under the p1 limit
        await self.tick(91 * MIN)
        self.assertEqual(len(self.svc.delivered), 1)

    async def test_a_claim_stops_the_clock(self):
        n = self.add(1)
        self.svc.findings = [coordinator.Finding(n, "busy", [])]
        self.svc.at(20 * MIN).apply({"op": "claim", "by": B, "task": n})
        self.svc.at(25 * MIN).apply({"op": "release", "by": B, "task": n})
        await self.tick(40 * MIN)
        self.assertEqual(self.svc.delivered, [])  # open again only 15 min


    async def test_after_an_update_hold_the_dispatcher_goes_first(self):
        n = self.add(1)
        self.svc.findings = [coordinator.Finding(n, "busy", [])]
        await self.tick(60 * MIN, update_rec={"phase": "drain", "since": T0 + 30 * MIN, "held": []})
        await self.tick(61 * MIN)  # the update was dropped a minute ago (#806)
        self.assertEqual((self.svc.delivered, self.svc.reports), ([], []))
        await self.tick(60 * MIN + idlemon.HOLD_GRACE_S)
        self.assertEqual(len(self.svc.delivered), 1)

    async def test_an_agent_that_ended_a_turn_just_now_is_not_dormant(self):
        n = self.add(1)
        self.svc.findings = [coordinator.Finding(n, "settling", [])]
        await self.tick(40 * MIN)
        self.assertEqual((self.svc.delivered, self.svc.reports), ([], []))

    async def test_a_work_item_for_a_human_owner_has_no_clock(self):
        self.svc.apply({"op": "add", "by": B, "title": "Review cloud migration (owner: arnab, human)",
                        "topic": "app", "prio": 1})
        n = len(self.svc.state.tasks)
        self.svc.findings = [coordinator.Finding(n, "dormant", [])]
        await self.tick(7 * 24 * 60 * MIN)
        self.assertEqual((self.svc.delivered, self.svc.reports), ([], []))
        (o,) = idlemon.measure(self.svc.state, [], self.svc.now, self.root)["open"]
        self.assertFalse(o["ready"])

    async def test_released_to_wait_for_an_update_is_left_alone_for_a_while(self):
        n = self.add(1)
        self.svc.at(1 * MIN).apply({"op": "claim", "by": A, "task": n})
        self.svc.at(10 * MIN).apply({"op": "note", "by": A, "task": n, "text": "Release: waits for the harness update"})
        self.svc.at(10 * MIN).apply({"op": "release", "by": A, "task": n})
        self.svc.findings = [coordinator.Finding(n, "dormant", [])]
        await self.tick(50 * MIN)  # 40 min unclaimed, over the p1 limit (#797)
        self.assertEqual(self.svc.reports, [])
        await self.tick(10 * MIN + config.IDLEMON_UPDATE_MAX_MIN * MIN)
        self.assertEqual(len(self.svc.reports), 1)  # it may wait only so long

    async def test_a_release_with_a_plain_note_keeps_the_clock(self):
        n = self.add(1)
        self.svc.at(1 * MIN).apply({"op": "claim", "by": A, "task": n})
        self.svc.at(10 * MIN).apply({"op": "release", "by": A, "task": n, "text": "not mine"})
        self.svc.findings = [coordinator.Finding(n, "dormant", [])]
        await self.tick(50 * MIN)
        self.assertEqual(len(self.svc.reports), 1)


class CoordinatedTests(Base):
    """#1811: the worklog coordinator on another machine covers this one. The idle monitor posts the agent view, and
    in act mode actions 1 (claims), 2 (unclaimed) and 5 (stale blocks) stand down: no double dispatch, one clock."""

    def setUp(self):
        super().setUp()
        self.views = []
        self.mode = "act"

        async def publish(view, now=None):
            self.views.append(view)
            return True

        self.svc.publish_agents = publish
        self.svc.coordinated = lambda now=None: self.mode == "act"
        self.svc.at(0).apply({"op": "add", "by": B, "title": "One", "topic": "app"})
        self.svc.at(0).apply({"op": "claim", "by": f"{A}/sub-1", "task": 1, "text": "start"})
        self.svc.at(0).apply({"op": "add", "by": B, "title": "p1 work", "topic": "app", "prio": 1})

    async def test_act_mode_stands_down_and_publishes(self):
        for t in (61, 92, 125):
            await self.tick(t * MIN)
        self.assertEqual(self.svc.delivered, [])  # no prompt, no "start a subagent"
        self.assertEqual(self.svc.state.tasks[1].status, "claimed")  # no release: the coordinator decides
        self.assertEqual(len(self.views), 3)
        self.assertEqual([a["n"] for a in self.views[0]["agents"]], [A, B])

    async def test_without_the_coordinator_the_old_logic_runs(self):
        self.mode = ""  # the lease ended (the coordinator stopped), or the machine is in shadow mode
        await self.tick(61 * MIN)
        await self.tick(92 * MIN)
        self.assertEqual(self.svc.state.tasks[1].status, "open")
        self.assertTrue(self.svc.delivered)

    def test_agent_view(self):
        snap = {"agents": [{"name": A, "raw": "busy", "bg_ok": True}, {"name": B, "raw": "dormant", "bg_ok": False}],
                "subagents": [{"name": f"{A}/sub-1", "parent": A, "state": "working", "item": 1},
                              {"name": f"{A}/sub-2", "parent": A, "state": "idle", "item": 2}]}
        jobs = {"1:unit:x": {"task": 1, "kind": "unit", "changed": T0 - 50, "ended": True}}
        view = idlemon.agent_view(snap, jobs, T0, hold=True)
        self.assertEqual(view["agents"], [{"n": A, "s": "idle", "b": ["sub-1"]}, {"n": B, "s": "dormant", "bg": 0}])
        self.assertEqual((view["working"], view["jobs"], view["hold"]), ([1], {"1": int(T0 - 50)}, 1))
        many = {"agents": [{"name": f"agent{i}@m", "raw": "idle"} for i in range(8)],
                "subagents": [{"name": f"agent{i}@m/sub-with-a-long-name-{k}", "parent": f"agent{i}@m",
                               "state": "working"} for i in range(8) for k in range(20)]}
        big = idlemon.agent_view(many, {}, T0)
        self.assertLessEqual(len(json.dumps(big, separators=(",", ":"))), idlemon.VIEW_MAX)
        self.assertEqual(len(big["agents"][0]["b"]), 20)  # the count stays


class UpdateTests(Base):
    async def test_stuck_update_is_dropped_once(self):
        cancel = mock.AsyncMock(return_value="dropped")
        rec = {"phase": "drain", "since": T0, "by": "x@m", "waiting": [A], "held": []}
        await self.tick(74 * MIN, cancel_update=cancel, update_rec=rec)
        cancel.assert_not_awaited()
        alerts = await self.tick(76 * MIN, cancel_update=cancel, update_rec=rec)
        cancel.assert_awaited_once()
        self.assertIn("is dropped now", alerts[0])
        await self.tick(77 * MIN, cancel_update=cancel, update_rec=rec)
        cancel.assert_awaited_once()
        self.assertTrue(any(t.title.startswith("[idlemon:update-stuck]") for t in self.svc.state.tasks.values()))

    async def test_old_held_mail(self):
        cancel = mock.AsyncMock()
        rec = {"phase": "restarting", "since": T0 + 70 * MIN, "held": [[A, B, "hi", T0]]}
        await self.tick(80 * MIN, cancel_update=cancel, update_rec=rec)
        cancel.assert_awaited_once()
        self.assertTrue(any(t.title.startswith("[idlemon:held-mail]") for t in self.svc.state.tasks.values()))


HOUR = 60 * MIN


class StaleBlockTests(Base):
    """#885: a block is for the user only; a stale block with no ask for the user goes back to open."""

    def setUp(self):
        super().setUp()
        for k, v in {"WORKLOG_BLOCK_STALE_HOURS": 2, "WORKLOG_BLOCK_GRACE_MIN": 60, "WORKLOG_BLOCK_DRY": False}.items():
            p = mock.patch.object(config, k, v)
            p.start()
            self.addCleanup(p.stop)

    def block(self, text: str, by: str = f"{A}/sub-1", title: str = "Item", at: float = 0.0) -> int:
        self.svc.at(at).apply({"op": "add", "by": B, "title": title, "topic": "app"})
        n = max(self.svc.state.tasks)
        self.svc.at(at).apply({"op": "claim", "by": by, "task": n, "text": "start"})
        self.svc.at(at).apply({"op": "block", "by": by, "task": n, "text": text})
        return n

    async def test_a_clear_ask_for_the_user_stays_blocked(self):
        texts = ["ACTION for you: reply 'ok'", "Needs user decision: A or B", "Decisions for you: D1-D5",
                 "Decision for you in the Doc", "Reply A or B", "run: sudo systemctl restart x",
                 "the user must sign in on the phone", "Needs you at the machine",
                 "Run on gx10-645d: ~/bin/gcloud auth login, then I check the logs"]
        nums = [self.block(t) for t in texts]
        for t in (3 * HOUR, 5 * HOUR):
            await self.tick(t)
        self.assertEqual([self.svc.state.tasks[n].status for n in nums], ["blocked"] * len(nums))
        self.assertEqual(self.svc.delivered, [])

    async def test_a_wait_gets_one_message_then_goes_back_to_open(self):
        n = self.block("waits for the GPU job to finish")
        self.assertEqual(await self.tick(119 * MIN), [])
        alerts = await self.tick(121 * MIN)
        self.assertEqual(len(self.svc.delivered), 1)
        worker, text = self.svc.delivered[0]
        self.assertEqual(worker, A)  # the subagent's main agent
        self.assertIn(f"#{n}", text)
        self.assertIn("wl depends", text)
        self.assertIn("wl defer", text)
        self.assertIn("wl link", text)
        self.assertTrue(any("asked about blocked work items" in a for a in alerts))
        await self.tick(150 * MIN)
        self.assertEqual(len(self.svc.delivered), 1)  # once
        self.assertEqual(self.svc.state.tasks[n].status, "blocked")  # the grace time runs
        alerts = await self.tick(182 * MIN)
        task = self.svc.state.tasks[n]
        self.assertEqual(task.status, "open")
        self.assertEqual(task.owner, "")
        self.assertIn("no ask for the user", task.notes[-1][2])
        self.assertIn("is open again", task.notes[-1][2])
        self.assertIn("moved back to open", self.svc.delivered[-1][1])
        self.assertTrue(any(f"#{n} moved back to open" in a for a in alerts))
        self.assertTrue(any(t.title.startswith("[idlemon:block-stale]") for t in self.svc.state.tasks.values()))
        await self.tick(300 * MIN)
        self.assertEqual(self.monitor.blocks, {})  # pruned: no longer blocked

    async def test_the_agent_fixes_it_in_the_grace_time(self):
        n = self.block("waits for #3 to be done")
        await self.tick(121 * MIN)
        self.svc.at(130 * MIN).apply({"op": "release", "by": f"{A}/sub-1", "task": n, "text": "use depends"})
        await self.tick(182 * MIN)
        self.assertEqual(self.svc.state.tasks[n].status, "open")
        self.assertEqual(len(self.svc.delivered), 1)  # no "moved back" message

    async def test_no_ask_and_no_wait_goes_back_to_open_at_once(self):
        n = self.block("the build is broken", by=A)
        await self.tick(121 * MIN)
        self.assertEqual(self.svc.state.tasks[n].status, "open")
        self.assertIn("moved back to open", self.svc.delivered[0][1])

    async def test_unsure_stays_blocked_and_the_agent_hears_once(self):
        n = self.block("tabled; needs Apple developer credentials")
        await self.tick(121 * MIN)
        await self.tick(10 * HOUR)
        self.assertEqual(self.svc.state.tasks[n].status, "blocked")
        self.assertEqual(len(self.svc.delivered), 1)
        self.assertIn("not clear", self.svc.delivered[0][1])

    async def test_a_new_block_starts_a_new_clock(self):
        n = self.block("waits for the upstream fix")
        await self.tick(121 * MIN)
        self.svc.at(150 * MIN).apply({"op": "block", "by": f"{A}/sub-1", "task": n, "text": "waits for upstream"})
        await self.tick(182 * MIN)
        self.assertEqual(self.svc.state.tasks[n].status, "blocked")  # blocked again 32 min ago
        await self.tick(271 * MIN)
        self.assertEqual(len(self.svc.delivered), 2)  # one message for the new block

    async def test_a_gone_subagent_routes_to_its_main_agent(self):
        n = self.block("waits for a larger map")
        rows = idlemon.stale_blocks(self.svc.state, T0 + 3 * HOUR, 2 * HOUR)
        self.assertTrue(rows[0]["gone"])
        await self.tick(3 * HOUR)
        self.assertEqual(self.svc.delivered[0][0], A)
        self.assertIn("(gone)", self.svc.delivered[0][1])
        await self.tick(4 * HOUR + MIN)
        self.assertIn("is gone", self.svc.state.tasks[n].notes[-1][2])

    async def test_human_owner_and_person_blocks_are_never_touched(self):
        a = self.block("waits for #80", title="Phone test (owner: johnny, human)")
        b = self.block("parked", by="human:johnny")
        c = self.block("waits for nothing", by="johnnychunglee")
        await self.tick(10 * HOUR)
        await self.tick(20 * HOUR)
        self.assertEqual([self.svc.state.tasks[n].status for n in (a, b, c)], ["blocked"] * 3)
        self.assertEqual(self.svc.delivered, [])

    async def test_other_bots_agents_are_left_to_their_bot(self):
        n = self.block("waits for the job", by="x@other")
        await self.tick(10 * HOUR)
        self.assertEqual(self.svc.state.tasks[n].status, "blocked")
        self.assertEqual(self.svc.delivered, [])

    async def test_dry_run_only_logs(self):
        n = self.block("the build is broken")
        with mock.patch.object(config, "WORKLOG_BLOCK_DRY", True), self.assertLogs("idlemon", "WARNING") as logs:
            await self.tick(121 * MIN)
            await self.tick(122 * MIN)
        self.assertEqual(self.svc.state.tasks[n].status, "blocked")
        self.assertEqual(self.svc.delivered, [])
        dry = [line for line in logs.output if "stale block (dry run)" in line]
        self.assertEqual(len(dry), 1)  # once per item, not each minute
        self.assertIn("would move it back to open", dry[0])

    async def test_off(self):
        n = self.block("the build is broken")
        with mock.patch.object(config, "WORKLOG_BLOCK_STALE_HOURS", 0):
            await self.tick(10 * HOUR)
        self.assertEqual(self.svc.state.tasks[n].status, "blocked")

    async def test_state_survives_a_restart(self):
        n = self.block("waits for the GPU job")
        await self.tick(121 * MIN)
        self.monitor = idlemon.Monitor(self.dir / "idle", self.root)  # a harness restart
        await self.tick(150 * MIN)
        self.assertEqual(len(self.svc.delivered), 1)  # not asked again
        await self.tick(182 * MIN)
        self.assertEqual(self.svc.state.tasks[n].status, "open")


if __name__ == "__main__":
    unittest.main()
