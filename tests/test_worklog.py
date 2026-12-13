"""Worklog rules: claims, check-ins, leases, messages, encoding, replay.

    .venv/bin/python -m unittest tests.test_worklog
"""

import unittest
import unittest.mock

from harness.worklog import (
    CHECKIN_EVERY, LEASE_CHECK_LOST, LEASE_CHECK_YIELD, LEASE_RESEARCH_MAX, LEASE_RESERVE, LEASE_YIELD_GRACE, OPS,
    RELEASE_DONE_FROM, TEXT_MAX, CommandError, Worklog, decode, encode, event_time, harness_release, run_command,
    split_event, summary,
)

EPOCH_MS = 1420070400000


def sid(seconds: float, seq: int = 0) -> int:
    """A Discord-style id for a unix time (seconds), with a tiebreak sequence."""
    return (int(seconds * 1000) - EPOCH_MS) << 22 | seq


T0 = 1_800_000_000.0


class Log:
    """Applies events at given times, like the service does with Discord ids."""

    def __init__(self):
        self.state = Worklog()
        self.seq = 0

    def post(self, at: float, ev: dict):
        self.seq += 1
        return self.state.apply(sid(T0 + at, self.seq), ev)

    def wl(self, at: float, worker: str, argv: str):
        text, ev, _ = run_command(self.state, argv, worker, set(), now=T0 + at)
        return self.post(at, ev) if ev else (True, text)


class ClaimTests(unittest.TestCase):
    def setUp(self):
        self.log = Log()
        self.log.wl(0, "a", 'add "Speed up reconstructor" --files r.py --prio 1')

    def test_claim_is_exclusive_while_checked_in(self):
        self.assertTrue(self.log.wl(1, "a", 'claim 1 "starting fp16 descriptors"')[0])
        ok, text = self.log.wl(2, "b", "claim 1")
        self.assertFalse(ok)
        self.assertIn("held by a", text)

    def test_lapsed_claim_can_be_taken_and_owner_is_told(self):
        self.log.wl(1, "a", "claim 1")
        ok, _ = self.log.wl(1 + CHECKIN_EVERY + 1, "b", "claim 1")
        self.assertTrue(ok)
        self.assertEqual(self.log.state.tasks[1].owner, "b")
        self.assertIn("lapsed", self.log.state.inbox("a", set())[0].text)

    def test_checkin_refreshes_the_claim(self):
        self.log.wl(1, "a", "claim 1")
        self.assertTrue(self.log.wl(CHECKIN_EVERY - 10, "a", 'checkin 1 "fp16 path compiles, validating"')[0])
        self.assertFalse(self.log.wl(CHECKIN_EVERY + 60, "b", "claim 1")[0])
        self.assertEqual(self.log.state.tasks[1].progress, "fp16 path compiles, validating")

    def test_checkin_is_one_to_ten_words(self):
        self.log.wl(1, "a", "claim 1")
        with self.assertRaises(CommandError):
            run_command(self.log.state, 'checkin 1 "' + "word " * 11 + '"', "a", set())
        with self.assertRaises(CommandError):
            run_command(self.log.state, 'checkin 1 ""', "a", set())
        # the rule holds even for an event posted some other way
        self.assertFalse(self.log.post(2, {"op": "checkin", "by": "a", "task": 1, "text": "x " * 11})[0])

    def test_only_the_owner_checks_in(self):
        self.log.wl(1, "a", "claim 1")
        self.assertFalse(self.log.wl(2, "b", 'checkin 1 "sneaky"')[0])

    def test_done_by_owner_tells_the_creator(self):
        self.log.wl(1, "b", "claim 1")
        self.assertTrue(self.log.wl(5, "b", 'done 1 "committed abc123"')[0])
        self.assertEqual(self.log.state.tasks[1].status, "done")
        self.assertIn("committed abc123", self.log.state.inbox("a", set())[0].text)
        self.assertFalse(self.log.wl(6, "c", "claim 1")[0])

    def test_harness_can_release_a_lapsed_claim(self):
        self.log.wl(1, "a", "claim 1")
        ok, _ = self.log.post(CHECKIN_EVERY + 5, {"op": "release", "by": "harness@m", "task": 1,
                                                 "text": "no check-in for 30 min", "harness": True})
        self.assertTrue(ok)
        self.assertEqual((self.log.state.tasks[1].status, self.log.state.tasks[1].owner), ("open", ""))


class ReleaseDoneTests(unittest.TestCase):
    """#1115 (12-09): a bot that woke with a 30-hour-old view released 16 claims; 13 items were done and opened again."""

    def setUp(self):
        self.log = Log()
        self.log.wl(0, "a", 'add "Fix it"')
        self.log.wl(1, "a/sub-1", "claim 1")

    def test_release_never_reopens_a_done_item(self):
        self.log.wl(2, "a", 'done 1 "fixed"')
        ok, text = self.log.post(3, {"op": "release", "by": "harness@m2", "task": 1, "harness": True,
                                     "text": "no check-in from a/sub-1 for 30 min"})
        self.assertFalse(ok)
        self.assertIn("does not reopen", text)
        self.assertEqual(self.log.state.tasks[1].status, "done")
        ok, _ = self.log.wl(4, "b", "release 1 --force")
        self.assertFalse(ok)
        self.assertTrue(self.log.wl(5, "a", "reopen 1")[0])  # only reopen reopens
        self.assertEqual(self.log.state.tasks[1].status, "open")

    def test_old_events_keep_the_old_rule(self):
        log = Log()
        t = RELEASE_DONE_FROM - T0 - 100  # before the rule
        log.wl(t, "a", 'add "Fix it"')
        log.wl(t + 1, "a", 'done 1 "fixed"')
        self.assertTrue(log.post(t + 2, {"op": "release", "by": "harness@m2", "task": 1, "harness": True})[0])
        self.assertEqual(log.state.tasks[1].status, "open")

    def test_rule_starts_2026_12_09_16_00_utc(self):
        """#1361: the value was 12-17 12:00 UTC, so releases on 12-09..12-11 still reopened done items."""
        self.assertEqual(RELEASE_DONE_FROM, 1796832000.0)
        for offset, status in ((-0.001, "open"), (0.0, "done"), (0.001, "done")):
            log = Log()
            t = RELEASE_DONE_FROM - T0 + offset
            log.wl(t - 2, "a", 'add "Fix it"')
            log.wl(t - 1, "a", 'done 1 "fixed"')
            log.post(t, {"op": "release", "by": "harness@m2", "task": 1, "harness": True})
            self.assertEqual(log.state.tasks[1].status, status, offset)

    def test_harness_release_from_a_stale_view_is_refused(self):
        stale = harness_release("m2", self.log.state.tasks[1], "no check-in")  # the view: claimed by a/sub-1
        self.log.wl(2, "a", "release 1")
        self.log.wl(3, "a/sub-2", "claim 1")
        ok, text = self.log.post(4, stale)
        self.assertFalse(ok)
        self.assertIn("stale release", text)
        self.assertEqual(self.log.state.tasks[1].owner, "a/sub-2")
        ok, _ = self.log.post(5, harness_release("m2", self.log.state.tasks[1], "no check-in"))
        self.assertTrue(ok)  # a current view releases
        self.assertEqual(self.log.state.tasks[1].status, "open")

    def test_stale_block_release_still_works(self):
        self.log.wl(2, "a/sub-1", 'block 1 "waits"')
        ok, _ = self.log.post(3, harness_release("m1", self.log.state.tasks[1], "stale block"))
        self.assertTrue(ok)
        self.assertEqual(self.log.state.tasks[1].status, "open")


