"""The coordinator's rules: agent state, fallback, provider capability, assignment.

    .venv/bin/python -m unittest tests.test_coordinator
"""

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from harness import config, coordinator, limits
from harness import worklog_service as svc
from harness.instances import Instance
from harness.worklog import DISCORD_EPOCH_MS, Task, Worklog


class StateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for patch in (mock.patch.object(limits, "PATH", Path(self.tmp.name) / "usage_limit.json"),
                      mock.patch.object(config, "AUTO_FALLBACK", True),
                      mock.patch.object(config, "SECONDARY_PROVIDER", "kimi"),
                      mock.patch.object(config, "SECONDARY_MODEL", None)):
            patch.start()
            self.addCleanup(patch.stop)
        self.now = time.time()

    def inst(self, **kw):
        return Instance(channel_id=1, name="a", provider=kw.pop("provider", "claude"), workdir="/x", **kw)

    def state(self, inst, turn=None, busy=False, last_user=None, ended=0.0):
        last_user = self.now - 60 if last_user is None else last_user
        return coordinator.agent_state(inst, turn, busy, last_user, ended, self.now - 3600, self.now)

    def test_states(self):
        inst = self.inst()
        self.assertEqual(self.state(inst), ("idle", 60))
        self.assertEqual(self.state(inst, turn={"waiting_background": False}), ("busy", None))
        bg = {"waiting_background": True, "last_event_at": self.now - 30}
        self.assertEqual(self.state(inst, turn=bg), ("background", 30))
        self.assertEqual(self.state(inst, busy=True), ("busy", None))
        self.assertEqual(self.state(inst, last_user=self.now - 10 * 86400), ("dormant", None))
        # A turn in the last days keeps it in use, also with no recent user message (#1239).
        self.assertEqual(self.state(inst, last_user=self.now - 10 * 86400, ended=self.now - 900),
                         ("idle", 900))
        self.assertEqual(self.state(inst, last_user=self.now - 10 * 86400, ended=self.now - 3 * 86400),
                         ("dormant", None))
        self.assertEqual(self.state(self.inst(stopped=True)), ("stopped", None))

    def test_limit_with_and_without_secondary(self):
        limits._save({"resume_at": self.now + 3600, "known": True})
        inst = self.inst()
        self.assertTrue(coordinator.use_secondary(inst))
        self.assertEqual(coordinator.next_provider(inst), "kimi")
        self.assertEqual(self.state(inst)[0], "idle")
        off = self.inst(secondary_provider="")
        self.assertFalse(coordinator.use_secondary(off))
        self.assertEqual(self.state(off), ("limit", None))
        limits._save({"resume_at": self.now - 1, "known": True})
        self.assertFalse(coordinator.use_secondary(inst))
        self.assertEqual(coordinator.next_provider(inst), "claude")

    def test_signed_out_agent_gets_no_work(self):
        # 12-11 arcade-rtx5070 (#1371): the Claude sign-in expired; three dispatches to simlauncher failed.
        inst = self.inst()
        limits.hit_auth("claude", "Failed to authenticate: this login reached its time limit", self.now - 60)
        self.assertEqual(self.state(inst), ("login", None))
        self.assertEqual(self.state(self.inst(provider="kimi")), ("idle", 60))  # another provider's sign-in
        self.assertEqual(self.state(self.inst(stopped=True)), ("stopped", None))
        self.assertEqual(self.state(inst, turn={"waiting_background": False}), ("busy", None))
        limits.clear_auth("claude")
        self.assertEqual(self.state(inst), ("idle", 60))

    def test_background_capability(self):
        self.assertTrue(coordinator.background_ok("claude"))
        self.assertFalse(coordinator.background_ok("kimi"))
        self.assertFalse(coordinator.background_ok("muse"))
        self.assertFalse(coordinator.background_ok("unknown"))


class FakeService:
    """The parts of WorklogService that coordinator.plan reads."""

    _file_set = staticmethod(svc.WorklogService._file_set)
    _dispatched_in_flight = svc.WorklogService._dispatched_in_flight

    def __init__(self):
        self.state = Worklog()
        self._offers = {}
        self.attempts = {}
        self.seq = 0

    def event(self, ev, at):
        self.seq += 1
        ok, text = self.state.apply((int(at * 1000) - DISCORD_EPOCH_MS) << 22 | self.seq, ev)
        assert ok, text

    def _dispatch_attempts(self, num):
        return self.attempts.get(num, (0.0, 0))

    def _dispatch_due(self, num, now):
        at, attempts = self._dispatch_attempts(num)
        if not attempts:
            return True
        if attempts >= config.WORKLOG_DISPATCH_RETRIES:
            return False
        return now - at >= config.WORKLOG_DISPATCH_BACKOFF * 2 ** (attempts - 1)


