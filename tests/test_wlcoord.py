"""The worklog coordinator (#1115): progress, claims, acks and retries, dedupe, blocks, capacity.

    .venv/bin/python -m unittest tests.test_wlcoord
"""

import json
import os
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from harness.wlcoord import rules, run, snapshot
from harness.wlcoord.settings import Settings
from harness.wlcoord.snapshot import AgentView, Feed, Snapshot, real_activity
from harness.worklog import DISCORD_EPOCH_MS, DISPATCHED_TEXT, HEARTBEAT_TEXT

T0 = 1_796_700_000.0
MAIN = "placeframe@m1"
W3 = "placeframe-worker@m1"


def eid(t: float, k: int = 0) -> int:
    return (int(t * 1000) - DISCORD_EPOCH_MS) << 22 | k


class History:
    """Worklog events at given times (minutes after T0)."""

    def __init__(self):
        self.events = []
        self.k = 0

    def ev(self, minute: float, **ev):
        self.k += 1
        self.events.append((eid(T0 + minute * 60, self.k), ev))
        return self

    def add(self, minute, by=MAIN, title="Fix the thing that breaks", topic="placeframe", prio=2, **kw):
        return self.ev(minute, op="add", by=by, title=title, area=topic, prio=prio, desc=kw.pop("desc", ""),
                       files=kw.pop("files", ""), owner=kw.pop("owner", ""), after=kw.pop("after", []), **kw)

    def register(self, name=MAIN, desc="claude in /home/u/github"):
        return self.ev(-100, op="register", by=name, machine="m1", bot=1, channel=1, session="s", desc=desc)

    def feed(self, minute) -> Feed:
        f = Feed(sorted(self.events))
        f.upto(T0 + minute * 60)
        return f


def snap_at(h: History, minute: float, agents=None, **extra) -> Snapshot:
    f = h.feed(minute)
    if agents is None:
        agents = {MAIN: AgentView(MAIN, "idle", {"placeframe"})}
    extra.setdefault("last_worker", f.last_worker)
    return Snapshot(T0 + minute * 60, f.wl, agents, f.last_real, f.first_real, f.worker_real, f.releases, **extra)


S = Settings()


class ProgressTests(unittest.TestCase):
    def test_heartbeat_is_never_progress(self):
        h = History().register().add(0).ev(1, op="claim", by=f"{MAIN}/sub-1", task=1, text="start")
        for m in range(30, 200, 30):
            h.ev(m, op="checkin", by=f"{MAIN}/sub-1", task=1, text=HEARTBEAT_TEXT)
        snap = snap_at(h, 200)
        at, src = rules.progress_at(snap.wl.tasks[1], snap)
        self.assertEqual((at, src), (T0 + 60, "claim"))
        st = rules.CoordState()
        self.assertEqual([a.kind for a in rules.claims(snap, st, S)], ["warn"])  # #2313: first a warning
        self.assertEqual([a.kind for a in rules.claims(snap_at(h, 215), st, S)], ["release"])

    def test_note_commit_and_linked_job_are_progress(self):
        h = History().register().add(0).ev(1, op="claim", by=f"{MAIN}/sub-1", task=1, text="start")
        snap = snap_at(h, 120, jobs={1: T0 + 110 * 60})
        self.assertEqual(rules.progress_at(snap.wl.tasks[1], snap)[1], "linked job")
        self.assertEqual(rules.claims(snap, rules.CoordState(), S), [])
        snap = snap_at(h, 120, commits={1: T0 + 100 * 60})
        self.assertEqual(rules.progress_at(snap.wl.tasks[1], snap)[1], "commit")
        h.ev(115, op="note", by=f"{MAIN}/sub-1", task=1, text="found the cause")
        snap = snap_at(h, 120)
        self.assertEqual(rules.progress_at(snap.wl.tasks[1], snap), (T0 + 115 * 60, "activity"))

    def test_wait_checkins_park_and_nudge(self):
        h = History().register().add(0).ev(1, op="claim", by=f"{MAIN}/sub-1", task=1, text="start")
        h.ev(5, op="checkin", by=f"{MAIN}/sub-1", task=1, text="waits for the deploy")
        h.ev(40, op="checkin", by=f"{MAIN}/sub-1", task=1, text="still waiting for deploy")
        st = rules.CoordState()
        kinds = [a.kind for a in rules.claims(snap_at(h, 70), st, S)]
        self.assertEqual(kinds, ["park", "nudge"])
        self.assertEqual(rules.claims(snap_at(h, 71), st, S), [])  # each once

    def test_release_loop_escalates(self):
        h = History().register().add(0)
        for m in (1, 100, 200):
            h.ev(m, op="claim", by=f"{MAIN}/sub-1", task=1, text="go")
            h.ev(m + 95, op="release", by="harness@m1", task=1, harness=True, text="no check-in")
        h.ev(300, op="claim", by=f"{MAIN}/sub-1", task=1, text="go")
        st = rules.CoordState()
        self.assertEqual([a.kind for a in rules.claims(snap_at(h, 400), st, S)], ["warn"])
        acts = rules.claims(snap_at(h, 415), st, S)
        self.assertEqual([a.kind for a in acts], ["release", "escalate"])