class StaleTests(unittest.TestCase):
    def test_stale_after_checkin_period_or_with_a_lapsed_claim(self):
        log = Log()
        log.wl(0, "a", 'add "x"')
        log.wl(1, "a", "claim 1")
        log.wl(CHECKIN_EVERY - 60, "b", "register")
        st = log.state
        self.assertFalse(st.is_stale("a", T0 + 60))
        self.assertTrue(st.is_stale("a", T0 + CHECKIN_EVERY + 5))  # lapsed claim
        self.assertFalse(st.is_stale("b", T0 + CHECKIN_EVERY + 5))
        self.assertTrue(st.is_stale("b", T0 + 2 * CHECKIN_EVERY))  # not seen for 30 min
        self.assertTrue(st.is_stale("nobody", T0))


class ReadyTaskTests(unittest.TestCase):
    def setUp(self):
        self.log = Log()
        self.log.wl(0, "a", 'add "base" --prio 2 --topic x')
        self.log.wl(1, "a", 'add "later" --prio 1 --after 1 --topic x')
        self.log.wl(2, "a", 'add "low" --prio 3 --topic x')
        self.log.wl(2, "c", "topics x")

    def test_dependencies_hold_a_task_back_until_done(self):
        st = self.log.state
        self.assertEqual([t.num for t in st.ready()], [1, 3])
        self.assertEqual(st.waiting_on(st.tasks[2]), [1])
        self.log.wl(3, "b", "claim 1")
        self.log.wl(4, "b", 'done 1 "ok"')
        self.assertEqual([t.num for t in st.ready()], [2, 3])  # p1 first

    def test_pass_hides_a_task_from_that_worker_and_its_subagents(self):
        self.assertTrue(self.log.wl(3, "b", 'pass 1 "other project"')[0])
        self.assertEqual([t.num for t in self.log.state.ready("b/sub-1")], [3])
        self.assertEqual([t.num for t in self.log.state.ready("c")], [1, 3])
        self.assertIn("other project", self.log.state.tasks[1].passes["b"])
        self.assertFalse(self.log.post(4, {"op": "pass", "by": "b", "task": 3, "text": ""})[0])

    def test_pass_refuses_a_user_pause(self):
        # #1479: simlauncher passed on its own #1175 when the user paused it; the item stayed open and the
        # idle monitor filed a review item. A pause is a block, depends or defer, not a pass.
        for text in ("User paused Nuclear Option work while another agent fixes telemetry. "
                     "Resume only when the user says so.",
                     "User paused Nuclear Option work; resume with answer A (new war) only when the user says so.",
                     "Paused by user: another agent fixes telemetry",
                     "the user stopped this work"):
            with self.assertRaises(CommandError) as cm:
                run_command(self.log.state, ["pass", "1", text], "b", set())
            self.assertIn("wl block 1", str(cm.exception))
            self.assertIn("wl depends 1", str(cm.exception))
        self.assertEqual(self.log.state.tasks[1].passes, {})
        for text in ("other project", "needs a GPU this machine does not have", "user-facing docs, not mine"):
            self.assertTrue(self.log.wl(3, "b", ["pass", "1", text])[0], text)

    def test_depends_and_next(self):
        self.assertTrue(self.log.wl(3, "a", "depends 3 --on 1,2")[0])
        self.assertEqual([t.num for t in self.log.state.ready()], [1])
        text = run_command(self.log.state, "next", "c", set())[0]
        self.assertIn("#1", text)
        self.assertIn("wl claim 1", text)
        self.assertFalse(self.log.wl(4, "a", "depends 3 --on 99")[0])


class DeferTests(unittest.TestCase):
    """`wl defer N --until DATE`: a "not before" time; the item is not ready until then."""

    def setUp(self):
        self.log = Log()
        self.log.wl(0, "c", "register")
        self.log.wl(0, "a", 'add "first" --prio 1 --topic c')
        self.log.wl(0, "a", 'add "second" --topic c')

    def ready(self, at, worker=""):
        return [t.num for t in self.log.state.ready(worker, T0 + at)]

    def test_defer_parses_utc_and_clear(self):
        from harness.worklog import fmt_utc, parse_until
        self.assertEqual(parse_until("2027-01-16"), 1800057600.0)
        self.assertEqual(parse_until("2027-01-16T08:30"), 1800057600.0 + 8.5 * 3600)
        self.assertEqual(fmt_utc(1800057600.0), "2027-01-16 UTC")
        self.assertEqual(fmt_utc(1800057600.0 + 8.5 * 3600), "2027-01-16 08:30 UTC")
        for bad in ("16.01.2027", "2027-13-01", "tomorrow"):
            with self.assertRaises(CommandError):
                parse_until(bad)
        for argv in ("defer 1", "defer 1 --until 2027-01-16 --clear"):
            with self.assertRaises(CommandError):
                run_command(self.log.state, argv, "a", set())
        _, ev, _ = run_command(self.log.state, "defer 1 --until 2027-01-16T08:30", "a", set())
        self.assertEqual(ev, {"op": "defer", "by": "a", "task": 1, "until": 1800057600.0 + 8.5 * 3600})
        _, ev, _ = run_command(self.log.state, "defer 1 --clear", "a", set())
        self.assertEqual(ev["until"], 0)

    def test_deferred_item_is_not_ready_until_its_time(self):
        until = T0 + 3600
        self.assertTrue(self.log.post(1, {"op": "defer", "by": "a", "task": 1, "until": until})[0])
        self.assertEqual(self.ready(2), [2])
        self.assertIn("#2", run_command(self.log.state, "next", "c", set(), now=T0 + 2)[0])
        self.assertEqual(self.ready(3600), [1, 2])  # ready by itself at the time
        self.assertTrue(self.log.wl(5, "a", "defer 1 --clear")[0])
        self.assertEqual((self.log.state.tasks[1].until, self.ready(6)), (0, [1, 2]))
        self.assertFalse(self.log.post(7, {"op": "defer", "by": "a", "task": 99, "until": until})[0])

    def test_waits_gives_each_cause_and_ready_uses_it(self):
        """#1554: Worklog.waits is the one readiness rule (ready, coordinators, dashboard)."""
        st = self.log.state
        t1, t2 = st.tasks[1], st.tasks[2]
        self.assertEqual(st.waits(t1, T0), {})
        t1.until, t1.after = T0 + 60, [2]
        t1.title = "Review it (owner: arnab, human)"
        self.assertEqual(st.waits(t1, T0), {"until": T0 + 60, "after": [2], "for": "arnab"})
        t2.status = "done"
        t1.title = "Phone test (owner: human)"
        self.assertEqual(st.waits(t1, T0 + 60), {"for": "a person"})
        self.assertNotIn(1, [t.num for t in st.ready(now=T0 + 60)])
        t1.title = "plain"
        self.assertEqual((st.waits(t1, T0 + 60), t1.person()), ({}, ""))
        self.assertIn(1, [t.num for t in st.ready(now=T0 + 60)])

    def test_show_list_and_add_until(self):
        self.assertTrue(self.log.wl(1, "a", 'add "later" --until 2027-01-16')[0])
        self.assertEqual(self.log.state.tasks[3].until, 1800057600.0)
        self.assertEqual(self.ready(2), [1, 2])
        show = run_command(self.log.state, "show 3", "a", set(), now=T0 + 2)[0]
        self.assertIn("deferred: until 2027-01-16 UTC", show)
        listed = run_command(self.log.state, "list", "a", set(), now=T0 + 2)[0]
        self.assertIn("(deferred until 2027-01-16 UTC)", listed)
        self.assertNotIn("deferred", run_command(self.log.state, "list", "a", set(), now=1800057600.0)[0])

    def test_old_bot_refuses_defer_and_ignores_add_until(self):
        old = Worklog()
        old_ops = OPS - {"defer"}  # the ops an old bot knows
        with unittest.mock.patch("harness.worklog.OPS", old_ops):
            self.assertTrue(old.apply(sid(T0, 1), {"op": "add", "by": "a", "title": "x", "until": T0 + 99})[0])
            ok, text = old.apply(sid(T0, 2), {"op": "defer", "by": "a", "task": 1, "until": T0 + 99})
        self.assertFalse(ok)
        self.assertIn("unknown event", text)
        self.assertEqual((old.tasks[1].status, len(old.tasks)), ("open", 1))