def agent(worker, state="idle", idle=600.0, provider="claude"):
    return coordinator.AgentStatus(worker, state, idle, provider, coordinator.background_ok(provider))


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.now = time.time()
        self.svc = FakeService()
        t0 = self.now - 3600
        for name, desc in (("cl@m", "claude in /p/proj"), ("ki@m", "kimi in /q/proj")):
            self.svc.event({"op": "register", "by": name, "bot": 1, "desc": desc}, t0)
        for patch in (mock.patch.object(config, "WORKLOG_DISPATCH_AFTER", 60),
                      mock.patch.object(config, "WORKLOG_DISPATCH_MAX", 0),
                      mock.patch.object(config, "WORKLOG_DISPATCH_MAX_PER_AGENT", 1)):
            patch.start()
            self.addCleanup(patch.stop)

    def add(self, title, topic="proj", at=None, **extra):
        self.svc.event({"op": "add", "by": "user", "title": title, "topic": topic, **extra},
                       at or self.now - 600)
        return max(self.svc.state.tasks)

    def plan(self, *agents):
        return coordinator.plan(self.svc, list(agents), self.now)

    def test_invariant_idle_capable_agent_gets_ready_work_in_one_loop(self):
        num = self.add("fix it")
        p = self.plan(agent("cl@m"))
        self.assertEqual([(a.worker, t.num) for a, t in p.assign], [("cl@m", num)])
        self.assertEqual([f for f in p.findings if f.violation], [])

    def test_a_reopened_item_is_planned_again_despite_old_passes(self):
        num = self.add("said done")
        self.svc.event({"op": "claim", "by": "cl@m", "task": num}, self.now - 500)
        self.svc.event({"op": "done", "by": "cl@m", "task": num, "text": "done"}, self.now - 400)
        self.svc.event({"op": "pass", "by": "cl@m", "task": num, "text": "not now"}, self.now - 300)
        self.assertEqual(self.plan(agent("cl@m")).assign, [])
        self.svc.event({"op": "reopen", "by": "jo@example.com", "task": num}, self.now - 200)
        p = self.plan(agent("cl@m"))
        self.assertEqual([(a.worker, t.num) for a, t in p.assign], [("cl@m", num)])

    def test_own_claim_does_not_hold_an_idle_agent_back(self):
        parked = self.add("waits for a deploy")
        self.svc.event({"op": "claim", "by": "cl@m", "task": parked}, self.now - 300)
        num = self.add("ready work")
        p = self.plan(agent("cl@m"))
        self.assertEqual([(a.worker, t.num) for a, t in p.assign], [("cl@m", num)])

    def test_claude_agents_are_preferred_and_each_agent_gets_one(self):
        first, second = self.add("first", prio=1), self.add("second")
        p = self.plan(agent("ki@m", provider="kimi", idle=9000), agent("cl@m", idle=100))
        self.assertEqual([(a.worker, t.num) for a, t in p.assign], [("cl@m", first), ("ki@m", second)])
        self.assertFalse(p.assign[1][0].background_ok)

    def test_background_turn_takes_work_only_when_its_cli_runs_subagents(self):
        self.add("work")
        self.assertEqual(self.plan(agent("ki@m", state="background", provider="kimi")).assign, [])
        self.assertEqual(len(self.plan(agent("cl@m", state="background")).assign), 1)

    def test_short_idle_and_new_work_wait(self):
        self.add("work")
        self.assertEqual(self.plan(agent("cl@m", idle=30)).assign, [])
        self.svc.state.tasks.clear()
        self.add("brand new", at=self.now - 10)
        self.assertEqual(self.plan(agent("cl@m")).assign, [])

    def test_unplaced_work_is_a_violation_with_its_reason(self):
        num = self.add("flaky")
        self.svc.attempts[num] = (self.now - 10, config.WORKLOG_DISPATCH_RETRIES)
        p = self.plan(agent("cl@m"))
        self.assertEqual(p.assign, [])
        (f,) = p.findings
        self.assertEqual((f.task, f.reason, f.workers, f.violation), (num, "retries", ["cl@m"], True))
        self.assertIn("retries", f.text())
        self.assertEqual(p.blocks, {"cl@m": "retries"})

    def test_all_agents_passed_is_reported_and_busy_is_not(self):
        num = self.add("not ours")
        for w in ("cl@m", "ki@m"):
            self.svc.event({"op": "pass", "by": w, "task": num, "text": "other project"}, self.now - 60)
        (f,) = self.plan(agent("cl@m"), agent("ki@m", provider="kimi")).findings
        self.assertEqual((f.reason, f.violation), ("passed", True))
        other = self.add("busy topic")
        p = self.plan(agent("cl@m", state="busy", idle=None))
        f = next(f for f in p.findings if f.task == other)
        self.assertEqual((f.reason, f.violation), ("busy", False))

    def test_all_topic_agents_passed_goes_to_the_agent_that_last_worked_it(self):
        # #1263: only cl@m has the topic "infra"; pf@m's subagent did the work and released it.
        self.svc.event({"op": "register", "by": "cl@m", "bot": 1, "desc": "claude in /p/proj",
                        "topics": ["infra"]}, self.now - 3600)
        self.svc.event({"op": "register", "by": "pf@m", "bot": 1, "desc": "claude in /r/pf"}, self.now - 3600)
        num = self.add("coordinator", topic="infra")
        self.svc.event({"op": "claim", "by": "pf@m/sub-1", "task": num}, self.now - 500)
        self.svc.event({"op": "release", "by": "pf@m/sub-1", "task": num}, self.now - 400)
        self.svc.event({"op": "pass", "by": "cl@m", "task": num, "text": "pf owns it"}, self.now - 300)
        p = self.plan(agent("cl@m"), agent("pf@m"))
        self.assertEqual([(a.worker, t.num) for a, t in p.assign], [("pf@m", num)])
        self.assertEqual(p.fallback, {num: "pf@m"})
        # Busy: a "busy" wait (back-pressure), not "every agent passed".
        p = self.plan(agent("cl@m"), agent("pf@m", state="busy", idle=None))
        (f,) = [f for f in p.findings if f.task == num]
        self.assertEqual((f.reason, f.violation, p.fallback), ("busy", False, {num: "pf@m"}))
        # Stopped, or it passed too: no agent, as before.
        (f,) = self.plan(agent("cl@m"), agent("pf@m", state="stopped", idle=None)).findings
        self.assertEqual(f.reason, "passed")
        self.svc.event({"op": "pass", "by": "pf@m", "task": num, "text": "done with it"}, self.now - 200)
        (f,) = self.plan(agent("cl@m"), agent("pf@m")).findings
        self.assertEqual(f.reason, "passed")

    def test_last_worker_order_note_author_then_creator(self):
        self.svc.event({"op": "register", "by": "pf@m", "bot": 1, "desc": "claude in /r/pf"}, self.now - 3600)
        num = self.add("x")
        t = self.svc.state.tasks[num]
        agents = {"cl@m": agent("cl@m"), "ki@m": agent("ki@m", provider="kimi"), "pf@m": agent("pf@m")}
        self.assertIsNone(coordinator.last_worker(t, agents))  # creator "user" is no agent
        t.created_by = "ki@m"
        self.assertEqual(coordinator.last_worker(t, agents), "ki@m")
        self.svc.event({"op": "note", "by": "pf@m/sub-2", "task": num, "text": "found it"}, self.now - 100)
        self.assertEqual(coordinator.last_worker(t, agents), "pf@m")
        t.last_owner = "cl@m"
        self.assertEqual(coordinator.last_worker(t, agents), "cl@m")

    def test_an_agent_that_ended_a_turn_just_now_is_settling_not_dormant(self):
        num = self.add("work")
        (f,) = self.plan(agent("cl@m", idle=20)).findings  # idle under WORKLOG_DISPATCH_AFTER (#806)
        self.assertEqual((f.task, f.reason, f.violation), (num, "settling", False))
        (f,) = self.plan(agent("cl@m", state="dormant", idle=None)).findings
        self.assertEqual(f.reason, "dormant")

    def test_a_signed_out_agent_is_reported_not_dispatched(self):
        num = self.add("work")
        p = self.plan(agent("cl@m", state="login", idle=None))
        self.assertEqual(p.assign, [])
        (f,) = p.findings
        self.assertEqual((f.task, f.reason, f.violation), (num, "login", True))
        self.assertIn("sign in", f.text())

    def test_a_signed_out_agent_is_the_reason_not_used_up_retries(self):
        # #1463: the dispatches failed because the agent was signed out; the finding names the sign-in.
        num = self.add("work")
        self.svc.attempts[num] = (self.now - 60, config.WORKLOG_DISPATCH_RETRIES)
        (f,) = self.plan(agent("cl@m", state="login", idle=None)).findings
        self.assertEqual((f.task, f.reason), (num, "login"))
        (f,) = self.plan(agent("cl@m")).findings  # signed in again: the retries are the reason
        self.assertEqual(f.reason, "retries")

    def test_a_work_item_for_a_human_owner_is_not_planned(self):
        self.add("Review cloud migration (owner: arnab, human)")
        p = self.plan(agent("cl@m"))
        self.assertEqual((p.assign, p.findings), ([], []))

    def test_file_overlap_protects_claimed_work(self):
        busy = self.add("a", files="x.py")
        self.svc.event({"op": "claim", "by": "ki@m", "task": busy}, self.now - 60)
        self.add("b", files="x.py")
        p = self.plan(agent("cl@m"))
        self.assertEqual(p.assign, [])
        self.assertEqual([(f.reason, f.violation) for f in p.findings], [("files", False)])

    def test_deferred_item_is_not_planned_or_reported_until_its_time(self):
        num = self.add("later")
        self.svc.event({"op": "defer", "by": "user", "task": num, "until": self.now + 3600}, self.now - 300)
        p = self.plan(agent("cl@m"))
        self.assertEqual((p.assign, p.findings), ([], []))
        self.now += 3600
        p = self.plan(agent("cl@m"))
        self.assertEqual([(a.worker, t.num) for a, t in p.assign], [("cl@m", num)])

    def test_reporter_repeats_a_finding_only_after_the_repeat_time(self):
        r = coordinator.Reporter()
        f = coordinator.Finding(5, "retries", ["cl@m"])
        self.assertEqual(r.due([f], 1000.0), [f])
        self.assertEqual(r.due([f], 1060.0), [])
        self.assertEqual(r.due([f], 1000.0 + coordinator.REPORT_REPEAT), [f])
        self.assertEqual(r.due([coordinator.Finding(6, "busy", [])], 1000.0), [])