class P1AgentClaimTests(unittest.TestCase):
    def test_report_held_by_agent_with_only_heartbeats_is_dispatched(self):
        # #1098: report_watch files a p1 item with --owner main; only heartbeats follow.
        h = History().register().add(0, prio=1, owner=MAIN, title="Web report: phone image rotated")
        h.ev(0.05, op="note", by=MAIN, task=1, text="From 1 issue report(s) 20261209-045200-195a25")
        h.ev(25, op="checkin", by=MAIN, task=1, text=HEARTBEAT_TEXT)
        st = rules.CoordState()
        acts, _ = rules.decide(snap_at(h, 12), st, S)
        self.assertEqual([a.kind for a in acts if a.task == 1], ["dispatch"])
        self.assertEqual(st.assigned[1]["agent"], MAIN)
        # The ack: a subagent claims it.
        h.ev(14, op="note", by=f"{MAIN}/sub-1098", task=1, text="sub-1098 started: reading the report")
        acts, _ = rules.decide(snap_at(h, 15), st, S)
        self.assertNotIn(1, st.assigned)
        self.assertEqual(st.acks[-1][0], 1)

    def test_agent_working_on_it_itself_is_not_redispatched(self):
        h = History().register().add(0, prio=1, owner=MAIN, title="App report: clock directions")
        h.ev(5, op="note", by=MAIN, task=1, text="fix committed, tests pass")
        acts, _ = rules.decide(snap_at(h, 12), rules.CoordState(), S)
        self.assertEqual([a for a in acts if a.task == 1], [])


class AssignTests(unittest.TestCase):
    def agents(self, busy_main=0, busy_w3=0):
        return {MAIN: AgentView(MAIN, "busy", {"placeframe"}, busy_subs={f"{MAIN}/sub-{i}" for i in range(busy_main)}),
                W3: AgentView(W3, "idle", {"placeframe"}, busy_subs={f"{W3}/sub-{i}" for i in range(busy_w3)})}

    def test_fewest_busy_agent_gets_it_and_ack_resend_reassign_escalate(self):
        h = History().register().register(W3).add(-5, prio=2)  # older than the new-item grace
        st = rules.CoordState()
        acts, cap = rules.decide(snap_at(h, 1, self.agents(busy_main=5, busy_w3=1)), st, S)
        self.assertEqual([(a.kind, a.agent) for a in acts], [("dispatch", W3)])
        self.assertEqual(cap[W3]["signal"], "up")
        acts, _ = rules.decide(snap_at(h, 22, self.agents(5, 1)), st, S)
        self.assertEqual([(a.kind, a.agent) for a in acts], [("resend", W3)])
        acts, _ = rules.decide(snap_at(h, 43, self.agents(5, 1)), st, S)
        self.assertEqual([(a.kind, a.agent) for a in acts], [("reassign", MAIN)])
        acts, _ = rules.decide(snap_at(h, 64, self.agents(5, 1)), st, S)
        self.assertEqual([(a.kind, a.agent) for a in acts], [("resend", MAIN)])
        acts, _ = rules.decide(snap_at(h, 85, self.agents(5, 1)), st, S)
        self.assertEqual([a.kind for a in acts], ["escalate"])

    def test_machine_cap_and_no_per_agent_limit_of_one(self):
        h = History().register()
        for words in ("viewer zoom wheel", "upload page button", "rooms anchor grow", "voice text store",
                      "tile memory cap", "deploy lock flock"):
            h.add(-5, title=f"Fix the {words} now")
        s = Settings(subagent_cap=4)
        acts, cap = rules.decide(snap_at(h, 1, {MAIN: AgentView(MAIN, "background", {"placeframe"},
                                                                busy_subs={"a/sub-1"})}), rules.CoordState(), s)
        disp = [a for a in acts if a.kind == "dispatch"]
        self.assertEqual(sum(len(a.tasks) for a in disp), 3)  # 4 cap - 1 busy
        self.assertEqual(cap[MAIN]["target"], 7)

    def test_dormant_placeframe_agent_gets_work_others_do_not(self):  # D6, user 12-09
        h = History().register().add(0)
        other = "beacon@m1"
        agents = {MAIN: AgentView(MAIN, "dormant", {"placeframe"}),
                  other: AgentView(other, "idle", {"placeframe"})}
        acts, _ = rules.decide(snap_at(h, 30, agents), rules.CoordState(), S)
        self.assertEqual([(a.kind, a.agent) for a in acts], [("dispatch", MAIN)])
        # A non-placeframe agent never gets a Placeframe item, even when it is the only one.
        acts, _ = rules.decide(snap_at(h, 30, {other: agents[other]}), rules.CoordState(), S)
        self.assertEqual([a.kind for a in acts], ["orphan"])  # #2093: the dashboard only, no agent of its topic
        self.assertIn("no agent takes its topic", acts[0].why)

    def test_item_of_an_agent_on_another_machine_is_not_an_orphan(self):  # 12-10 act mode: #1175 simlauncher@arcade
        h = History().register().add(0, by="sim@m2", topic="sim")
        h.ev(-90, op="register", by="sim@m2", machine="m2", bot=2, channel=2, session="s", desc="kimi in C:/sim")
        f = h.feed(60)
        remote = snapshot.agents_elsewhere(f.wl, {MAIN: AgentView(MAIN, "idle", {"placeframe"})}, "m1",
                                           T0 + 3600, S.remote_seen_h * 3600)
        self.assertEqual(list(remote), ["sim@m2"])
        st = rules.CoordState()
        snap = snap_at(h, 60, remote=remote)
        acts, cap = rules.decide(snap, st, S)
        self.assertEqual(acts, [])  # no dispatch here, no orphan line, no escalation to main
        m = rules.metrics(snap, st, S, cap)
        self.assertEqual((m["ready"], m["ready_elsewhere"], m["ready_unassigned"], m["oldest_ready_min"]),
                         (0, 1, 0, 0))
        # Not seen for longer than remote_seen_h: no agent takes it anywhere, so it escalates as before.
        stale = snapshot.agents_elsewhere(f.wl, {}, "m1", T0 + S.remote_seen_h * 3600 + 7200, S.remote_seen_h * 3600)
        self.assertEqual(stale, {})
        acts, _ = rules.decide(snap_at(h, 60), rules.CoordState(), S)
        self.assertEqual([a.kind for a in acts], ["orphan"])  # #2093: no agent of its topic: the dashboard only

    def test_dormant_stopped_and_passed(self):
        h = History().register().add(0)
        h.ev(0.5, op="pass", by=W3, task=1, text="not mine")
        agents = {MAIN: AgentView(MAIN, "stopped", {"placeframe"}), W3: AgentView(W3, "idle", {"placeframe"})}
        acts, _ = rules.decide(snap_at(h, 30, agents), rules.CoordState(), S)
        self.assertEqual([a.kind for a in acts], ["orphan", "escalate"])
        self.assertIn("stopped, dormant", acts[0].why)

    def test_orphan_escalation_only_to_agents_of_its_topic(self):  # #2093, user 12-24: autopilot #1559-#1564
        ap2, ap = "autopilot-2@m1", "autopilot@m2"
        h = History().register().register(ap2).add(0, by=ap, topic="autopilot", title="Run the arcade test now")
        h.ev(0.5, op="pass", by=ap2, task=1, text="needs the Windows game PC")
        h.ev(0.6, op="pass", by=f"{MAIN}/sub-9", task=1, text="not a placeframe topic")
        agents = {MAIN: AgentView(MAIN, "idle", {"placeframe", "github"}),
                  ap2: AgentView(ap2, "idle", {"autopilot"})}
        s = Settings(escalate_to=MAIN)
        st = rules.CoordState()
        acts, _ = rules.decide(snap_at(h, 30, agents), st, s)
        self.assertEqual([a.kind for a in acts], ["orphan"])  # the dashboard only: never MAIN, never ap2 (passed)
        self.assertIn("every agent of its topic passed", acts[0].why)
        for m in (31, 60 * 12, 60 * 23):  # no repeat in 24 h (the 12 h re-sends were noise)
            self.assertEqual(rules.decide(snap_at(h, m, agents), st, s)[0], [])
        self.assertEqual([a.kind for a in rules.decide(snap_at(h, 60 * 25, agents), st, s)[0]], ["orphan"])
        # An agent of its topic on another machine did not pass: its bot takes it, no orphan here.
        remote = {ap: AgentView(ap, "remote", {"autopilot"}, machine="m2")}
        self.assertEqual(rules.decide(snap_at(h, 30, agents, remote=remote), rules.CoordState(), s)[0], [])

    def test_orphan_escalation_goes_to_the_topic_agent_not_the_main_session(self):  # #2093
        ap2 = "autopilot-2@m1"
        h = History().register().register(ap2).add(0, topic="autopilot", title="Run the arcade test now")
        agents = {MAIN: AgentView(MAIN, "idle", {"placeframe"}), ap2: AgentView(ap2, "stopped", {"autopilot"})}
        acts, _ = rules.decide(snap_at(h, 30, agents), rules.CoordState(), Settings(escalate_to=MAIN))
        self.assertEqual([(a.kind, a.agent) for a in acts], [("orphan", ""), ("escalate", ap2)])
        # A Placeframe item still escalates to the main session.
        h = History().register().register(W3).add(0)
        agents = {MAIN: AgentView(MAIN, "stopped", {"placeframe"}), W3: AgentView(W3, "stopped", {"placeframe"})}
        acts, _ = rules.decide(snap_at(h, 30, agents), rules.CoordState(), Settings(escalate_to=MAIN))
        self.assertEqual([(a.kind, a.agent) for a in acts], [("orphan", ""), ("escalate", MAIN)])

    def test_file_overlap_protects(self):
        h = History().register().add(0, files="a.py").add(0, title="Another different change here", files="a.py")
        h.ev(1, op="claim", by=f"{MAIN}/sub-1", task=1, text="go")
        acts, _ = rules.decide(snap_at(h, 2), rules.CoordState(), S)
        self.assertEqual([a for a in acts if a.kind == "dispatch"], [])