class TopicMatchTests(unittest.TestCase):
    def test_keys_and_matching(self):
        from harness.worklog import Worker, topic_keys, topic_matches
        w = Worker("placeframe-compute@m", desc="claude in /home/u/github/placeframe-nav", topics=["localizer"])
        keys = topic_keys(w)
        self.assertEqual(keys, {"placeframe-compute", "placeframe-nav", "localizer"})
        self.assertTrue(topic_matches("placeframe", keys))  # extends "placeframe-..."
        self.assertTrue(topic_matches("Localizer", keys))
        self.assertFalse(topic_matches("harness", keys))
        self.assertFalse(topic_matches("", keys))  # no topic: nobody's
        h = Worker("harness-2@m", desc="claude in /x/discord_agent")
        self.assertTrue(topic_matches("harness", topic_keys(h)))
        self.assertTrue(topic_matches("harness", topic_keys(Worker("bot@m", desc="claude in /x/discord_agent"),
                                                            {"discord_agent": "harness"})))

    def test_wl_topics_and_next(self):
        log = Log()
        log.wl(0, "a", 'add "harness work" --topic harness')
        log.wl(0, "a", 'add "app work" --topic app')
        log.wl(1, "pf@m", "register")
        self.assertIn("no open work item", run_command(log.state, "next", "pf@m", set())[0])
        self.assertTrue(log.wl(2, "pf@m", "topics app,maps")[0])
        self.assertIn("#2", run_command(log.state, "next", "pf@m", set())[0])
        self.assertIn("app", run_command(log.state, "topics", "pf@m", set())[0])


class TopicSetTests(unittest.TestCase):
    def setUp(self):
        self.log = Log()
        self.log.wl(0, "maker@m", 'add "fix maps"')
        self.log.wl(1, "doer@m", "claim 1")

    def test_owner_can_set_and_a_note_is_recorded(self):
        ok, text = self.log.wl(2, "doer@m", "topic-set 1 placeframe")
        self.assertTrue(ok, text)
        task = self.log.state.tasks[1]
        self.assertEqual(task.topic, "placeframe")
        self.assertEqual(task.notes[-1][1:], ("doer@m", "[topic] (none) -> placeframe"))
        self.assertIn("[placeframe] fix maps", run_command(self.log.state, "list", "", set())[0])
        self.assertIn("topic: placeframe", run_command(self.log.state, "show 1", "", set())[0])

    def test_creator_subagents_and_people_can_set(self):
        for at, who, topic in ((2, "maker@m", "a1"), (3, "doer@m/sub-2", "a2"),
                               (4, "human:jo", "a3"), (5, "jo@example.com", "a4")):
            ok, text = self.log.wl(at, who, f"topic-set 1 {topic}")
            self.assertTrue(ok, f"{who}: {text}")
            self.assertEqual(self.log.state.tasks[1].topic, topic)
        self.assertEqual(self.log.state.tasks[1].notes[-1][2], "[topic] a3 -> a4")

    def test_parent_of_a_subagent_owner_can_set(self):
        self.log.wl(2, "x@m/sub-1", 'add "sub work"')
        self.assertTrue(self.log.wl(3, "x@m", "topic-set 2 harness")[0])

    def test_other_agent_and_unknown_work_item_are_refused(self):
        ok, text = self.log.wl(2, "other@m", "topic-set 1 placeframe")
        self.assertFalse(ok)
        self.assertEqual(text, "only the owner or creator can change the topic of #1")
        self.assertEqual(self.log.state.tasks[1].topic, "")
        ok, text = self.log.wl(3, "doer@m", "topic-set 9 placeframe")
        self.assertFalse(ok)
        self.assertIn("no work item #9", text)

    def test_event_is_short_and_summarised(self):
        _, ev, _ = run_command(self.log.state, "topic-set 1 placeframe", "doer@m", set())
        self.assertEqual(ev, {"op": "area_set", "by": "doer@m", "task": 1, "area": "placeframe"})  # old wire names
        self.assertIn("area_set", OPS)
        self.assertEqual(len(split_event(ev)), 1)  # no parts: a topic is short
        self.assertIn("moved #1 to topic placeframe", summary(ev))


