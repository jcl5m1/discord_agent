"""Idle checker: sampling, analysis findings, repeat limit, early offer.

    .venv/bin/python -m unittest tests.test_idlewatch
"""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from harness import idlewatch as iw
from harness.worklog import Worklog

EPOCH_MS = 1420070400000
T0 = 1_800_000_000.0


def sid(seconds: float, seq: int) -> int:
    return (int(seconds * 1000) - EPOCH_MS) << 22 | seq


class Log:
    def __init__(self):
        self.state = Worklog()
        self.seq = 0

    def post(self, at: float, ev: dict):
        self.seq += 1
        ok, text = self.state.apply(sid(T0 + at, self.seq), ev)
        assert ok, text


def agent(w, s="idle", ready=0, block="", claims=(), first=None, idle=900):
    return {"w": w, "s": s, "idle": idle, "ready": ready, "first": first or list(range(1, ready + 1))[:5],
            "claims": list(claims), "block": block, "gap": 0}


def samp(t, agents=(), ready=0, topics=(), claims=(), todo=0, todo_age=0):
    return {"t": int(T0 + 60 * t), "agents": list(agents), "topics": list(topics), "claims": list(claims),
            "wl": {"open": ready, "ready": ready, "claimed": len(claims), "blocked": todo, "todo": todo,
                   "todo_oldest": 9 if todo else None, "todo_age": todo_age, "stale": 0}}


def window(make, n=30):
    return [make(i) for i in range(n)]


class SampleTest(unittest.TestCase):
    def setUp(self):
        log = Log()
        log.post(0, {"op": "register", "by": "alice@m1", "bot": 7, "channel": 1, "machine": "m1",
                     "desc": "agent in /src/proj"})
        log.post(1, {"op": "register", "by": "bob@m2", "bot": 8, "channel": 2, "machine": "m2", "areas": ["web"]})
        log.post(2, {"op": "add", "by": "alice@m1", "title": "a", "area": "proj"})  # 1: ready, alice's
        log.post(3, {"op": "add", "by": "alice@m1", "title": "b", "area": "lonely"})  # 2: ready, nobody's
        log.post(4, {"op": "add", "by": "alice@m1", "title": "c", "area": "web"})  # 3: claimed by bob's sub
        log.post(5, {"op": "claim", "by": "bob@m2/sub-1", "task": 3})
        log.post(6, {"op": "add", "by": "alice@m1", "title": "d", "area": "proj"})  # 4: blocked on the user
        log.post(7, {"op": "block", "by": "alice@m1", "task": 4, "text": "needs the user's login"})
        log.post(8, {"op": "add", "by": "alice@m1", "title": "e", "area": "proj", "after": [2]})  # 5: waits on 2
        log.post(9, {"op": "claim", "by": "alice@m1/sub-2", "task": 5})
        self.state = log.state
        self.svc = NS(state=self.state, machine="m1", _offered={}, _offers={}, live_workers=lambda: None)

    def test_shape(self):
        now = T0 + 3600
        s = iw.sample(self.svc, [{"worker": "alice@m1", "state": "idle", "idle": 1200.0}], now)
        self.assertEqual(s["t"], int(now))
        self.assertEqual(s["wl"], {"open": 2, "ready": 2, "claimed": 2, "blocked": 1, "todo": 1,
                                   "todo_oldest": 4, "todo_age": 3593, "stale": 2})
        a = s["agents"][0]
        self.assertEqual((a["w"], a["s"], a["idle"], a["ready"], a["first"], a["claims"], a["block"]),
                         ("alice@m1", "idle", 1200, 1, [1], [], ""))
        topics = {t["topic"]: t for t in s["topics"]}
        self.assertEqual(topics["lonely"]["agents"], 0)
        self.assertEqual(topics["proj"]["agents"], 1)
        claims = {c["n"]: c for c in s["claims"]}
        self.assertEqual(claims[5]["parent"], "idle")  # alice's subagent: alice has no turn
        self.assertNotIn("parent", claims[3])  # bob runs on another machine
        self.assertTrue(claims[3]["lapsed"])
        json.dumps(s)  # one JSON line

    def test_block_reasons(self):
        now = T0 + 3600
        self.svc._offered["alice@m1"] = now - 60
        s = iw.sample(self.svc, [{"worker": "alice@m1", "state": "idle", "idle": 1200.0}], now)
        self.assertEqual(s["agents"][0]["block"], "gap")
        self.svc._offered.clear()
        s = iw.sample(self.svc, [{"worker": "alice@m1", "state": "idle", "idle": 100.0}], now)
        self.assertEqual(s["agents"][0]["block"], "quiet")
        s = iw.sample(self.svc, [{"worker": "alice@m1", "state": "busy", "idle": None}], now)
        self.assertEqual(s["agents"][0]["block"], "busy")

    def test_heartbeat_age(self):
        task = NS(progress=iw.HEARTBEAT_TEXT, checkin_at=T0 + 3000,
                  notes=[(T0, "a", "[check-in] real work"), (T0 + 1500, "a", f"[check-in] {iw.HEARTBEAT_TEXT}"),
                         (T0 + 3000, "a", f"[check-in] {iw.HEARTBEAT_TEXT}")])
        self.assertEqual(iw._real_checkin(task, T0 + 4000), (2500, True))