class ShadowReviewTests(unittest.TestCase):
    """The faults found in the 12-09 shadow log (sub-1115b)."""

    def agents(self):
        return {MAIN: AgentView(MAIN, "background", {"placeframe"}, busy_subs={f"{MAIN}/sub-a", f"{MAIN}/sub-b"}),
                W3: AgentView(W3, "idle", {"placeframe"})}

    def test_deferred_after_dispatch_is_not_sent_again(self):  # #1238
        h = History().register().register(W3).add(-5)
        st = rules.CoordState()
        acts, _ = rules.decide(snap_at(h, 1, self.agents()), st, S)
        self.assertEqual([(a.kind, a.agent) for a in acts], [("dispatch", W3)])
        h.ev(5, op="defer", by="harness-2@m1", task=1, until=T0 + 120 * 60)
        acts, _ = rules.decide(snap_at(h, 25, self.agents()), st, S)
        self.assertEqual(acts, [])
        self.assertNotIn(1, st.assigned)

    def test_item_goes_back_to_the_agent_that_worked_on_it(self):  # #1053, #1115, #1005
        h = History().register().register(W3).add(-600)
        h.ev(-500, op="claim", by=f"{MAIN}/sub-1", task=1, text="go")
        h.ev(-400, op="note", by=f"{MAIN}/sub-1", task=1, text="rebased; merge after the demo")
        h.ev(-399, op="release", by=f"{MAIN}/sub-1", task=1)
        h.ev(-398, op="defer", by=f"{MAIN}/sub-1", task=1, until=T0)
        acts, _ = rules.decide(snap_at(h, 1, self.agents()), rules.CoordState(), S)
        self.assertEqual([(a.kind, a.agent) for a in acts], [("dispatch", MAIN)])  # not the less busy W3

    def test_affinity_does_not_cross_projects_or_passes(self):
        other = "harness-2@m1"
        h = History().register().register(W3).add(-600)
        h.ev(-500, op="note", by=other, task=1, text="deferred: demo")
        h.ev(-400, op="note", by=f"{MAIN}/sub-1", task=1, text="looked")
        h.ev(-300, op="pass", by=MAIN, task=1, text="not mine")
        agents = {**self.agents(), other: AgentView(other, "idle", {"harness"})}
        acts, _ = rules.decide(snap_at(h, 1, agents), rules.CoordState(), S)
        self.assertEqual([(a.kind, a.agent) for a in acts], [("dispatch", W3)])

    def test_new_agent_item_waits_for_its_author(self):  # #1244
        h = History().register().register(W3).add(0)
        st = rules.CoordState()
        acts, _ = rules.decide(snap_at(h, 1, self.agents()), st, S)
        self.assertEqual(acts, [])
        h.ev(1.5, op="claim", by=f"{MAIN}/sub-9", task=1, text="go")
        acts, _ = rules.decide(snap_at(h, 4, self.agents()), st, S)
        self.assertEqual([a for a in acts if a.kind == "dispatch"], [])
        # A source item (a report) has no grace.
        h2 = History().register().register(W3).add(0, title="Dashboard problem (disk): disk full. Find it: x")
        acts, _ = rules.decide(snap_at(h2, 1, self.agents()), rules.CoordState(), S)
        self.assertEqual([a.kind for a in acts], ["dispatch"])

    def test_p1_holder_is_asked_once_then_released_for_the_next_agent(self):  # #1195-#1200
        h = History().register().register(W3).add(0, prio=1, owner=W3, title="App report: mic opens again")
        st = rules.CoordState()
        seen = []
        for m in range(1, 60):
            acts, _ = rules.decide(snap_at(h, m, self.agents()), st, S)
            seen += [(m, a.kind, a.agent) for a in acts if a.kind != "nudge"]
        kinds = [k for _, k, _ in seen]
        self.assertEqual(kinds.count("dispatch"), 1)
        self.assertIn(("release", W3), [(k, g) for _, k, g in seen])
        self.assertIn(("reassign", MAIN), [(k, g) for _, k, g in seen])
        rel = next(i for i, x in enumerate(seen) if x[1] == "release")
        self.assertEqual(seen[rel + 1][1:], ("reassign", MAIN))

    def test_p1_holder_that_worked_on_it_gets_no_dispatch(self):  # #1133: "sub-1133 started" by the agent
        h = History().register().register(W3).add(0, prio=1, owner=W3, title="App report: stale walking cues")
        h.ev(5, op="checkin", by=W3, task=1, text="sub-1133 started: drop stale cues", family=True)
        st = rules.CoordState()
        for m in range(6, 40):
            acts, _ = rules.decide(snap_at(h, m, self.agents()), st, S)
            self.assertEqual([a for a in acts if a.kind == "dispatch"], [], m)

    def test_ack_then_no_second_dispatch_at_once(self):
        h = History().register().register(W3).add(-5)
        st = rules.CoordState()
        rules.decide(snap_at(h, 1, self.agents()), st, S)
        h.ev(3, op="note", by=f"{W3}/sub-1", task=1, text="started, reading")
        acts, _ = rules.decide(snap_at(h, 4, self.agents()), st, S)
        self.assertEqual([a for a in acts if a.kind == "dispatch"], [])
        self.assertNotIn(1, st.assigned)

    def test_orphan_line_only_with_its_escalation(self):
        h = History().register().add(-60, topic="nobody")
        st = rules.CoordState()
        kinds = []
        for m in range(0, 10):
            acts, _ = rules.decide(snap_at(h, m, {MAIN: AgentView(MAIN, "idle", {"placeframe"})}), st, S)
            kinds += [a.kind for a in acts]
        self.assertEqual(kinds, ["orphan"])  # #2093: no agent takes "nobody": no message