class TopicTests(unittest.TestCase):
    """Topics (the old name in the wire events: areas) with parent topics."""

    def setUp(self):
        self.log = Log()
        for i, topic in enumerate(("placeframe", "app", "maps", "harness")):
            self.log.wl(0, "maker@m", f'add "{topic} work" --topic {topic}')

    def test_new_command_names_and_old_aliases(self):
        for argv in ("topics a,b", "areas a,b"):
            _, ev, _ = run_command(self.log.state, argv, "w@m", set())
            self.assertEqual(ev, {"op": "register", "by": "w@m", "areas": ["a", "b"]})
        for argv in ("topic x --note hi", "area x --note hi"):
            self.assertEqual(run_command(self.log.state, argv, "w@m", set())[1]["op"], "area")
        for argv in ("topic-set 1 x", "area-set 1 x"):
            self.assertEqual(run_command(self.log.state, argv, "w@m", set())[1],
                             {"op": "area_set", "by": "w@m", "task": 1, "area": "x"})
        for flag in ("--topic", "--area"):
            self.assertEqual(run_command(self.log.state, f'add "t" {flag} x', "w@m", set())[1]["area"], "x")
        help_text = run_command(self.log.state, "help", "w@m", set())[0]
        for name in ("wl topics", "wl topic NAME", "wl topic-set", "wl topic-parent", "--topic"):
            self.assertIn(name, help_text)
        self.assertNotIn("wl areas", help_text)
        self.assertNotIn("--area", help_text)

    def test_parent_set_and_clear(self):
        _, ev, _ = run_command(self.log.state, "topic-parent app placeframe", "w@m", set())
        self.assertEqual(ev, {"op": "topic_parent", "by": "w@m", "topic": "app", "parent": "placeframe"})
        self.assertIn("topic_parent", OPS)
        self.assertIn("app is below placeframe", summary(ev))
        ok, text = self.log.post(1, ev)
        self.assertTrue(ok, text)
        self.assertEqual(self.log.state.topic_parents, {"app": "placeframe"})
        self.assertEqual(self.log.state.topic_path("app"), "placeframe/app")
        self.assertIn("[placeframe/app] app work", run_command(self.log.state, "list", "", set())[0])
        self.assertIn("topic: placeframe/app", run_command(self.log.state, "show 2", "", set())[0])
        self.assertEqual(self.log.state.subtopics("placeframe"), ["app"])
        ok, text = self.log.wl(2, "w@m", "topic-parent app -")
        self.assertTrue(ok, text)
        self.assertEqual(self.log.state.topic_parents, {})
        self.assertEqual(self.log.state.topic_path("app"), "app")
        self.assertIn("is a top topic", summary(run_command(self.log.state, "topic-parent app -", "w@m", set())[1]))

    def test_cycle_is_refused(self):
        self.assertTrue(self.log.wl(1, "w@m", "topic-parent app placeframe")[0])
        self.assertTrue(self.log.wl(1, "w@m", "topic-parent ui app")[0])
        self.assertEqual(self.log.state.topic_path("ui"), "placeframe/app/ui")
        ok, text = self.log.wl(2, "w@m", "topic-parent placeframe ui")
        self.assertFalse(ok)
        self.assertIn("loop", text)
        ok, text = self.log.wl(2, "w@m", "topic-parent app app")
        self.assertFalse(ok)
        self.assertNotIn("placeframe", self.log.state.topic_parents)
        self.assertEqual(self.log.state.topic_parents["app"], "placeframe")

    def test_descendants_match_and_wl_next(self):
        from harness.worklog import Worker, topic_matches
        self.log.wl(1, "w@m", "topic-parent app placeframe")
        self.log.wl(1, "w@m", "topic-parent ui app")
        parents = self.log.state.topic_parents
        self.assertTrue(topic_matches("app", {"placeframe"}, parents))
        self.assertTrue(topic_matches("ui", {"placeframe"}, parents))  # any depth
        self.assertFalse(topic_matches("placeframe", {"app"}, parents))  # not upward
        self.assertFalse(topic_matches("maps", {"app"}, parents))
        self.assertFalse(topic_matches("app", {"placeframe"}))  # no hierarchy: no match
        self.log.state.workers["pf@m"] = Worker("pf@m", topics=["placeframe"])
        self.log.wl(2, "maker@m", "done 1 --force")
        self.assertIn("#2", run_command(self.log.state, "next", "pf@m", set())[0])
        self.assertIn("subtopics: placeframe/app", run_command(self.log.state, "topics", "pf@m", set())[0])
        self.log.state.workers["app@m"] = Worker("app@m")
        self.assertIn("#2", run_command(self.log.state, "next", "app@m", set())[0])
        self.log.wl(3, "app@m", "claim 2")
        self.assertIn("no open work item", run_command(self.log.state, "next", "app@m", set())[0])

    def test_topic_written_as_a_path(self):
        ok, _ = self.log.wl(1, "maker@m", 'add "path work" --topic placeframe/localizer')
        self.assertTrue(ok)
        task = self.log.state.tasks[5]
        self.assertEqual(task.topic, "localizer")
        self.assertEqual(self.log.state.topic_parents["localizer"], "placeframe")
        # A topic that has a parent keeps it.
        self.log.wl(2, "w@m", "topic-parent maps placeframe")
        self.log.wl(3, "maker@m", 'add "other" --topic harness/maps')
        self.assertEqual(self.log.state.tasks[6].topic, "maps")
        self.assertEqual(self.log.state.topic_parents["maps"], "placeframe")
        # topic-set takes a path too.
        self.assertTrue(self.log.wl(4, "maker@m", "topic-set 4 placeframe/tools/harness")[0])
        self.assertEqual(self.log.state.tasks[4].topic, "harness")
        self.assertEqual(self.log.state.topic_path("harness"), "placeframe/tools/harness")
        # Topic details of a path go to the topic itself.
        self.assertTrue(self.log.wl(5, "w@m", "topic placeframe/app --note hello")[0])
        self.assertIn("app", self.log.state.topics)

    def test_new_wire_names_are_taken_too(self):
        """Events with the new op and field names ("topic", "topic_set", "topics") apply."""
        ok, _ = self.log.post(1, {"op": "register", "by": "n@m", "topics": ["maps"]})
        self.assertTrue(ok)
        self.assertEqual(self.log.state.workers["n@m"].topics, ["maps"])
        ok, _ = self.log.post(2, {"op": "add", "by": "n@m", "title": "new names", "topic": "maps"})
        self.assertTrue(ok)
        self.assertEqual(self.log.state.tasks[5].topic, "maps")
        ok, _ = self.log.post(3, {"op": "topic_set", "by": "n@m", "task": 5, "topic": "app"})
        self.assertTrue(ok)
        self.assertEqual(self.log.state.tasks[5].topic, "app")
        ok, text = self.log.post(4, {"op": "topic", "by": "n@m", "topic": "app", "note": "hi"})
        self.assertTrue(ok, text)
        self.assertEqual(self.log.state.topics["app"]["notes"][-1][2], "hi")
        self.assertIn("moved #5 to topic app",
                      summary({"op": "topic_set", "by": "n@m", "task": 5, "topic": "app"}))