class DispatchTextTests(unittest.TestCase):
    def test_text_fits_the_cli(self):
        t = Task(9, "fix the thing", prio=2)
        claude = coordinator.dispatch_text(t, "a@m", True, "harness")
        kimi = coordinator.dispatch_text(t, "a@m", False, "harness")
        for text in (claude, kimi):
            self.assertTrue(text.startswith("Work item #9 (p2, harness) is claimed for you: fix the thing"))
            self.assertIn('wl done 9 "<result>"', text)
        self.assertIn("start a subagent", claude)
        self.assertNotIn("start a subagent", kimi)
        self.assertIn("cannot run background subagents", kimi)
        self.assertIn("systemd-run --user", kimi)


class StallPolicyTests(unittest.TestCase):
    def test_wait_is_the_nearer_of_stall_and_turn_limit(self):
        with mock.patch.object(config, "AGENT_STALL_AFTER", 1800), \
                mock.patch.object(config, "AGENT_TURN_MAX", 3600):
            turn = {"started_at": 0.0}
            self.assertEqual(coordinator.stall_wait(turn, 100.0), 1800)
            self.assertEqual(coordinator.stall_wait(turn, 3000.0), 600)
            self.assertFalse(coordinator.too_long(turn, 3000.0))
            self.assertTrue(coordinator.too_long(turn, 3600.0))
            coordinator.set_waiting_background(turn, True, 1000.0)
            self.assertIsNone(coordinator.stall_wait(turn, 9000.0))
            coordinator.set_waiting_background(turn, False, 9000.0)
            self.assertEqual(coordinator.foreground_seconds(turn, 9500.0), 1500)
            self.assertFalse(coordinator.too_long(turn, 9500.0))
        with mock.patch.object(config, "AGENT_STALL_AFTER", 0), mock.patch.object(config, "AGENT_TURN_MAX", 0):
            self.assertIsNone(coordinator.stall_wait({"started_at": 0.0}, 1e9))


if __name__ == "__main__":
    unittest.main()