class DedupeTests(unittest.TestCase):
    def test_same_problem_group_and_similar_titles(self):
        h = History().register()
        for i in range(3):
            h.add(i, title=f"Dashboard problem (new-camera-model): new camera, lens ?x?. Find it: /tmp/tmp{i}/x.insv")
        h.add(5, title="Viewer street view arrows point the wrong way on stairs")
        h.add(6, title="Viewer street view arrows point the wrong way on the stairs")
        st = rules.CoordState()
        acts = rules.dedupe(snap_at(h, 10), st, S)
        self.assertEqual([(a.kind, a.task, a.tasks) for a in acts],
                         [("duplicate", 2, [1]), ("duplicate", 3, [1]), ("duplicate", 5, [4])])
        acts, _ = rules.decide(snap_at(h, 11), st, S)
        self.assertEqual(sorted(n for a in acts if a.kind == "dispatch" for n in a.tasks), [1, 4])

    def test_different_source_keys_are_not_duplicates(self):
        # #2310 was dropped as a duplicate of #2309: two waste items with different tags and like titles.
        h = History().register()
        h.add(0, title="[waste:cpu:colmap-matcher] Long CPU-bound run: move feature matching to the GPU")
        h.add(1, title="[waste:cpu:colmap-mapper] Long CPU-bound run: move feature matching to the GPU")
        h.add(2, title="Long CPU-bound run: move feature matching to the GPU")  # no key: the title check runs
        acts = rules.dedupe(snap_at(h, 5), rules.CoordState(), S)
        self.assertEqual([(a.kind, a.task, a.tasks) for a in acts], [("dup_flag", 3, [1])])

    def test_source_keys(self):
        h = History().register().add(0, title="[waste:read:floorplan] Repeated work").add(
            0, title="[upstream] Answer bob on outernet-foundation/placeframe#12")
        f = h.feed(1)
        self.assertEqual(rules.source_key(f.wl.tasks[1]), "waste:read:floorplan")
        self.assertEqual(rules.source_key(f.wl.tasks[2]), "github:outernet-foundation/placeframe#12")