class GoneWorkerTests(unittest.TestCase):
    def test_status_hides_gone_workers(self):
        from harness.worklog import GONE_AFTER
        log = Log()
        log.wl(0, "old@m", "register")
        log.wl(0, "busy@m/sub-1", 'add "x"')
        log.wl(0, "busy@m/sub-1", "claim 1")
        log.wl(0, "done@m/sub-2", "register")
        log.wl(GONE_AFTER - 3600, "new@m", "register")
        later = T0 + GONE_AFTER + 60
        text = run_command(log.state, "workers", "", set(), now=later)[0]
        self.assertIn("new@m", text)
        self.assertIn("busy@m/sub-1", text)  # holds a claim
        self.assertNotIn("old@m", text)
        self.assertNotIn("done@m/sub-2", text)
        self.assertIn("2 gone", text)
        self.assertIn("old@m", run_command(log.state, "workers --all", "", set(), now=later)[0])

    def test_workers_without_an_instance_on_this_machine_are_gone(self):
        log = Log()
        for w in ("pf@m", "pf@m/sub-1", "harness@m", "issues@m", "other@m2", "term"):
            log.wl(0, w, "register")
        text = run_command(log.state, "workers", "", set(), now=T0 + 60, live={"pf@m"}, machine="m")[0]
        self.assertIn("pf@m/sub-1", text)
        for gone in ("harness@m", "issues@m"):
            self.assertNotIn(gone, text)
        self.assertIn("other@m2", text)  # another machine's: its own bot knows
        self.assertIn("term", text)  # a terminal session, seen a minute ago
        later = run_command(log.state, "workers", "", set(), now=T0 + 2 * 86400, live={"pf@m"}, machine="m")[0]
        self.assertNotIn("term ", later)  # no bot runs it: gone after a day


class LeaseAndMessageTests(unittest.TestCase):
    def test_lease_exclusive_until_expiry(self):
        log = Log()
        self.assertTrue(log.wl(0, "a", 'lease gpu --ttl 600 --why "benchmark"')[0])
        self.assertFalse(log.wl(10, "b", "lease gpu")[0])
        self.assertTrue(log.wl(700, "b", "lease gpu")[0])

    def test_old_lease_event_is_normal_and_normal_does_not_preempt_normal(self):
        log = Log()
        self.assertTrue(log.post(0, {"op": "lease", "by": "a", "res": "phone", "ttl": 3600, "why": "old wl"})[0])
        self.assertEqual(log.state.leases["phone"].prio, 2)
        ok, text = log.wl(10, "b", "lease phone --preempt")
        self.assertFalse(ok)
        self.assertIn("--preempt needs a priority above the holder's (normal)", text)
        self.assertEqual(log.state.leases["phone"].expires, T0 + 3600)  # no yield: the lease is unchanged
        self.assertEqual(log.state.inbox("a", set()), [])

    def test_higher_priority_asks_the_holder_to_yield(self):
        log = Log()
        log.wl(0, "lat", 'lease phone --prio research --ttl 1200 --why "#959 latency"')
        ok, text = log.wl(60, "main", 'lease phone --prio user-test --why "#954 install"')
        self.assertFalse(ok)  # not leased yet: a script that runs `wl lease && install` must not go on
        self.assertIn("Yield requested", text)
        self.assertEqual(log.state.leases["phone"].expires, T0 + 60 + LEASE_YIELD_GRACE)
        mail = log.state.inbox("lat", set())
        self.assertEqual(len(mail), 1)
        self.assertIn("YIELD phone", mail[0].text)
        self.assertIn("restore the app network (Wi-Fi)", mail[0].text)
        code, out = self._check(log, 70, "phone")
        self.assertEqual(code, LEASE_CHECK_YIELD, out)
        self.assertEqual(self._check(log, 70, "phone", "lat")[0], LEASE_CHECK_YIELD)
        self.assertIn("YIELD requested by main", run_command(log.state, "status", "x", set(), now=T0 + 70)[0])
        # the holder may not renew while the request waits; a second request does not message it again
        ok, text = log.wl(80, "lat", "lease phone --prio research")
        self.assertFalse(ok)
        self.assertIn("no renewal", text)
        self.assertFalse(log.wl(90, "main", "lease phone --prio user-test")[0])
        self.assertEqual(len(log.state.inbox("lat", set())), 1)
        # the holder yields: the requester is told and takes it; nobody else can meanwhile
        self.assertTrue(log.wl(100, "lat", "unlease phone")[0])
        self.assertIn("phone is free", log.state.inbox("main", set())[-1].text)
        self.assertEqual(self._check(log, 101, "phone")[0], 0)
        ok, text = log.wl(110, "other", "lease phone")
        self.assertFalse(ok)
        self.assertIn("kept for main", text)
        self.assertTrue(log.wl(120, "main", 'lease phone --prio user-test --why "#954 install"')[0])
        self.assertEqual(log.state.lease_waits, {})
        self.assertEqual(self._check(log, 130, "phone", "lat")[0], LEASE_CHECK_LOST)
        self.assertEqual(self._check(log, 130, "phone", "main")[0], 0)

    def test_yield_request_ends_the_lease_after_the_grace(self):
        log = Log()
        log.wl(0, "lat", "lease phone --prio research")
        ok, _ = log.wl(10, "main", 'yield phone --why "user test"')  # = lease --prio user-test --preempt
        self.assertFalse(ok)
        end = 10 + LEASE_YIELD_GRACE
        self.assertFalse(log.wl(end - 1, "main", "lease phone --prio user-test")[0])
        self.assertEqual(self._check(log, end + 1, "phone", "lat")[0], LEASE_CHECK_LOST)
        self.assertFalse(log.wl(end + 5, "lat", "lease phone --prio research")[0])  # kept for main
        self.assertFalse(log.wl(end + 5, "other", "lease phone --prio user-test")[0])  # equal: no jump
        self.assertTrue(log.wl(end + 10, "main", "lease phone --prio user-test")[0])

    def test_reservation_runs_out(self):
        log = Log()
        log.wl(0, "lat", "lease phone --prio research")
        log.wl(10, "main", "lease phone --prio user-test")
        self.assertTrue(log.wl(10 + LEASE_YIELD_GRACE + LEASE_RESERVE + 1, "other", "lease phone")[0])

    def test_research_lease_is_short_and_renewal_keeps_its_priority(self):
        log = Log()
        ok, text = log.wl(0, "lat", "lease phone --prio research --ttl 7200")
        self.assertTrue(ok)
        self.assertIn("at most 20 min", text)
        self.assertEqual(log.state.leases["phone"].expires, T0 + LEASE_RESEARCH_MAX)
        self.assertTrue(log.wl(600, "lat", "lease phone --ttl 7200")[0])  # a renewal with no --prio
        self.assertEqual(log.state.leases["phone"].prio, 1)
        self.assertEqual(log.state.leases["phone"].expires, T0 + 600 + LEASE_RESEARCH_MAX)
        self.assertFalse(log.wl(700, "x", "lease phone --prio research")[0])  # equal priority waits

    def test_bad_priority_and_summary(self):
        with self.assertRaises(CommandError):
            run_command(Worklog(), "lease phone --prio urgent", "a", set())
        _, ev, _ = run_command(Worklog(), "lease phone --prio measurement", "a", set())
        self.assertEqual(ev["prio"], "research")
        _, ev, _ = run_command(Worklog(), "lease gpu", "a", set())
        self.assertNotIn("prio", ev)  # the old event shape
        _, ev, _ = run_command(Worklog(), 'yield phone --why "x"', "a", set())
        self.assertEqual((ev["prio"], ev["preempt"]), ("user-test", True))
        self.assertIn("asks to preempt phone", summary(ev))
        self.assertFalse(Log().post(0, {"op": "lease", "by": "a", "res": "phone", "prio": "urgent"})[0])

    def test_lease_check_without_a_lease(self):
        log = Log()
        self.assertEqual(self._check(log, 0, "phone"), (0, "phone is free"))
        self.assertEqual(self._check(log, 0, "phone", "a")[0], LEASE_CHECK_LOST)

    @staticmethod
    def _check(log, at, res, who=None):
        argv = f"lease-check {res}" + (f" --as {who}" if who else "")
        text, ev, _ = run_command(log.state, argv, "", set(), now=T0 + at)
        assert ev is None
        return text.code, str(text)

    def test_messages_and_inbox(self):
        log = Log()
        log.wl(0, "b", "register")
        self.assertTrue(log.wl(1, "a", 'send b "rebase done" --task 3')[0])
        self.assertFalse(log.wl(1, "a", 'send nobody "hi"')[0])
        log.wl(2, "a", 'send all "GPU free"')
        text, _, read = run_command(log.state, "inbox", "b", set())
        self.assertIn("a re #3: rebase done", text)
        self.assertIn("GPU free", text)
        self.assertEqual(len(read), 2)
        self.assertEqual(run_command(log.state, "inbox", "b", set(read))[0], "(no unread messages)")
        self.assertEqual(run_command(log.state, "inbox", "a", set())[0], "(no unread messages)")


