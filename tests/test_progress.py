"""harness/progress.py: the one definition of claim progress (#2328)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from harness import progress
from harness.progress import LinkSpan, claim_progress, item_refs, job_active, job_time, linked_at, worktree_item
from harness.wlcoord import snapshot
from harness.worklog import Worklog, run_command

A = "a@m/sub-1"
T0 = 1_798_300_000.0


def eid(t: float, seq: int) -> int:
    return ((int(t * 1000) - 1420070400000) << 22) | seq


class ItemRefTests(unittest.TestCase):
    def test_forms(self):
        self.assertEqual(item_refs("Rentals: rolling cap (work item 2302)"), {2302})
        self.assertEqual(item_refs("fix (#2313): x; Work items 77; work item #88"), {2313, 77, 88})
        self.assertEqual(item_refs("blocked until #5 is done"), {5})
        self.assertEqual(item_refs("network item 55, item 66, #7b, x#123456"), set())
        self.assertEqual(item_refs(""), set())
        self.assertEqual(progress.item_ref_list("#3 then #4, #3"), [3, 4, 3])

    def test_coordinator_uses_the_same_pattern(self):
        self.assertIs(snapshot.item_refs, progress.item_refs)

    def test_worktree_names(self):
        self.assertEqual(worktree_item("discord_agent-wt-2328"), 2328)
        self.assertEqual(worktree_item("pf-wt-sub-1117"), 1117)
        self.assertEqual(worktree_item("placeframe-nav-wt-2300-server"), 2300)
        self.assertEqual(worktree_item("placeframe-nav-wt-2300b"), 2300)
        self.assertIsNone(worktree_item("placeframe-nav"))


class ActiveJobTests(unittest.TestCase):
    def rec(self, **kw):
        return {"task": 1, "kind": "unit", "target": "u", "changed": T0, **kw}

    def test_active_rule(self):
        self.assertTrue(job_active(self.rec()))
        self.assertTrue(job_active(self.rec(stalled=True)))  # a quiet unit (deploy lock queue, #2313) is active
        self.assertFalse(job_active(self.rec(ended=True)))
        self.assertFalse(job_active(self.rec(missing=True)))
        self.assertTrue(job_active(self.rec(kind="watch")))
        self.assertFalse(job_active(self.rec(kind="watch", stalled=True)))  # a watch has no end state

    def test_times(self):
        now = T0 + 3600
        self.assertEqual(job_time(self.rec(), now), now)
        self.assertEqual(job_time(self.rec(stalled=True), now), now)
        self.assertEqual(job_time(self.rec(ended=True), now), T0)
        self.assertEqual(job_time(self.rec(kind="watch", stalled=True), now), T0)
        self.assertEqual(job_time(self.rec(missing=True), now), 0.0)
        self.assertEqual(job_time(self.rec(), 0.0), T0)  # an old poll: the change time only

    def test_claim_progress_per_item(self):
        now = T0 + 600
        jobs = {"a": self.rec(task=1, ended=True, changed=T0 + 10), "b": self.rec(task=1, changed=T0),
                "c": self.rec(task=2, missing=True), "d": self.rec(task=3, ended=True, changed=T0 + 5)}
        self.assertEqual(claim_progress(jobs, now), {1: now, 3: T0 + 5})

    def test_load_fresh_and_old_poll(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "linkjobs.json"
            path.write_text(json.dumps({"t": T0, "jobs": {"k": self.rec(changed=T0 - 100)}}))
            self.assertEqual(progress.load_job_progress(str(path), T0 + 60), {1: T0 + 60})
            self.assertEqual(progress.load_job_progress(str(path), T0 + progress.JOBS_FRESH + 1), {1: T0 - 100})
            self.assertEqual(snapshot.linked_job_changes(str(path), T0 + 60), {1: T0 + 60})
            self.assertEqual(progress.load_job_progress(str(Path(d) / "none.json"), T0), {})


class LinkHistoryTests(unittest.TestCase):
    def setUp(self):
        self.wl = Worklog()
        self.seq = 0
        self.at(T0, {"op": "add", "by": A, "title": "Build"})
        self.at(T0, {"op": "add", "by": A, "title": "Other"})
        self.at(T0 + 1, {"op": "claim", "by": A, "task": 1, "text": "go"})

    def at(self, t, ev):
        self.seq += 1
        ok, text = self.wl.apply(eid(t, self.seq), ev)
        self.assertTrue(ok, text)

    def link(self, t, num, target, **kw):
        self.at(t, {"op": "link", "by": A, "task": num, "kind": "unit", "target": target, "machine": "m", **kw})

    def test_spans_off_done_reopen(self):
        self.link(T0 + 10, 1, "pf-a.service")
        self.link(T0 + 20, 1, "pf-b")
        self.link(T0 + 30, 1, "pf-a.service")  # the same link again: one span
        self.link(T0 + 40, 1, "pf-b", off=True)
        self.at(T0 + 100, {"op": "done", "by": A, "task": 1, "text": "ok"})
        spans = [(s.target, s.start, s.end) for s in self.wl.link_history]
        self.assertEqual(spans, [("pf-a.service", T0 + 10, T0 + 100), ("pf-b", T0 + 20, T0 + 40)])
        # A done item keeps its spans; "was pf-a linked to #1 at T" works after the link is gone.
        self.assertEqual(linked_at(self.wl.link_history, "pf-a", T0 + 50), [1])
        self.assertEqual(linked_at(self.wl.link_history, "pf-a.scope", T0 + 50, task=1), [1])
        self.assertEqual(linked_at(self.wl.link_history, "pf-a", T0 + 150), [])
        self.assertEqual(linked_at(self.wl.link_history, "pf-a", T0 + 150, margin=60), [1])
        self.assertEqual(linked_at(self.wl.link_history, "pf-b", T0 + 50), [])
        self.assertEqual(linked_at(self.wl.link_history, "pf-a", T0 + 50, machine="other"), [])
        self.assertEqual(linked_at(self.wl.link_history, "pf-a", T0 + 50, machine="m.local"), [1])
        # A reopen starts a new span for the links the item still has.
        self.at(T0 + 200, {"op": "reopen", "by": A, "task": 1})
        last = self.wl.link_history[-1]
        self.assertEqual((last.target, last.start, last.end), ("pf-a.service", T0 + 200, None))
        self.at(T0 + 300, {"op": "drop", "by": A, "task": 1, "text": "no"})
        self.assertEqual(last.end, T0 + 300)

    def test_release_keeps_the_link(self):
        self.link(T0 + 10, 1, "pf-a")
        self.at(T0 + 20, {"op": "release", "by": A, "task": 1, "text": "later"})
        self.assertIsNone(self.wl.link_history[0].end)

    def test_off_all(self):
        self.link(T0 + 10, 1, "pf-a")
        self.link(T0 + 11, 2, "pf-a")
        self.at(T0 + 20, {"op": "link", "by": A, "task": 1, "off": True})
        self.assertEqual([(s.task, s.end) for s in self.wl.link_history], [(1, T0 + 20), (2, None)])
        self.assertEqual(linked_at(self.wl.link_history, "pf-a", T0 + 30), [2])
        self.assertEqual(linked_at(self.wl.link_history, "pf-a", T0 + 15), [1, 2])

    def test_wl_links_command(self):
        self.link(T0 + 10, 1, "pf-a")
        self.at(T0 + 20, {"op": "link", "by": A, "task": 2, "kind": "watch", "target": "/tmp/x.log"})
        self.at(T0 + 100, {"op": "done", "by": A, "task": 1, "text": "ok"})
        out = json.loads(run_command(self.wl, "links --kind unit --json", A, set(), now=T0 + 3600)[0])
        self.assertEqual(out, [{"task": 1, "kind": "unit", "target": "pf-a", "machine": "m", "by": A,
                                "start": T0 + 10, "end": T0 + 100}])
        self.assertEqual(LinkSpan.from_dict(out[0]).covers(T0 + 50), True)
        text = run_command(self.wl, "links", A, set(), now=T0 + 3600)[0]
        self.assertIn("#1 unit pf-a on m", text)
        self.assertIn("#2 watch /tmp/x.log", text)
        # --hours: a span that ended before the window is not listed.
        self.assertEqual(json.loads(run_command(self.wl, "links --kind unit --hours 0.01 --json", A, set(),
                                                now=T0 + 3600)[0]), [])
        self.assertEqual(len(json.loads(run_command(self.wl, "links --item 2 --json", A, set(),
                                                    now=T0 + 3600)[0])), 1)


if __name__ == "__main__":
    unittest.main()