class BlockTests(unittest.TestCase):
    def test_block_on_done_item_and_block_without_ask(self):
        h = History().register().add(0).add(0, title="Second piece of separate work").add(
            0, title="Third piece of other work here")
        h.ev(1, op="block", by=MAIN, task=2, text="waits for #1 to finish")
        h.ev(1, op="block", by=MAIN, task=3, text="waits for the 2026-12-14 date")
        h.ev(2, op="done", by=MAIN, task=1, text="ok")
        with mock.patch.object(rules, "user_ask", lambda text: ""):
            acts = rules.deps_and_blocks(snap_at(h, 3), rules.CoordState())
        self.assertEqual([(a.kind, a.task) for a in acts], [("unblock", 2), ("block_no_ask", 3)])
        self.assertIn("defer --until 2026-12-14", acts[1].why)

    def test_missing_dependency(self):
        h = History().register().add(0, after=[999])
        acts = rules.deps_and_blocks(snap_at(h, 1), rules.CoordState())
        self.assertEqual([(a.kind, a.tasks) for a in acts], [("dep_missing", [999])])


class FeedTests(unittest.TestCase):
    def test_activity_rules(self):
        self.assertFalse(real_activity({"op": "checkin", "by": "a", "text": HEARTBEAT_TEXT}))
        self.assertFalse(real_activity({"op": "claim", "by": "a", "text": DISPATCHED_TEXT}))
        self.assertFalse(real_activity({"op": "send", "by": "a", "text": "hi"}))
        self.assertFalse(real_activity({"op": "release", "by": "harness@m", "harness": True}))
        self.assertTrue(real_activity({"op": "note", "by": "a/sub-1", "text": "did x"}))

    def test_source_script_events_are_not_first_agent_work(self):
        h = History().register().add(0, owner=MAIN).ev(0.1, op="note", by=MAIN, task=1, text="From 1 report")
        h.ev(30, op="note", by=f"{MAIN}/sub-1", task=1, text="found it")
        f = h.feed(40)
        self.assertEqual(f.first_real[1], T0 + 30 * 60)


class RunTests(unittest.TestCase):
    def test_shadow_tick_and_replay_change_nothing(self):
        h = History().register().add(0, title="Ready work for the coordinator to give out")
        with tempfile.TemporaryDirectory() as d:
            data = Path(d)
            (data / "idle").mkdir()
            db = sqlite3.connect(data / "worklog.db")
            db.execute("create table events(id integer primary key, json text not null)")
            db.executemany("insert into events values (?, ?)", [(i, json.dumps(e)) for i, e in h.events])
            db.commit()
            db.close()
            before = (data / "worklog.db").read_bytes()
            now = T0 + 600
            (data / "idle" / "idlemon.json").write_text(json.dumps(
                {"t": now, "agents": [{"name": MAIN, "raw": "idle", "bg_ok": True}], "subagents": []}))
            (data / "idle" / "2026-12.jsonl").write_text(json.dumps(
                {"t": T0 + 60, "agents": [{"w": MAIN, "s": "idle"}]}) + "\n")
            with mock.patch.object(run, "DATA", data), mock.patch.object(run, "OUT", data / "wlcoord"), \
                    mock.patch.object(run, "REPOS", []), mock.patch.object(run.time, "time", lambda: now), \
                    mock.patch.dict(os.environ, {"COORD_ACT": ""}):
                res = run.tick("shadow")
                self.assertEqual([r["kind"] for r in res["actions"]], ["dispatch"])
                self.assertTrue((data / "wlcoord" / "shadow.jsonl").exists())
                self.assertEqual(json.loads((data / "wlcoord" / "state.json").read_text())["assigned"]["1"]["agent"],
                                 MAIN)
                rep = run.replay(days=600 / 86400, step=60, end=now)
                self.assertEqual(rep["dispatched_items"], 1)
            self.assertEqual((data / "worklog.db").read_bytes(), before)

    def test_wl_call_reads_the_api_answer(self):
        import io

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        with tempfile.TemporaryDirectory() as d, mock.patch.object(run, "DATA", Path(d)), \
                mock.patch.dict(os.environ, {"WORKLOG_TOKEN": "t"}):
            with mock.patch.object(run.urllib.request, "urlopen",
                                   lambda req, timeout: Resp(b'{"ok": true, "text": "sent to x"}')):
                self.assertEqual(run.wl_call(["send", "x", "hi"], "coordinator@m1"), "sent to x")
            with mock.patch.object(run.urllib.request, "urlopen",
                                   lambda req, timeout: Resp(b'{"ok": false, "text": "no work item #9"}')):
                self.assertEqual(run.wl_call(["show", "9"], "coordinator@m1"), "refused: no work item #9")

    def test_act_commands(self):
        h = History().register().add(0, title="Ready work for the coordinator to give out")
        snap = snap_at(h, 1)
        cmds = run.to_wl(rules.Action("dispatch", 1, MAIN, tasks=[1]), snap)
        self.assertEqual(cmds[0][:2], ["send", MAIN])
        self.assertIn("#1 (p2)", cmds[0][2])
        self.assertEqual(run.to_wl(rules.Action("release", 1, MAIN, why="x"), snap)[0][:3], ["release", "1", "--force"])


SCARA = "scara@m2"