class OwnerOnAddTests(unittest.TestCase):
    """#1213: `wl add --owner X` by another agent claims for X only when X holds no claim."""

    def setUp(self):
        self.log = Log()

    def test_add_for_a_free_agent_claims_for_it(self):
        ok, text = self.log.wl(0, "issues", 'add "report 1" --owner w3')
        self.assertTrue(ok, text)
        self.assertEqual((self.log.state.tasks[1].status, self.log.state.tasks[1].owner), ("claimed", "w3"))

    def test_add_for_a_busy_agent_leaves_the_item_open(self):
        self.log.wl(0, "w3", 'add "stuck merge job"')
        self.log.wl(1, "w3", "claim 1")
        for i in range(3):
            ok, text = self.log.wl(2 + i, "issues", f'add "report {i}" --desc "from the app" --owner w3')
            self.assertTrue(ok, text)
            self.assertTrue(text.startswith(f"added #{2 + i} "), text)  # issues.py takes the first #N
            self.assertIn("not claimed for w3", text)
        self.assertEqual([t.num for t in self.log.state.owned_by("w3")], [1])
        task = self.log.state.tasks[2]
        self.assertEqual((task.status, task.owner), ("open", ""))
        self.assertTrue(task.desc.startswith("from the app\n\nFor w3."), task.desc)
        self.assertIn("it held #1", task.desc)
        self.assertTrue(self.log.wl(10, "w3", "claim 2")[0])

    def test_own_owner_still_claims(self):
        self.log.wl(0, "a", 'add "x"')
        self.log.wl(1, "a", "claim 1")
        self.log.wl(2, "a", 'add "y" --owner a')
        self.assertEqual(self.log.state.tasks[2].owner, "a")


class OrderTests(unittest.TestCase):
    def test_same_events_same_state_and_earlier_claim_wins(self):
        events = [(sid(T0, 1), {"op": "add", "by": "a", "title": "x"}),
                  (sid(T0 + 1, 2), {"op": "claim", "by": "b", "task": 1}),
                  (sid(T0 + 1, 3), {"op": "claim", "by": "c", "task": 1})]
        for order in (events, list(reversed(events))):
            state = Worklog()
            for eid, ev in sorted(order):  # the service always applies in id order
                state.apply(eid, ev)
            self.assertEqual(state.tasks[1].owner, "b")
            self.assertFalse(state.results[events[2][0]][0])

    def test_event_time_round_trip(self):
        self.assertAlmostEqual(event_time(sid(T0 + 12.5)), T0 + 12.5, places=3)


class EncodingTests(unittest.TestCase):
    def test_round_trip_with_awkward_text(self):
        ev = {"op": "note", "by": "a", "task": 1, "text": "uses `code`, *stars*, ünïcode\nand a newline"}
        content = encode(ev, summary(ev))
        self.assertLessEqual(len(content), 2000)
        self.assertEqual(decode(content), ev)
        self.assertNotIn("\n", content.split("\n")[0][:-1] if False else "")

    def test_non_events_are_ignored(self):
        self.assertIsNone(decode("just a human message"))
        self.assertIsNone(decode("-# wl `not json`"))