class AnalyzeTest(unittest.TestCase):
    def kinds(self, samples):
        return [f["kind"] for f in iw.analyze(samples, samples[-1]["t"])["findings"]]

    def test_nothing_to_do(self):
        r = iw.analyze(window(lambda i: samp(i, [agent("a@m"), agent("b@m")])), T0 + 1800)
        self.assertEqual(r["findings"], [])
        self.assertIn("nothing ready", r["note"])

    def test_too_few_samples(self):
        r = iw.analyze(window(lambda i: samp(i, [agent("a@m", ready=2, block="gap")], ready=2), 10))
        self.assertEqual(r["findings"], [])

    def test_idle_with_work_gap(self):
        s = window(lambda i: samp(i, [agent("a@m", ready=2, block="gap" if i > 5 else "quiet")], ready=2,
                                  topics=[{"topic": "p", "ready": 2, "nums": [1, 2], "agents": 1}]))
        f = iw.analyze(s, s[-1]["t"])["findings"]
        self.assertEqual([x["kind"] for x in f], ["idle"])
        self.assertEqual(f[0]["act"], "early-offer")
        self.assertEqual(f[0]["minutes"], 30)

    def test_idle_with_claim_no_early_offer(self):
        s = window(lambda i: samp(i, [agent("a@m", ready=1, block="claim", claims=[9])], ready=1))
        f = iw.analyze(s, s[-1]["t"])["findings"]
        self.assertEqual([x["kind"] for x in f], ["idle"])
        self.assertNotIn("act", f[0])
        self.assertIn("#9", f[0]["suggest"])

    def test_idle_short_is_fine(self):
        s = window(lambda i: samp(i, [agent("a@m", s="idle" if i < 15 else "busy", ready=1, block="gap")], ready=1))
        self.assertNotIn("idle", self.kinds(s))

    def test_orphan_topic(self):
        s = window(lambda i: samp(i, [agent("a@m", s="busy", block="busy")], ready=1,
                                  topics=[{"topic": "lonely", "ready": 1, "nums": [4], "agents": 0}]))
        self.assertEqual(self.kinds(s), ["orphan-topic"])
        part = window(lambda i: samp(i, [agent("a@m", s="busy")], ready=1,
                                     topics=[{"topic": "lonely", "ready": 1, "nums": [4], "agents": 0}] if i > 3 else []))
        self.assertEqual(self.kinds(part), [])  # not the whole window

    def test_overloaded(self):
        s = window(lambda i: samp(i, [agent("a@m", s="busy", ready=1 + i // 10, block="busy"),
                                      agent("b@m", block="none")], ready=1 + i // 10))
        f = iw.analyze(s, s[-1]["t"])["findings"]
        self.assertEqual([x["kind"] for x in f], ["overloaded"])
        self.assertIn("b@m", f[0]["suggest"])
        flat = window(lambda i: samp(i, [agent("a@m", s="busy", ready=2, block="busy")], ready=2))
        self.assertEqual(self.kinds(flat), [])

    def test_stale_and_sub_claims(self):
        lapsed = {"n": 5, "o": "x@m2", "age": 4000, "hb": False, "lapsed": True}
        beats = {"n": 6, "o": "a@m", "age": 3700, "hb": True, "lapsed": False}
        sub = {"n": 7, "o": "a@m/sub-1", "age": 600, "hb": False, "lapsed": False, "parent": "idle"}
        fresh = {"n": 8, "o": "a@m/sub-2", "age": 60, "hb": False, "lapsed": False, "parent": "background"}
        s = window(lambda i: samp(i, [agent("a@m")], claims=[lapsed, beats, sub, fresh]))
        f = iw.analyze(s, s[-1]["t"])["findings"]
        self.assertEqual(sorted((x["kind"], x["task"]) for x in f),
                         [("stale-claim", 5), ("stale-claim", 6), ("sub-claim", 7)])

    def test_todo_old(self):
        s = window(lambda i: samp(i, [agent("a@m")], todo=3, todo_age=2 * 86400))
        self.assertEqual(self.kinds(s), ["todo"])
        s = window(lambda i: samp(i, [agent("a@m")], todo=3, todo_age=3600))
        self.assertEqual(self.kinds(s), [])


class WatcherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_repeat_limit(self):
        w = iw.Watcher(self.dir, now=T0)
        f = [{"kind": "idle", "key": "idle:a"}, {"kind": "todo", "key": "todo"}]
        self.assertEqual(len(w.due(f, T0)), 2)
        self.assertEqual(w.due(f, T0 + 1800), [])
        self.assertEqual([x["key"] for x in w.due(f, T0 + iw.REPEAT)], ["idle:a"])
        self.assertEqual([x["key"] for x in w.due(f, T0 + iw.TODO_REPEAT)], ["idle:a", "todo"])

    def test_tick_samples_analyzes_and_offers_early(self):
        log = Log()
        log.post(0, {"op": "register", "by": "alice@m1", "bot": 7, "channel": 1, "machine": "m1",
                     "desc": "agent in /src/proj"})
        log.post(1, {"op": "add", "by": "bob@m1", "title": "a", "area": "proj"})
        svc = NS(state=log.state, machine="m1", _offered={}, _offers={}, live_workers=lambda: None)
        start = T0 + 3600
        svc._offered["alice@m1"] = start - 60  # offered other work a minute ago: the gap holds new offers back
        w = iw.Watcher(self.dir, now=start)
        agents = [{"worker": "alice@m1", "state": "idle", "idle": 1200.0}]
        msgs = [w.tick(svc, agents, start + 60 * i) for i in range(1, 31)]
        self.assertEqual(msgs[:-1], [None] * 29)
        self.assertIn("alice@m1 was idle", msgs[-1])
        self.assertEqual(svc._offered["alice@m1"], 0)  # gap cleared: the next duty check offers #1
        report = json.loads((self.dir / "report-latest.json").read_text())
        self.assertEqual(report["sent"], ["idle:alice@m1"])
        self.assertTrue((self.dir / "report-latest.txt").read_text().startswith("Idle check"))
        self.assertEqual(len(iw.recent(start + 1800, 30, self.dir)), 30)
        # The next window has the same finding: no message within REPEAT.
        svc._offered["alice@m1"] = start + 1800
        msgs = [w.tick(svc, agents, start + 1800 + 60 * i) for i in range(1, 31)]
        self.assertEqual(msgs, [None] * 30)
        self.assertEqual(len((self.dir / "reports.jsonl").read_text().splitlines()), 2)
        self.assertIn("idle", iw.table(iw.recent(start + 3600, 30, self.dir)))


if __name__ == "__main__":
    unittest.main()