class MachinesTests(unittest.TestCase):
    """#1811: one coordinator (on m1) covers the agents of other machines through their bots' "agents" events."""

    def history(self, view_at=0.0, jobs=None):
        h = History().register()
        h.ev(-100, op="register", by=SCARA, machine="m2", bot=2, channel=2, session="s", desc="claude in /x/scara")
        h.add(-5, by=SCARA, title="Fix the arm calibration drift", topic="scara")
        if view_at is not None:
            h.ev(view_at, op="agents", by="harness@m2", machine="m2", agents=[{"n": SCARA, "s": "idle"}],
                 working=[], jobs=jobs or {})
        return h

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        (self.data / "idle").mkdir()

    def live(self, h: History, minute: float, machines: dict, idle_subs: int = 0):
        """run.live_snapshot over these events, as the coordinator on m1 reads them."""
        db = self.data / "worklog.db"
        db.unlink(missing_ok=True)
        c = sqlite3.connect(db)
        c.execute("create table events(id integer primary key, json text not null)")
        c.executemany("insert into events values (?, ?)", [(i, json.dumps(e)) for i, e in sorted(h.events)])
        c.commit()
        c.close()
        now = T0 + minute * 60
        subs = [{"name": f"{MAIN}/sub-{i}", "parent": MAIN, "state": "working"} for i in range(idle_subs)]
        (self.data / "idle" / "idlemon.json").write_text(json.dumps(
            {"t": now, "agents": [{"name": MAIN, "raw": "idle", "bg_ok": True}], "subagents": subs}))
        s = Settings(machines=machines, worktree_roots=())
        with mock.patch.object(run, "DATA", self.data), mock.patch.object(run, "MACHINE", "m1"), \
                mock.patch.object(run, "REPOS", []):
            return run.live_snapshot(now, s), s

    def test_settings_parse(self):
        from harness.wlcoord.settings import _machines
        self.assertEqual(_machines("acerhelios300=act, GX10-645d.local=shadow,arcade"),
                         {"acerhelios300": "act", "gx10-645d": "shadow", "arcade": "shadow"})

    def test_dispatch_to_an_agent_on_another_machine(self):
        snap, s = self.live(self.history(), 1, {"m2": "act"})
        self.assertEqual(snap.agents[SCARA].machine, "m2")
        st = rules.CoordState()
        acts, cap = rules.decide(snap, st, s)
        self.assertEqual([(a.kind, a.agent, a.tasks, a.mode) for a in acts], [("dispatch", SCARA, [1], "")])
        m = rules.metrics(snap, st, s, cap)
        self.assertEqual(m["machines"], {"m2": {"mode": "act", "view": "view"}})
        self.assertEqual((m["ready"], m["ready_elsewhere"]), (1, 0))
        # The next tick does not send it again (no double dispatch); the claim of its subagent is the ack.
        acts, _ = rules.decide(self.live(self.history(), 2, {"m2": "act"})[0], st, s)
        self.assertEqual(acts, [])
        h = self.history().ev(3, op="claim", by=f"{SCARA}/sub-1", task=1, text="start")
        rules.decide(self.live(h, 4, {"m2": "act"})[0], st, s)
        self.assertEqual((st.assigned, [n for n, _ in st.acks]), ({}, [1]))

    def test_shadow_machine_is_logged_not_posted(self):
        snap, s = self.live(self.history(), 1, {"m2": "shadow"})
        acts, _ = rules.decide(snap, rules.CoordState(), s)
        self.assertEqual([(a.kind, a.agent, a.mode) for a in acts], [("dispatch", SCARA, "shadow")])

    def test_uncovered_machine_is_left_to_its_bot(self):
        snap, s = self.live(self.history(), 1, {})
        self.assertNotIn(SCARA, snap.agents)  # its view is not read
        acts, cap = rules.decide(snap, rules.CoordState(), s)
        self.assertEqual(acts, [])  # no dispatch, no orphan
        self.assertEqual(rules.metrics(snap, rules.CoordState(), s, cap)["ready_elsewhere"], 1)

    def test_offline_machine_gets_no_dispatch_and_no_escalation(self):
        snap, s = self.live(self.history(), 200, {"m2": "act"})  # the last view and event: 200 min ago
        self.assertNotIn(SCARA, snap.agents)
        st = rules.CoordState()
        acts, cap = rules.decide(snap, st, s)
        self.assertEqual(acts, [])
        m = rules.metrics(snap, st, s, cap)
        self.assertEqual((m["machines"]["m2"]["view"], m["ready_elsewhere"], m["ready_unassigned"]), ("offline", 1, 0))

    def test_online_machine_with_no_view_escalates_once(self):
        h = self.history(view_at=None)  # its bot runs code from before #1811
        h.ev(25, op="note", by=f"{SCARA}/sub-2", task=1, text="looked at it")
        st = rules.CoordState()
        acts, _ = rules.decide(self.live(h, 10, {"m2": "act"})[0], st, Settings(machines={"m2": "act"}))
        self.assertEqual(acts, [])  # the first view comes a minute after the lease names the machine
        acts, _ = rules.decide(*self.live_st(h, 26, {"m2": "act"}, st))
        self.assertEqual([a.kind for a in acts], ["escalate"])
        self.assertIn("m2 is covered", acts[0].why)
        acts, _ = rules.decide(*self.live_st(h, 27, {"m2": "act"}, st))
        self.assertEqual(acts, [])

    def test_machine_that_went_silent_is_not_escalated(self):
        # The machine shut down or left the network: its last view is also its last event (gx10-645d, 12-28).
        h = self.history(view_at=10)
        st = rules.CoordState()
        rules.decide(*self.live_st(h, 11, {"m2": "act"}, st))
        acts, _ = rules.decide(*self.live_st(h, 40, {"m2": "act"}, st))  # view and events 30 min old: silent
        self.assertEqual([a for a in acts if a.kind == "escalate"], [])
        # A worker of m2 posts again but its bot posts no view: escalate.
        h.ev(45, op="note", by=f"{SCARA}/sub-2", task=1, text="looked at it")
        acts, _ = rules.decide(*self.live_st(h, 46, {"m2": "act"}, st))
        self.assertEqual([a.kind for a in acts if a.kind == "escalate"], ["escalate"])
        self.assertIn("posted no agent view", next(a.why for a in acts if a.kind == "escalate"))

    def live_st(self, h, minute, machines, st):
        snap, s = self.live(h, minute, machines)
        return snap, st, s

    def claim_history(self, last_m2_event: float, jobs=None):
        h = self.history(view_at=None).ev(0, op="claim", by=f"{SCARA}/sub-1", task=1, text="start")
        h.ev(last_m2_event, op="agents", by="harness@m2", machine="m2", agents=[{"n": SCARA, "s": "idle"}],
             working=[], jobs=jobs or {})
        return h

    def kinds(self, snap, s):
        return [(a.kind, a.mode) for a in rules.claims(snap, rules.CoordState(), s)]

    def test_claim_clock_per_machine(self):
        # p2: release after 90 min with no progress (first the warning, #2313).
        h = self.claim_history(95)
        self.assertEqual(self.kinds(*self.live(h, 100, {})), [])  # not covered, online: its bot's 30-min clock
        self.assertEqual(self.kinds(*self.live(h, 100, {"m2": "act"})), [("warn", "")])
        snap, s = self.live(h, 100, {"m2": "shadow"})
        acts = rules.claims(snap, rules.CoordState(), s)
        rules.tag_shadow(acts, snap, s)
        self.assertEqual([(a.kind, a.mode) for a in acts], [("warn", "shadow")])
        # Offline (no event from m2 for 2 h): its bot runs no clock, so the coordinator releases its dead claims.
        self.assertEqual(self.kinds(*self.live(self.claim_history(10), 300, {})), [("warn", "")])
        # A linked job on m2 that changed (from its view) is progress.
        h = self.claim_history(95, jobs={"1": int(T0 + 94 * 60)})
        self.assertEqual(self.kinds(*self.live(h, 100, {"m2": "act"})), [])

    def test_subagent_cap_is_per_machine(self):
        h = self.history()
        h.add(-5, title="Fix the viewer zoom wheel")
        snap, s = self.live(h, 1, {"m2": "act"}, idle_subs=2)
        s.subagent_cap = 2  # m1 is full, m2 is not
        acts, _ = rules.decide(snap, rules.CoordState(), s)
        self.assertEqual([(a.kind, a.agent, a.tasks) for a in acts], [("dispatch", SCARA, [1])])

    def test_act_tick_takes_the_lease_and_posts(self):
        h = self.history()
        posts = []

        def wl_call(argv, worker):
            posts.append((worker, argv[:2]))
            return "ok"

        def tick(machines, events=None):
            posts.clear()
            snap, s = self.live(events or h, 1, machines)
            with mock.patch.object(run, "DATA", self.data), mock.patch.object(run, "OUT", self.data / "wlcoord"), \
                    mock.patch.object(run, "MACHINE", "m1"), mock.patch.object(run, "REPOS", []), \
                    mock.patch.object(run.time, "time", lambda: T0 + 60), mock.patch.object(run, "wl_call", wl_call), \
                    mock.patch.dict(os.environ, {"COORD_ACT": "1"}):
                (self.data / "wlcoord" / "state.json").unlink(missing_ok=True)
                return run.tick("act", s)

        res = tick({"m2": "act"})
        self.assertEqual(posts, [("coordinator@m1", ["lease", "wlcoord"]), ("coordinator@m1", ["send", SCARA])])
        self.assertEqual(run.cover_text(Settings(machines={"m2": "act", "m3": "shadow"}), "m1"),
                         "worklog coordinator (#1811): act on m1,m2; shadow on m3")
        res = tick({"m2": "shadow"})
        self.assertEqual(posts, [("coordinator@m1", ["lease", "wlcoord"])])  # the dispatch is only logged
        self.assertEqual([r["mode"] for r in res["actions"]], ["shadow"])
        # Another coordinator holds the lease: this one posts nothing.
        other = self.history().ev(0.5, op="lease", by="coordinator@m9", res="wlcoord", ttl=1800, why="act on m9")
        res = tick({"m2": "act"}, other)
        self.assertEqual(posts, [])
        self.assertEqual([r["mode"] for r in res["actions"]], ["passive"])
        self.assertIn("coordinator@m9", res["metrics"]["passive"])