class LongMessageTests(unittest.TestCase):
    """A message longer than one Discord message goes out as parts and one "long" event."""

    TEXT = "".join(f"line {i}: `code` \"quoted\" ünïcode 🧩\n" for i in range(250))  # about 10,000

    def setUp(self):
        self.log = Log()
        self.log.wl(0, "a", 'register --desc "x"')
        self.log.wl(0, "b", 'register --desc "y"')
        self.log.wl(0, "a", 'add "Debug the thing"')

    def wire(self, ev):
        """The Discord messages for ev, decoded again as every bot reads them."""
        out = []
        for part, line in split_event(ev):
            content = encode(part, line)
            self.assertLessEqual(len(content.encode("utf-16-le")) // 2, 2000)
            out.append(decode(content))
        return out

    def test_short_message_is_one_unchanged_event(self):
        ev = {"op": "send", "by": "a", "to": "b", "text": "hi", "task": 1}
        self.assertEqual(split_event(ev), [(ev, summary(ev))])

    def test_long_send_is_joined_exactly(self):
        self.assertLessEqual(len(self.TEXT), TEXT_MAX)
        events = self.wire({"op": "send", "by": "a", "to": "b", "text": self.TEXT, "task": 1})
        self.assertGreater(len(events), 2)
        self.assertEqual({e["op"] for e in events[:-1]}, {"part"})
        self.assertEqual(events[-1]["op"], "long")
        self.assertNotIn("text", events[-1])
        for i, ev in enumerate(events):
            ok, _ = self.log.post(1 + i, ev)
            self.assertTrue(ok)
            if i < len(events) - 1:
                self.assertEqual(self.log.state.messages, [])  # nothing until the last part
        (m,) = self.log.state.messages
        self.assertEqual((m.sender, m.to, m.task, m.text), ("a", "b", 1, self.TEXT.strip()))
        self.assertNotIn("part", " ".join(what for _, _, what in self.log.state.history))

    def test_long_note_and_topic_note(self):
        for ev in self.wire({"op": "note", "by": "a", "task": 1, "text": self.TEXT}):
            self.log.post(1, ev)
        for ev in self.wire({"op": "area", "by": "a", "area": "x", "note": "n" * 5000}):  # old wire names
            self.log.post(2, ev)
        self.assertEqual(self.log.state.tasks[1].notes[-1][2], self.TEXT)
        self.assertEqual(self.log.state.topics["x"]["notes"][-1][2], "n" * 4000)  # the topic note cut

    def test_missing_part_refuses_the_message_and_replay_continues(self):
        events = self.wire({"op": "send", "by": "a", "to": "b", "text": self.TEXT})
        del events[1]  # a lost Discord message
        results = [self.log.post(1, ev) for ev in events]
        self.assertFalse(results[-1][0])
        self.assertIn("incomplete", results[-1][1])
        self.assertEqual(self.log.state.messages, [])
        self.assertTrue(self.log.wl(2, "a", 'send b "still works"')[0])

    def test_parts_of_another_sender_or_group_do_not_count(self):
        events = self.wire({"op": "send", "by": "a", "to": "b", "text": self.TEXT})
        for ev in events[:-1]:
            self.log.post(1, dict(ev, by="b"))
        self.assertFalse(self.log.post(2, events[-1])[0])
        self.assertFalse(self.log.post(3, {"op": "long", "of": "add", "by": "a", "group": "g", "n": 1})[0])

    def test_old_bot_refuses_both_ops_without_side_effects(self):
        old = Worklog()
        events = self.wire({"op": "send", "by": "c", "to": "b", "text": self.TEXT})
        old_ops = OPS - {"part", "long"}  # the ops an old bot knows
        for i, ev in enumerate(events):
            with unittest.mock.patch("harness.worklog.OPS", old_ops):
                ok, text = old.apply(sid(T0 + i, i), ev)
            self.assertFalse(ok)
            self.assertIn("unknown event", text)
        self.assertEqual((old.messages, old.history, old.workers), ([], [], {}))

    def test_reply_with_symbols_is_split_and_joined(self):
        text = "\n".join(f"{i}: µ=3° × 2 ± 0.1 ≤ 5 → |a| < b > c, axes (-x, z, y) \"q\" `c`"
                         for i in range(45))
        self.assertGreater(len(text), 2700)
        events = self.wire({"op": "send", "by": "a", "to": "b", "text": text, "task": 1})
        self.assertGreater(len(events), 1)
        for ev in events:
            self.log.post(1, ev)
        self.assertEqual(self.log.state.messages[-1].text, text)

    def test_long_add_and_drop_keep_their_op_for_old_bots(self):
        desc, reason = "d" * 4000 + "🧩" * 500, "r" * 3000
        add = self.wire({"op": "add", "by": "a", "title": "Long", "desc": desc})
        drop = self.wire({"op": "drop", "by": "a", "task": 2, "text": reason})
        self.assertEqual((add[-1]["op"], drop[-1]["op"]), ("add", "drop"))
        old = Worklog()
        old.apply(sid(T0, 1), {"op": "add", "by": "a", "title": "Debug the thing"})
        old_ops = OPS - {"part", "long"}
        for i, ev in enumerate(add + drop):
            self.log.post(1 + i, ev)
            with unittest.mock.patch("harness.worklog.OPS", old_ops), \
                    unittest.mock.patch("harness.worklog.INLINE_FIELDS", {}):  # old code joins nothing
                old.apply(sid(T0 + 1 + i, 100 + i), ev)
        task = self.log.state.tasks[2]
        self.assertEqual((task.desc, task.status), (desc, "dropped"))
        self.assertEqual(task.notes[-1][2], "[dropped] " + reason)
        # An old bot has the same work items and states, with the start of the text.
        self.assertEqual((old.tasks[2].title, old.tasks[2].status), ("Long", "dropped"))
        self.assertTrue(desc.startswith(old.tasks[2].desc[:-1]))

    def test_add_with_a_description_of_the_limit_round_trips(self):
        desc = "".join(f"step {i}: `x` \"q\" ü 🧩\n" for i in range(TEXT_MAX))[:TEXT_MAX]
        _, ev, _ = run_command(self.log.state, ["add", "Plan", "--desc", desc], "a", set())
        self.assertEqual(len(ev["desc"]), TEXT_MAX)
        events = self.wire(ev)
        self.assertEqual(events[-1]["op"], "add")
        for i, part in enumerate(events):
            self.assertTrue(self.log.post(1 + i, part)[0])
        self.assertEqual(self.log.state.tasks[2].desc, desc)
        with self.assertRaises(CommandError):
            run_command(self.log.state, ["add", "Plan", "--desc", "d" * (TEXT_MAX + 1)], "a", set())

    def test_inline_event_with_a_missing_part_is_applied_and_says_so(self):
        events = self.wire({"op": "add", "by": "a", "title": "Long", "desc": "d" * 5000})
        del events[0]
        for ev in events:
            self.log.post(1, ev)
        self.assertIn("[incomplete: 3 of 4 parts arrived]", self.log.state.tasks[2].desc)

    def test_summary_with_wide_characters_fits_discord(self):
        ev = {"op": "send", "by": "a", "to": "b", "text": "🧩" * 650}
        content = encode(ev, summary(ev))
        self.assertLessEqual(len(content.encode("utf-16-le")) // 2, 2000)
        self.assertEqual(decode(content), ev)

    def test_wl_send_refuses_more_than_the_limit(self):
        with self.assertRaises(CommandError):
            run_command(self.log.state, ["send", "b", "x" * (TEXT_MAX + 1)], "a", set())
        _, ev, _ = run_command(self.log.state, ["send", "b", "x" * TEXT_MAX], "a", set())
        self.assertEqual(len(ev["text"]), TEXT_MAX)


class CommandTests(unittest.TestCase):
    def test_reads_need_no_name_writes_do(self):
        state = Worklog()
        self.assertIn("Agents and subagents", run_command(state, "status", "", set())[0])
        with self.assertRaises(CommandError):
            run_command(state, 'add "x"', "", set())

    def test_as_overrides_the_worker(self):
        _, ev, _ = run_command(Worklog(), 'add "x" --as a/sub-1', "a", set())
        self.assertEqual(ev["by"], "a/sub-1")

    def test_bad_arguments_raise_instead_of_exiting(self):
        with self.assertRaises(CommandError):
            run_command(Worklog(), "claim notanumber", "a", set())



class BusyStatusTests(unittest.TestCase):
    def test_ready_work_waiting_on_an_active_turn_is_visible(self):
        log = Log()
        log.wl(0, "a@m", 'register --desc "kimi in /x"')
        log.wl(1, "a@m", 'add "Finish the feature" --topic x')
        activity = "turn running 40m, last output 35m ago, 240 tools"
        text = run_command(log.state, "status", "", set(), now=T0 + 60,
                           busy={"a@m": activity})[0]
        self.assertIn(activity, text)
        self.assertIn("Ready work items waiting on active turns:", text)
        self.assertIn("a@m: " + activity + "; ready: #1", text)


if __name__ == "__main__":
    unittest.main()


class AgentStallRuleTests(unittest.TestCase):
    """Agent-stall fix (12-07): progress, not check-ins, keeps a claim; a subagent closes its parent's claim."""

    def setUp(self):
        self.log = Log()
        self.log.wl(0, "main@m", 'add "Phone UI" --topic app')

    def test_subagent_closes_its_parents_claim(self):
        self.log.wl(1, "main@m", "claim 1")
        ok, text = self.log.wl(2, "main@m/sub-ui", 'done 1 "shipped"')
        self.assertTrue(ok, text)
        self.assertEqual(self.log.state.tasks[1].status, "done")

    def test_parent_closes_its_subagents_claim_and_sub_checks_in(self):
        self.log.wl(1, "main@m/sub-ui", "claim 1")
        ok, text = self.log.wl(2, "main@m", 'checkin 1 "builds the app"')
        self.assertTrue(ok, text)
        self.assertEqual(self.log.state.tasks[1].owner, "main@m/sub-ui")
        ok, text = self.log.wl(3, "main@m", "release 1")
        self.assertTrue(ok, text)
        self.assertEqual(self.log.state.tasks[1].status, "open")

    def test_another_agent_is_still_refused(self):
        self.log.wl(1, "main@m", "claim 1")
        ok, text = self.log.wl(2, "worker-3@m/sub-1", 'done 1 "x"')
        self.assertFalse(ok)
        self.assertIn("is held by main@m", text)

    def test_an_old_event_without_family_replays_with_the_old_rule(self):
        self.log.wl(1, "main@m", "claim 1")
        ok, _ = self.log.post(2, {"op": "done", "by": "main@m/sub-ui", "task": 1, "text": "x"})
        self.assertFalse(ok)
        self.assertEqual(self.log.state.tasks[1].status, "claimed")

    def test_no_progress_kinds(self):
        from harness.worklog import HEARTBEAT_TEXT, no_progress
        self.log.wl(100, "w@m", "claim 1")
        t = self.log.state.tasks[1]
        self.assertEqual(no_progress(t, T0 + 160), (60, ""))
        self.log.post(200, {"op": "checkin", "by": "w@m", "task": 1, "text": HEARTBEAT_TEXT})
        self.assertEqual(no_progress(t, T0 + 300), (200, "heartbeat"))
        self.log.wl(400, "w@m", 'checkin 1 "waits for harness update to start"')
        self.log.wl(500, "w@m", 'checkin 1 "starts after harness update"')
        self.assertEqual(no_progress(t, T0 + 600), (500, "waits"))
        self.log.wl(700, "w@m", 'checkin 1 "builds the capture screen"')
        self.assertEqual(no_progress(t, T0 + 800), (100, ""))
        self.log.wl(900, "w@m", 'checkin 1 "builds the capture screen"')  # the same text again
        self.assertEqual(no_progress(t, T0 + 1000), (300, "waits"))
        self.log.wl(1100, "w@m/sub-1", 'note 1 "commit abc123: progress bars"')
        self.assertEqual(no_progress(t, T0 + 1200), (100, ""))
        self.log.wl(1300, "other@m", 'note 1 "a note from another agent"')
        self.assertEqual(no_progress(t, T0 + 1400), (300, ""))


class CanonTests(unittest.TestCase):
    """#1340: the canon makes every machine number work items the same (skipped events, renumbered bots)."""

    def setUp(self):
        from harness.worklog import Canon
        # Bot 7 lacked no event; it had add 2 (skipped here), so its items 3.. are this numbering + 1.
        self.canon = Canon(version=1, skip=frozenset({sid(T0 + 2)}),
                           renumber={7: [(2, 2, 1), (3, 1000000, -1)]}, machines={"m7": 7})

    def replay(self, events):
        s = Worklog(canon=self.canon)
        for i, ev in sorted(events.items()):
            s.apply(i, ev)
        return s

    def test_skip_and_renumber(self):
        adds = {sid(T0 + k): {"op": "add", "by": "a@m1", "title": f"t{k}", "via": 1} for k in (1, 2, 3, 4)}
        s = self.replay({**adds,
                         sid(T0 + 10): {"op": "claim", "by": "b@m7", "task": 4, "via": 7},  # its #4 = #3 here
                         sid(T0 + 11): {"op": "depends", "by": "b@m7", "task": 4, "after": [3], "via": 7},
                         sid(T0 + 12): {"op": "claim", "by": "c@m7", "task": 2, "via": 7, "canon": 1}})  # new code: as is
        self.assertEqual({n: t.title for n, t in s.tasks.items()}, {1: "t1", 2: "t3", 3: "t4"})
        self.assertEqual(s.tasks[3].owner, "b@m7")
        self.assertEqual(s.tasks[3].after, [2])
        self.assertEqual(s.tasks[2].owner, "c@m7")
        self.assertFalse(s.results[sid(T0 + 2)][0])

    def test_harness_release_of_another_machines_claim_keeps_its_number(self):
        adds = {sid(T0 + k): {"op": "add", "by": "a@m1", "title": f"t{k}", "via": 1} for k in (1, 3, 4)}
        claims = {sid(T0 + 5): {"op": "claim", "by": "a@m1/sub-3", "task": 3, "via": 1},
                  sid(T0 + 6): {"op": "claim", "by": "b@m7", "task": 3, "via": 7}}  # its #3 = #2 here
        rel = {sid(T0 + 20): {"op": "release", "by": "harness@m7", "task": 3, "harness": True, "via": 7,
                              "text": "no check-in from a@m1/sub-3 for 30 min"},
               sid(T0 + 21): {"op": "release", "by": "harness@m7", "task": 3, "harness": True, "via": 7,
                              "text": "no check-in from b@m7 for 30 min"}}
        s = self.replay({**adds, **claims, **rel})
        self.assertEqual(s.tasks[3].status, "open")  # m1's claim, released by number 3
        self.assertEqual(s.tasks[2].status, "open")  # m7's own claim on its #3 = #2

    def test_the_committed_canon_loads(self):
        from harness.worklog import CANON
        self.assertGreaterEqual(CANON.version, 1)
        self.assertEqual(len(CANON.skip), 5)
        self.assertEqual(CANON.num(1569835509990035546, 1343), 1341)
        self.assertEqual(CANON.num(1498562825805889536, 1029), 1026)
        self.assertEqual(CANON.num(1564122420506525766, 1029), 1029)