class WorktreeProgressTests(unittest.TestCase):
    """#2313: 12-27, #2302, #2304 and #2272 were released after 94-142 min while their subagents worked: their
    commits said "(work item N)", a working subagent was forgotten when it stopped writing, and a quiet linked job
    was no progress."""

    def claim(self, prio=2):
        return History().register().add(0, prio=prio).ev(1, op="claim", by=f"{MAIN}/sub-1", task=1, text="start")

    def test_commit_names_item_as_work_item(self):
        self.assertEqual(snapshot.item_refs("Rentals: rolling 24 h cap (work item 2302)"), {2302})
        self.assertEqual(snapshot.item_refs("fix (#2313): x; Work items 77"), {2313, 77})
        self.assertEqual(snapshot.item_refs("network item 55, item 66, #7b"), set())

    def test_worktree_names(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("placeframe-nav-wt-2272", "placeframe-nav-wt-2025-server", "pf-wt-sub-1117",
                         "jcl5m1-wt-1115b", "pf-wt-1012-build.log", "placeframe-nav", "x-wt-99"):
                os.makedirs(os.path.join(d, name))
            for name in ("placeframe-nav-wt-2272", "placeframe-nav-wt-2025-server", "pf-wt-sub-1117",
                         "jcl5m1-wt-1115b", "placeframe-nav"):
                Path(d, name, ".git").write_text("gitdir: x")  # x-wt-99 has no .git: not a worktree
            got = {n: [os.path.basename(p) for p in ps] for n, ps in snapshot.worktrees([d]).items()}
            self.assertEqual(got, {2272: ["placeframe-nav-wt-2272"], 2025: ["placeframe-nav-wt-2025-server"],
                                   1117: ["pf-wt-sub-1117"], 1115: ["jcl5m1-wt-1115b"]})

    def test_commits_and_files_in_a_worktree(self):
        with tempfile.TemporaryDirectory() as d:
            repo, wt = os.path.join(d, "repo"), os.path.join(d, "repo-wt-77")

            def git(*a, cwd=repo):
                env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@x", GIT_COMMITTER_NAME="t",
                           GIT_COMMITTER_EMAIL="t@x")
                subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, env=env)
            os.makedirs(repo)
            git("init", "-q", "-b", "main")
            Path(repo, ".gitignore").write_text("build/\n")
            git("add", ".gitignore")
            git("commit", "-q", "-m", "start")
            git("worktree", "add", "-q", "--detach", wt)
            Path(wt, "a.py").write_text("x = 1\n")
            git("add", "a.py", cwd=wt)
            git("commit", "-q", "-m", "Fix the thing (work item 77)", cwd=wt)  # a detached HEAD: no branch
            refs = snapshot.commit_refs([repo, wt])
            self.assertEqual(list(refs), [77])
            self.assertLess(abs(refs[77] - time.time()), 120)
            now = time.time()
            self.assertEqual(snapshot.worktree_changes({77}, [d], now), {})  # nothing changed
            os.makedirs(os.path.join(wt, "build"))
            Path(wt, "build", "out.bin").write_text("x")  # ignored: not progress
            self.assertEqual(snapshot.worktree_changes({77}, [d], now), {})
            Path(wt, "a.py").write_text("x = 2\n")
            os.utime(os.path.join(wt, "a.py"), (now - 300, now - 300))
            self.assertEqual(snapshot.worktree_changes({77}, [d], now), {77: now - 300})
            self.assertEqual(snapshot.worktree_changes({78}, [d], now), {})  # only the items asked for

    def test_worktree_files_after_the_claim_are_progress(self):
        h = self.claim()
        snap = snap_at(h, 100, files={1: T0 + 80 * 60})
        self.assertEqual(rules.progress_at(snap.wl.tasks[1], snap), (T0 + 80 * 60, "worktree files"))
        snap = snap_at(h, 100, files={1: T0 - 60})  # an old change from before the claim
        self.assertEqual(rules.progress_at(snap.wl.tasks[1], snap)[1], "claim")

    def test_warning_then_release(self):
        h = self.claim()
        st = rules.CoordState()
        acts = rules.claims(snap_at(h, 92), st, S)
        self.assertEqual([(a.kind, a.agent) for a in acts], [("warn", f"{MAIN}/sub-1")])
        self.assertIn("releases it in 15 min", acts[0].why)
        self.assertEqual(rules.claims(snap_at(h, 100), st, S), [])  # one warning, then it waits
        acts = rules.claims(snap_at(h, 107), st, S)
        self.assertEqual([a.kind for a in acts], ["release"])
        self.assertIn("warned 15 min ago", acts[0].why)
        self.assertEqual(rules.claims(snap_at(h, 108), st, S), [])  # once

    def test_progress_after_the_warning_keeps_the_claim(self):
        h = self.claim()
        st = rules.CoordState()
        self.assertEqual([a.kind for a in rules.claims(snap_at(h, 92), st, S)], ["warn"])
        snap = snap_at(h, 107, commits={1: T0 + 100 * 60})  # it commits after the warning
        self.assertEqual(rules.claims(snap, st, S), [])
        # A new clock: the next warning comes 90 min after that commit, not a release at once.
        snap = snap_at(h, 192, commits={1: T0 + 100 * 60})
        self.assertEqual([a.kind for a in rules.claims(snap, st, S)], ["warn"])

    def test_warn_min_zero_releases_at_once(self):
        acts = rules.claims(snap_at(self.claim(), 92), rules.CoordState(), Settings(warn_min=0))
        self.assertEqual([a.kind for a in acts], ["release"])

    def test_warn_is_sent_to_the_claimant(self):
        snap = snap_at(self.claim(), 92)
        a = rules.claims(snap, rules.CoordState(), S)[0]
        argv = run.to_wl(a, snap)[0]
        self.assertEqual(argv[:2], ["send", f"{MAIN}/sub-1"])
        self.assertIn("work item 1", argv[2])

    def test_working_subagent_is_remembered(self):
        # 12-27 #2302: the idle monitor showed a working subagent, then it stopped writing (waited for a deploy).
        h = self.claim()
        st = rules.CoordState()
        agents = {MAIN: AgentView(MAIN, "background", {"placeframe"})}
        rules.decide(snap_at(h, 60, agents, working={1: T0 + 60 * 60}), st, S)
        acts, _ = rules.decide(snap_at(h, 95, agents), st, S)
        self.assertEqual([a.kind for a in acts if a.task == 1], [])  # 35 min since the subagent worked
        acts, _ = rules.decide(snap_at(h, 106, agents), st, S)
        self.assertEqual([(a.kind, a.why) for a in acts if a.task == 1],
                         [("nudge", "no progress for 46 min (last: working subagent)")])
        st2 = rules.CoordState.from_dict(json.loads(json.dumps(st.to_dict())))  # kept in state.json
        self.assertEqual(st2.working_seen, {1: T0 + 60 * 60})

    def test_active_linked_job_is_progress_now(self):
        now = T0 + 200 * 60
        jobs = {"jobs": {
            "1|unit|deploy": {"task": 1, "kind": "unit", "changed": T0, "ended": False, "stalled": True},
            "2|unit|tests": {"task": 2, "kind": "unit", "changed": T0 + 60, "ended": True},
            "3|job|gone": {"task": 3, "kind": "job", "changed": T0 + 120, "ended": False, "missing": True}}}
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "linkjobs.json")
            Path(path).write_text(json.dumps({"t": now - 60, **jobs}))
            self.assertEqual(snapshot.linked_job_changes(path, now), {1: now, 2: T0 + 60})
            Path(path).write_text(json.dumps({"t": now - 3600, **jobs}))  # an old poll: change times only
            self.assertEqual(snapshot.linked_job_changes(path, now), {1: T0, 2: T0 + 60})
        h = self.claim(prio=1)
        snap = snap_at(h, 300, jobs={1: T0 + 300 * 60})  # a quiet deploy in a queue for 5 h
        self.assertEqual(rules.claims(snap, rules.CoordState(), S), [])


if __name__ == "__main__":
    unittest.main()
