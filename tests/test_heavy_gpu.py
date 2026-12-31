"""heavy GPU scheduler (#1906): admission by measured GPU memory, pause/requeue on low water, the deadlock table.

    .venv/bin/python -m unittest tests.test_heavy_gpu

One test (or more) for each row of heavy_gpu.DEADLOCKS, on built snapshots: no live GPU, no real jobs.
"""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from harness import config, heavy, heavy_gpu as G

GIB = 1024 ** 3


def setUpModule():
    env = mock.patch.dict(os.environ)
    env.start()
    unittest.addModuleCleanup(env.stop)
    for k in [k for k in os.environ if k.startswith("HEAVY_")]:
        del os.environ[k]
    # not the machine's data/heavy/overrides.json (#1872); tests that need one patch override_file
    files = mock.patch.object(heavy, "override_file", return_value=Path(__file__).parent / "absent-overrides.json")
    files.start()
    unittest.addModuleCleanup(files.stop)
    # work item 2676: no real pressure profile (the machine's IO pressure would keep the test jobs waiting)
    prof = mock.patch.object(config, "HEAVY_PROFILE", "off")
    prof.start()
    unittest.addModuleCleanup(prof.stop)


def C(**kw):
    c = {"low": 1.0, "margin": 1.0, "ramp_s": 120.0, "pause_max_s": 900.0, "head_s": 600.0, "max_jobs": 4,
         "default_gib": 4.5, "requeue_max": 2, "unknown_gib": 2.0, "unknown_s": 600.0, "alarm_s": 600.0,
         "grow_gib": 0.1, "near_oom_gib": 0.25, "prod_preempt_s": 600.0, "preempt_gap_s": 60.0,
         "paused_preempt_s": 180.0}
    c.update(kw)
    return c


def job(unit, since, use, need=4.0, pausable=False, prio="low", preempt="requeue", requeues=0, paused=False,
        resumable=False):
    return {"resumable": resumable, "unit": unit, "pid": int(unit.rsplit("-", 1)[-1]), "cls": "gpu", "prio": prio, "since": since,
            "declared": need, "need": need, "use": use, "pausable": pausable, "preempt": preempt,
            "requeues": requeues, "sig": "gpu:x", "name": unit, "paused": paused, "limit": None, "container": False,
            "scope_room": None}


def waiter(pid, need, since, reason="slot", prio="low", requeues=0, hold=None):
    return {"pid": pid, "cls": "gpu", "prio": prio, "since": since, "need": need, "declared": need, "reason": reason,
            "requeues": requeues, "sig": "gpu:w", "name": f"w{pid}", "hold": hold}


def snap(free, t=10_000.0, jobs=(), waiters=(), paused=(), kept=4.5, reserve=5.0, protected=4.0, total=24.0,
         mem_avail=16 * GIB, util=0.0, unknown=()):
    return {"t": t, "total": total, "free": free, "util": util, "jobs": list(jobs), "waiters": list(waiters),
            "holds": [], "paused": list(paused), "kept": kept, "reserve": reserve, "protected": protected,
            "unknown": list(unknown), "mem_avail": mem_avail}


def verdicts(s, c=None):
    return {v["pid"]: v for v in G.plan(s, c or C())}


class AdmissionTests(unittest.TestCase):
    def test_fits_by_measured_memory(self):
        # 14.4 GiB free, 4.5 kept for production: a 4.5 GiB job (+1 margin) fits; the old rule waited for a slot.
        v = verdicts(snap(14.4, waiters=[waiter(1, 4.5, 9000)]))
        self.assertEqual(v[1]["verdict"], "admit")

    def test_old_gates_stay(self):
        v = verdicts(snap(20, waiters=[waiter(1, 2, 9000, reason="ram"), waiter(2, 2, 9000, reason="paging")]))
        self.assertEqual({v[1]["verdict"], v[2]["verdict"]}, {"wait"})

    def test_14_greedy_one_reading_admits_only_what_fits(self):
        # two waiters on one reading: 9 GiB room, each needs 5.5 (4.5 + margin): only the first starts
        v = verdicts(snap(13.5, waiters=[waiter(1, 4.5, 9000), waiter(2, 4.5, 9001)]))
        self.assertEqual((v[1]["verdict"], v[2]["verdict"]), ("admit", "wait"))

    def test_14_ramp_counts_the_need_of_a_new_job(self):
        # a job started 10 s ago uses 0.5 of its 8 GiB: 7.5 GiB are still kept for it
        s = snap(14.0, jobs=[job("heavy-gpu-1", 9990, 0.5, need=8)], waiters=[waiter(2, 4.5, 9000)])
        self.assertEqual(verdicts(s)[2]["verdict"], "wait")
        s["t"] = 9990 + 121  # after the ramp: its measured use counts
        self.assertEqual(verdicts(s)[2]["verdict"], "admit")

    def test_14_admit_lock_is_exclusive(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)):
            import fcntl
            with G.admit_lock():
                f = open(Path(d) / "gpu" / "admit.lock", "a")
                with self.assertRaises(OSError):
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                f.close()

    def test_no_admission_while_a_job_is_paused(self):
        s = snap(20, waiters=[waiter(1, 2, 9000)], paused=[{"unit": "heavy-gpu-5", "t": 9990}])
        self.assertIn("paused", verdicts(s)[1]["why"])

    def test_max_jobs(self):
        jobs = [job(f"heavy-gpu-{i}", 1000, 1.0) for i in range(1, 5)]
        self.assertEqual(verdicts(snap(20, jobs=jobs, waiters=[waiter(9, 1, 9000)]))[9]["verdict"], "wait")

    def test_no_extra_slot_while_a_build_uses_the_gpu(self):  # #2140
        hold = {"slot": "gpu.0", "name": "hold: big reconstruction 1e94e1a0 (8118 images, up to 15 GiB)", "pid": 1,
                "gpu_gib": 4.5}
        job_ = {"slot": "gpu.1", "name": "floorplan-7be23128-segment", "pid": 2, "prio": "normal"}
        with mock.patch.object(heavy, "waiting", return_value=[]):
            why = G.extra_slot_blocked("gpu", {"prio": "normal"}, held=[hold, job_])
            self.assertIn("big reconstruction 1e94e1a0", why)
            self.assertTrue(why.startswith("GPU memory fits, but"))  # heavy counts it as a "slot" wait
            self.assertIsNone(G.extra_slot_blocked("gpu", {"prio": "prod"}, held=[hold, job_]))
            self.assertIsNone(G.extra_slot_blocked("gpu-short", {"prio": "normal"}, held=[hold, job_]))
            self.assertIsNone(G.extra_slot_blocked("gpu", {"prio": "normal"}, held=[job_]))
        # a hold that waits for a gpu slot (all taken) is in its GPU stage too
        with mock.patch.object(heavy, "waiting", return_value=[{"pid": 1, "class": "gpu", "name": hold["name"]}]):
            self.assertIsNotNone(G.extra_slot_blocked("gpu", {"prio": "low"}, held=[job_]))
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)), \
                mock.patch.object(heavy, "holders", return_value=[hold]), \
                mock.patch.object(heavy, "waiting", return_value=[]):
            self.assertIsNone(G.take_extra_slot("gpu", {"pid": 3, "prio": "normal"}))
            sl = G.take_extra_slot("gpu", {"pid": 4, "prio": "prod"})
            self.assertIsNotNone(sl)
            sl.release()

    def test_protected_and_unknown_holders(self):
        procs = [{"pid": 1, "gib": 4.0, "unit": None, "container": "pf-edge-gpu", "cgroup": ""},
                 {"pid": 2, "gib": 3.0, "unit": "heavy-ingest-9", "container": None, "cgroup": ""},
                 {"pid": 3, "gib": 2.0, "unit": "heavy-gpu-7", "container": None, "cgroup": ""},
                 {"pid": 4, "gib": 2.5, "unit": None, "container": None, "cgroup": "", "name": "python"}]
        held = [{"slot": "gpu.0", "unit": "heavy-gpu-7", "pid": 7, "name": "seg", "since": 1}]
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)):
            s = G.snapshot(totals={"total": 24.0, "free": 12.0, "util": 0.0}, procs=procs, held=held, waits=[])
        self.assertEqual(s["protected"], 7.0)  # the container and the other class's heavy job
        self.assertEqual([u["pid"] for u in s["unknown"]], [4])
        self.assertEqual(s["jobs"][0]["use"], 2.0)

    def test_learned_peak_counts(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)):
            sig = G.signature("gpu", "signage vlm views 1a2b3c4d")
            self.assertEqual(sig, G.signature("gpu", "signage vlm views 99ffee00"))
            G.learn(sig, gpu_gib=9.5)
            G.learn(sig, gpu_gib=7.0)
            self.assertEqual(G.learned_gib(sig), 9.5)
            s = G.snapshot(totals={"total": 24.0, "free": 20.0, "util": 0.0}, procs=[], held=[],
                           waits=[{"pid": 1, "class": "gpu", "name": "signage vlm views 1a2b3c4d", "gpu_mem": 4.0,
                                   "since": 1, "reason": "slot"}])
            self.assertEqual(s["waiters"][0]["need"], 9.5)  # max(declared 4, learned 9.5)


class DeadlockTests(unittest.TestCase):
    def test_01_sigstop_paused_and_grower_requeue_the_youngest(self):
        p = job("heavy-gpu-1", 5000, 6.0, paused=True)
        r = job("heavy-gpu-2", 8000, 5.0)
        prev = snap(2.0, t=9995, jobs=[p, dict(r, use=4.0)])
        s = snap(0.5, jobs=[p, r], paused=[{"unit": p["unit"], "t": 9900, "method": "sigstop", "vram_gib": 6}])
        a = G.low_water(s, prev, C())
        self.assertEqual([(x["action"], x["unit"], x["scenario"]) for x in a], [("requeue", r["unit"], 1)])

    def test_02_pause_limit_requeues(self):
        s = snap(10, paused=[{"unit": "heavy-gpu-1", "t": 10_000 - 901, "method": "ckpt", "vram_gib": 30}])
        a = G.low_water(s, None, C())
        self.assertEqual((a[0]["action"], a[0]["scenario"]), ("requeue", 2))

    def test_02_resume_when_room(self):
        s = snap(10, paused=[{"unit": "heavy-gpu-1", "t": 9990, "method": "ckpt", "vram_gib": 5}])
        self.assertEqual(G.low_water(s, None, C())[0]["action"], "resume")
        s["free"] = 6.0  # 6 - margin - low < 5: stays paused
        self.assertEqual(G.low_water(s, None, C()), [])

    def test_03_requeued_twice_is_head_and_not_a_victim(self):
        old = waiter(1, 2.0, 9000)
        twice = waiter(2, 8.0, 9900, requeues=2)
        order = [w["pid"] for w in G.queue([old, twice], 10_000, C())]
        self.assertEqual(order, [2, 1])
        j = job("heavy-gpu-3", 9000, 3.0, requeues=2)
        self.assertEqual(G._victims(snap(0.5, jobs=[j]), C()), [])
        # it does not fit: its need is reserved (head), the small one still fits next to it
        v = verdicts(snap(12.5, waiters=[old, twice]))
        self.assertEqual((v[2]["verdict"], v[2].get("scenario"), v[1]["verdict"]), ("wait", 4, "wait"))

    def test_04_head_reservation(self):
        big = waiter(1, 11.0, 10_000 - 601)
        small = waiter(2, 2.0, 9900)
        # room 14.5 - 4.5 = 10: big (12) does not fit; its 12 are reserved, so small (3) does not start
        v = verdicts(snap(14.5, waiters=[big, small]))
        self.assertEqual((v[1]["verdict"], v[1]["scenario"], v[2]["verdict"]), ("wait", 4, "wait"))
        # big not yet waited head_s: small starts
        big["since"] = 9990
        self.assertEqual(verdicts(snap(14.5, waiters=[big, small]))[2]["verdict"], "admit")

    def test_05_never_fits_is_rejected(self):
        v = verdicts(snap(24, waiters=[waiter(1, 19.0, 9000)]))
        self.assertEqual((v[1]["verdict"], v[1]["scenario"]), ("reject", 5))

    def test_06_unknown_holder_event_after_10_min(self):
        m = G.Monitor()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)):
            u = {"pid": 77, "gib": 3.0, "name": "python", "unit": None}
            m._unknown(snap(10, t=1000, unknown=[dict(u)]), C())
            m._unknown(snap(10, t=1700, unknown=[dict(u)]), C())
            evs = G.read_lines("events", 0, time.time() + 10)
            self.assertEqual([e["event"] for e in evs], ["unknown_holder"])

    def test_07_protected_growth_requeues_even_with_a_paused_job(self):
        j1, j2 = job("heavy-gpu-1", 5000, 4.0), job("heavy-gpu-2", 8000, 3.0)
        prev = snap(2.0, t=9995, jobs=[j1, j2], protected=4.0)
        s = snap(0.6, jobs=[j1, j2], protected=5.5, paused=[{"unit": "heavy-gpu-9", "t": 9990, "method": "ckpt"}])
        a = [x for x in G.low_water(s, prev, C()) if x["scenario"] == 7]
        self.assertEqual((a[0]["action"], a[0]["unit"]), ("requeue", "heavy-gpu-2"))

    def test_08_only_pausable_jobs_pause(self):
        g = job("heavy-gpu-1", 9000, 6.0)  # not --pausable (it may hold a lock)
        prev = snap(2.0, t=9995, jobs=[dict(g, use=4.0)])
        a = G.low_water(snap(0.5, jobs=[g]), prev, C())
        self.assertEqual([x["action"] for x in a], ["requeue"])
        g["pausable"] = True
        a = G.low_water(snap(0.5, jobs=[g]), prev, C())
        self.assertEqual([x["action"] for x in a], ["pause"])

    def test_09_two_growers_pause_bigger_requeue_other(self):
        a1 = job("heavy-gpu-1", 7000, 6.0, pausable=True)
        a2 = job("heavy-gpu-2", 8000, 3.0, pausable=True)
        prev = snap(3.5, t=9995, jobs=[dict(a1, use=3.0), dict(a2, use=2.5)])
        acts = G.low_water(snap(0.0, jobs=[a1, a2]), prev, C(low=7.0))
        self.assertEqual([(x["action"], x["unit"]) for x in acts], [("pause", "heavy-gpu-1"), ("requeue", "heavy-gpu-2")])

    def test_10_checkpoint_failure_requeues(self):
        m = G.Monitor()
        j = job("heavy-gpu-123", 9000, 5.0, pausable=True)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)), \
                mock.patch.object(G, "_cc", return_value="/x/cuda-checkpoint"), \
                mock.patch.object(G, "_gpu_pids", return_value=[123]), \
                mock.patch.object(G, "_cc_run", return_value=False), \
                mock.patch.object(G, "requeue") as rq, mock.patch.object(G, "_signal_scope") as sig:
            m._act([{"action": "pause", "unit": j["unit"], "scenario": 0, "why": "low", "vram_gib": 5}],
                   snap(0.5, jobs=[j]))
            rq.assert_called_once()
            self.assertEqual(rq.call_args[0][3], 10)
            sig.assert_not_called()  # never SIGSTOP after a failed checkpoint

    def test_10_pause_order_checkpoint_then_sigstop(self):
        calls = []
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)), \
                mock.patch.object(G, "_cc", return_value="/x/cuda-checkpoint"), \
                mock.patch.object(G, "_gpu_pids", return_value=[123]), \
                mock.patch.object(G, "_cc_run", side_effect=lambda a, t=120: calls.append(a[1]) or True), \
                mock.patch.object(G, "_signal_scope", side_effect=lambda u, s: calls.append(s)):
            self.assertEqual(G.pause("heavy-gpu-1", "low", 5.0), "ckpt")
            self.assertEqual(calls, ["lock", "checkpoint", "SIGSTOP"])
            calls.clear()
            with mock.patch.object(Path, "exists", return_value=True):
                rec = json.loads((Path(d) / "gpu" / "paused" / "heavy-gpu-1.json").read_text())
                self.assertTrue(G.resume(rec))
            self.assertEqual(calls, ["SIGCONT", "restore", "unlock"])

    def test_11_no_host_ram_requeue_instead_of_pause(self):
        g = job("heavy-gpu-1", 9000, 6.0, pausable=True)
        prev = snap(2.0, t=9995, jobs=[dict(g, use=4.0)])
        a = G.low_water(snap(0.5, jobs=[g], mem_avail=7 * GIB), prev, C())
        self.assertEqual((a[0]["action"], a[0]["scenario"]), ("requeue", 11))
        g["scope_room"] = 2 * GIB  # also: the job's MemoryMax has no room for the copy
        a = G.low_water(snap(0.5, jobs=[g]), prev, C())
        self.assertEqual((a[0]["action"], a[0]["scenario"]), ("requeue", 11))

    def test_12_check_recovers_a_paused_job_without_monitor(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)), \
                mock.patch.dict(os.environ, {"HEAVY_GPU_SCHED": "on"}), \
                mock.patch.object(heavy, "holders", return_value=[{"unit": "heavy-gpu-1", "pid": 1}]), \
                mock.patch.object(heavy, "waiting", return_value=[]), \
                mock.patch.object(heavy, "gpu_free_gib", return_value=2.0), \
                mock.patch.object(G, "ensure_monitor", return_value=""), \
                mock.patch.object(G, "requeue") as rq, mock.patch.object(G, "resume", return_value=True) as rs:
            (Path(d) / "gpu" / "paused").mkdir(parents=True)
            (Path(d) / "gpu" / "paused" / "heavy-gpu-1.json").write_text(json.dumps(
                {"unit": "heavy-gpu-1", "t": time.time() - 30, "method": "ckpt", "vram_gib": 5}))
            st = G.check()
            rq.assert_called_once()  # no monitor, no room: requeue
            rs.assert_not_called()
            self.assertEqual(rq.call_args[0][3], 12)
            self.assertTrue(st["actions"])

    def test_13_holds_end_and_scope(self):
        now = 100_000.0
        h = {"reason": "op2 backfill", "block_prio": ["low"], "block_classes": [], "since": now - 3600, "until": None,
             "peak": None}
        self.assertFalse(G.hold_blocks(h, "gpu", "low", now))  # GPU class not named: a job that fits is not blocked
        self.assertTrue(G.hold_blocks(h, "ml-cpu", "low", now))  # no scope: other classes as before
        h["block_classes"] = ["gpu"]
        self.assertTrue(G.hold_blocks(h, "gpu", "low", now))
        self.assertTrue(G.hold_expired(dict(h, since=now - 13 * 3600), now))  # default end 12 h
        self.assertFalse(G.hold_blocks(dict(h, until=now - 1), "gpu", "low", now))
        self.assertEqual(G.parse_until("6h", now), now + 6 * 3600)
        self.assertEqual(G.parse_until("1800000000", now), 1.8e9)
        with self.assertRaises(ValueError):
            G.parse_until("tomorrow")

    def test_13_room_in_mode_on(self):
        held = [{"slot": "gpu.0", "name": "hold: op2 backfill", "pid": 1, "block_prio": ["low"],
                 "since": time.time()}]
        self.assertIn("holds the machine", heavy.room("gpu", "2G", held=held, prio="low"))
        with mock.patch.dict(os.environ, {"HEAVY_GPU_SCHED": "on"}):
            self.assertIsNone(heavy.room("gpu", "2G", held=held, prio="low"))
            held[0]["block_classes"] = ["gpu"]
            self.assertIn("holds the machine", heavy.room("gpu", "2G", held=held, prio="low"))

    def test_15_idle_wait_alarm_with_reason(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)), \
                mock.patch.dict(os.environ, {"HEAVY_GPU_SCHED": "shadow"}), \
                mock.patch.object(heavy, "waiting", return_value=[]), mock.patch.object(heavy, "holds", return_value=[]):
            m = G.Monitor()
            t0 = time.time() - 590
            for i in range(590):
                m._account(snap(14, t=t0 + i, waiters=[waiter(1, 4, t0, reason="ram"),
                                                       waiter(2, 4, t0, reason="gpu-mem")]),
                           [{"verdict": "wait"}], 0.0, C())
            m.acc["t0"] = t0
            m._flush(snap(14))
            st = G.check(act=False)
            self.assertIn("idle_wait", st["fired"])
            self.assertIn("gpu-mem 590 s", next(r["text"] for r in st["rules"] if r["rule"] == "idle_wait"))

    def test_15_idle_wait_not_for_machine_gates(self):
        # #2000: the GPU idle while every waiter waits for the RAM rule or paging is a correct wait
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)), \
                mock.patch.dict(os.environ, {"HEAVY_GPU_SCHED": "shadow"}), \
                mock.patch.object(heavy, "waiting", return_value=[]), mock.patch.object(heavy, "holds", return_value=[]):
            m = G.Monitor()
            t0 = time.time() - 590
            for i in range(590):
                m._account(snap(14, t=t0 + i, waiters=[waiter(1, 4, t0, reason="ram" if i % 2 else "paging"),
                                                       waiter(2, 4, t0, reason="ram")]),
                           [{"verdict": "wait"}], 0.0, C())
            m.acc["t0"] = t0
            m._flush(snap(14))
            st = G.check(act=False)
            self.assertNotIn("idle_wait", st["fired"])
            self.assertEqual((st["idle_wait_s"], st["idle_gpu_wait_s"]), (590, 0))
            self.assertIn("ram 590 s", next(r["text"] for r in st["rules"] if r["rule"] == "idle_wait"))

    def test_15_idle_wait_ticks_of_an_older_monitor_count(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)), \
                mock.patch.dict(os.environ, {"HEAVY_GPU_SCHED": "shadow"}), \
                mock.patch.object(heavy, "waiting", return_value=[]), mock.patch.object(heavy, "holds", return_value=[]):
            G._append("ticks", {"t": time.time() - 10, "dt": 590, "n": 590, "idle_wait_s": 590,
                                "idle_wait_reason_s": {"ram": 590}})
            st = G.check(act=False)
            self.assertIn("idle_wait", st["fired"])
            self.assertEqual(st["idle_gpu_wait_s"], 590)

    def test_16_preempt_never_is_no_victim(self):
        g = job("heavy-gpu-1", 9000, 6.0, preempt="never")
        prev = snap(2.0, t=9995, jobs=[dict(g, use=4.0)])
        a = G.low_water(snap(0.5, jobs=[g]), prev, C())
        self.assertEqual([x["action"] for x in a], ["none"])


class ProdPreemptTests(unittest.TestCase):
    """#2357 (scenario 17): 12-27 a prod person-mask job waited 32 min behind a low signage VLM job of 402 min."""

    def incident(self, waited_s=32 * 60, resumable=True, prio="low", preempt="requeue", use=11.5, t=10_000.0):
        vlm = job("heavy-gpu-1792637", t - 402 * 60, use, need=11.5, prio=prio, preempt=preempt, resumable=resumable)
        w = dict(waiter(7, 6.0, t - waited_s, reason="gpu-mem", prio="prod"), cls="gpu-short")
        return snap(3.0, t=t, jobs=[vlm], waiters=[w], kept=4.5)

    def acts(self, s, c=None):
        c = c or C()
        return G.prod_preempt(s, G.plan(s, c), c)

    def test_17_resumable_low_job_is_stopped_for_a_waiting_prod_job(self):
        a = self.acts(self.incident())
        self.assertEqual([(x["action"], x["unit"], x["scenario"]) for x in a],
                         [("requeue", "heavy-gpu-1792637", G.PROD_PREEMPT)])
        self.assertIn("--resumable", a[0]["why"])

    def test_17_job_that_cannot_resume_is_never_stopped(self):
        a = self.acts(self.incident(resumable=False))
        self.assertEqual([x["action"] for x in a], ["none"])

    def test_17_not_before_the_wait_limit(self):
        self.assertEqual(self.acts(self.incident(waited_s=5 * 60)), [])
        self.assertEqual(self.acts(self.incident(), C(prod_preempt_s=0)), [])  # 0: off

    def test_17_never_prod_or_preempt_never(self):
        self.assertEqual([x["action"] for x in self.acts(self.incident(prio="prod"))], ["none"])
        self.assertEqual([x["action"] for x in self.acts(self.incident(preempt="never"))], ["none"])

    def test_17_only_a_job_that_frees_enough(self):
        self.assertEqual([x["action"] for x in self.acts(self.incident(use=2.0))], ["none"])

    def test_17_lowest_priority_first_then_the_smallest_that_frees_enough(self):
        s = self.incident()
        s["jobs"] += [job("heavy-gpu-2", 9000, 10.0, prio="normal", resumable=True),
                      job("heavy-gpu-3", 9500, 20.0, prio="low", resumable=True)]
        self.assertEqual(self.acts(s)[0]["unit"], "heavy-gpu-1792637")  # low, 11.5 < 20 frees enough

    def test_17_a_non_prod_waiter_does_not_preempt(self):
        s = self.incident()
        s["waiters"][0]["prio"] = "normal"
        self.assertEqual(self.acts(s), [])

    def test_17_monitor_stops_logs_and_waits_before_the_next(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)), \
                mock.patch.dict(os.environ, {"HEAVY_GPU_SCHED": "on", "HARNESS_NO_DOTENV": "1"}), \
                mock.patch.object(G, "_scope_room", return_value=None), \
                mock.patch.object(heavy, "holders", return_value=[{"unit": "heavy-gpu-1792637", "pid": 1792637,
                                                                    "slot": "gpu.0", "prio": "low",
                                                                    "name": "signage vlm"}]), \
                mock.patch.object(G, "requeue") as rq:
            m = G.Monitor()
            now = time.time()
            m.tick(self.incident(t=now))
            rq.assert_called_once()
            self.assertEqual(rq.call_args[0][:2], ("heavy-gpu-1792637", 1792637))
            self.assertEqual(rq.call_args[0][3], G.PROD_PREEMPT)
            stops = [json.loads(x) for x in (Path(d) / "stops.jsonl").read_text().splitlines()]
            self.assertEqual((stops[0]["unit"], stops[0]["scenario"]), ("heavy-gpu-1792637", G.PROD_PREEMPT))
            self.assertEqual(heavy.recent_stops()[0]["unit"], "heavy-gpu-1792637")
            m.tick(self.incident(t=now + 10))  # the memory frees slowly: no second stop for this waiter in 60 s
            rq.assert_called_once()
            with mock.patch.object(heavy, "gpu_build_reserve_gib", return_value=0.0):
                self.assertTrue(any("preemptions for prod GPU jobs" in x for x in G.status_lines()))

    def test_17_shadow_only_logs(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)), \
                mock.patch.dict(os.environ, {"HEAVY_GPU_SCHED": "shadow", "HARNESS_NO_DOTENV": "1"}), \
                mock.patch.object(G, "_scope_room", return_value=None), mock.patch.object(G, "requeue") as rq:
            G.Monitor().tick(self.incident(t=time.time()))
            rq.assert_not_called()
            self.assertFalse((Path(d) / "stops.jsonl").exists())
            evs = G.read_lines("events", 0, time.time() + 10)
            self.assertEqual([e["event"] for e in evs if e.get("scenario") == G.PROD_PREEMPT], ["would_preempt"])


class PausedPreemptTests(unittest.TestCase):
    """#2757 (scenario 18): 12-30 a low signage VLM job, paused by the pressure governor, kept 11.2 GiB of GPU memory
    at 0 % GPU use while a gpu-short job of 6 GiB waited."""
    VICTIM = "heavy-gpu-3047447"

    def victim(self, t, use=11.2, unit=VICTIM, paused_s=400, **kw):
        return {**job(unit, t - 900, use, need=11.8, **{"resumable": True, **kw}),
                "gov_paused": t - paused_s if paused_s else None}

    def wait(self, pid=1204780, need=6.0, t=10_000.0, gpu_wait_s=200, age=3480, reason="gpu-mem", cls="gpu-short", **kw):
        return {**waiter(pid, need, t - age, reason=reason, **{k: v for k, v in kw.items() if k in ("prio", "requeues")}),
                "cls": cls, "gpu_wait_s": gpu_wait_s, "paused_stops": kw.get("paused_stops", 0),
                "first": kw.get("first", False)}

    def case(self, victim=None, wait=None, more=(), jobs=(), t=10_000.0, free=7.7, kept=4.0):
        return snap(free, t=t, jobs=[self.victim(t, **(victim or {})), *jobs],
                    waiters=[self.wait(t=t, **(wait or {})), *more], kept=kept)

    def units(self, s, c=None, **kw):
        c = c or C()
        with mock.patch.object(heavy, "waiting", return_value=[]):
            acts = G.paused_preempt(s, G.plan(s, c), c, **kw)
        self.assertTrue(all((a["action"], a["scenario"]) == ("requeue", G.PAUSED_PREEMPT) for a in acts))
        return [a["unit"] for a in acts]

    def test_18_the_case(self):
        s = self.case()
        self.assertEqual(self.units(s), [self.VICTIM])
        self.assertEqual(G.prod_preempt(s, G.plan(s, C()), C()), [])  # the prod rule alone does nothing here
        a = G.paused_preempt(s, G.plan(s, C()), C())[0]
        self.assertEqual(a["waiter"], 1204780)
        for text in ("paused by the pressure governor", "11.2 GiB", "#2757"):
            self.assertIn(text, a["why"])

    def test_18_off_and_limits(self):
        self.assertEqual(self.units(self.case(), C(paused_preempt_s=0)), [])
        self.assertEqual(self.units(self.case(wait={"gpu_wait_s": 170})), [])  # 58 min in the queue do not count
        self.assertEqual(self.units(self.case(victim={"paused_s": 170})), [])
        with mock.patch.dict(os.environ, {"HEAVY_GPU_PAUSED_PREEMPT_MIN": "0"}):
            self.assertEqual(G.cfg()["paused_preempt_s"], 0)
        self.assertEqual(G.cfg()["paused_preempt_s"], 180)

    def test_18_which_jobs_are_never_stopped(self):
        for name, v in (("running", {"paused_s": 0}), ("not resumable", {"resumable": False}), ("prod", {"prio": "prod"}),
                        ("never", {"preempt": "never"}), ("no GPU memory", {"use": 0.0}),
                        ("paused by the memory rule", {"paused": True}), ("higher rank", {"prio": "normal"})):
            with self.subTest(name):
                self.assertEqual(self.units(self.case(victim=v)), [])

    def test_18_a_waiter_of_a_higher_rank(self):
        for prio in ("normal", "prod"):
            self.assertEqual(self.units(self.case(wait={"prio": prio})), [self.VICTIM])
        self.assertEqual(self.units(self.case(victim={"prio": "normal"}, wait={"prio": "normal"})), [self.VICTIM])

    def test_18_only_if_the_waiter_then_starts(self):
        self.assertEqual(self.units(self.case(victim={"use": 2.0})), [])  # 2 GiB more are not enough
        for reason in ("ram", "pressure", "prio", "paging", "disk", "backoff"):  # another gate holds the waiter back
            self.assertEqual(self.units(self.case(wait={"reason": reason})), [])
        s = self.case()
        s["paused"] = [{"unit": "heavy-gpu-5", "t": 9990}]  # no admission while the memory rule has a paused job
        self.assertEqual(self.units(s), [])
        self.assertEqual(self.units(self.case(free=20.0)), [])  # it fits now: no stop

    def test_18_not_when_the_waiter_has_no_slot(self):
        s = self.case(jobs=[{**job("heavy-gpu-short-9", 100, 0.5), "cls": "gpu-short"}])
        self.assertEqual(self.units(s), [self.VICTIM])  # an extra slot
        s["holds"] = [{"slot": "gpu-short.1", "name": "hold: big reconstruction x", "pid": 1}]
        self.assertEqual(self.units(s), [])  # #2140: no extra slot during a GPU stage of a build

    def test_18_the_job_ahead_in_the_queue_gets_the_memory(self):
        """661895 (gpu, low, 11.8 GiB, older) takes the freed memory first: the stop is for it, not for 1204780."""
        older = self.wait(pid=661895, need=11.8, age=8900, cls="gpu")
        s = self.case(more=[older])
        with mock.patch.object(heavy, "waiting", return_value=[]):
            self.assertEqual([a["waiter"] for a in G.paused_preempt(s, G.plan(s, C()), C())], [661895])
        s = self.case(more=[{**older, "gpu_wait_s": 60}])  # not for 1204780 either: it would still wait
        self.assertEqual(self.units(s), [])
        s = self.case(more=[{**older, "reason": "ram"}])  # it waits for RAM: the queue passes it over
        self.assertEqual(self.units(s), [self.VICTIM])

    def test_18_lowest_rank_smallest_and_no_more_jobs_than_needed(self):
        t = 10_000.0
        small, big = self.victim(t, use=5.0, unit="heavy-gpu-2"), self.victim(t, use=3.0, unit="heavy-gpu-3")
        self.assertEqual(self.units(self.case(jobs=[small])), ["heavy-gpu-2"])  # 5 GiB are enough
        s = self.case(victim={"use": 1.0}, jobs=[{**small, "use": 2.5}, big], wait={"need": 6.0})
        self.assertEqual(self.units(s), ["heavy-gpu-2", "heavy-gpu-3"])  # not the job of 1 GiB
        self.assertEqual(self.units(self.case(jobs=[small]), skip={"heavy-gpu-2"}), [self.VICTIM])

    def test_18_no_turns_between_equal_jobs(self):
        stopped = {"paused_stops": 1, "cls": "gpu"}
        self.assertEqual(self.units(self.case(wait=stopped)), [])
        self.assertEqual(self.units(self.case(wait={**stopped, "prio": "normal"})), [self.VICTIM])

    def test_18_the_stopped_job_waits_behind_the_waiter(self):
        now = time.time()
        waits = [{"pid": 3047447, "class": "gpu", "prio": "low", "since": now - 9000, "queue_since": now - 5,
                  "requeues": 2, "paused_stops": 1, "gpu_mem": 11.0, "reason": "gpu-mem"},
                 {"pid": 1204780, "class": "gpu-short", "prio": "low", "since": now - 3480, "gpu_mem": 6.0,
                  "gpu_wait_s": 200.0, "reason": "gpu-mem"}]
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)):
            s = G.snapshot(totals={"total": 24.0, "free": 15.0, "util": 0.0}, procs=[], held=[], waits=waits, now=now)
            v = G.plan(s, C())
        self.assertEqual([(x["pid"], x["verdict"]) for x in v], [(1204780, "admit"), (3047447, "wait")])
        self.assertEqual([w["paused_stops"] for w in s["waiters"]], [1, 0])
        self.assertEqual(s["waiters"][1]["gpu_wait_s"], 200.0)

    def test_18_monitor_stops_once_logs_and_shows_it(self):
        held = [{"unit": self.VICTIM, "pid": 3047447, "slot": "gpu.0", "prio": "low", "name": "signage vlm"}]
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)), \
                mock.patch.dict(os.environ, {"HEAVY_GPU_SCHED": "on", "HARNESS_NO_DOTENV": "1"}), \
                mock.patch.object(G, "_scope_room", return_value=None), \
                mock.patch.object(heavy, "holders", return_value=held), mock.patch.object(G, "requeue") as rq:
            now, state = time.time(), Path(d) / "governor.json"
            state.write_text(json.dumps({"paused": {}}))
            G.Monitor().tick(self.case(t=now))  # it resumed after the snapshot
            rq.assert_not_called()
            state.write_text(json.dumps({"paused": {self.VICTIM: {"since": now - 400, "thawed": now}}}))
            self.assertEqual(G._gov_paused(), {})
            state.write_text(json.dumps({"paused": {self.VICTIM: {"since": now - 400}}}))
            m = G.Monitor()
            m.tick(self.case(t=now))
            rq.assert_called_once()
            self.assertEqual((*rq.call_args[0][:2], rq.call_args[0][3]), (self.VICTIM, 3047447, G.PAUSED_PREEMPT))
            m.tick(self.case(t=now + 10, wait={"pid": 7}))  # it stops already: not again for another waiter
            rq.assert_called_once()
            stop = heavy.recent_stops()[0]
            self.assertEqual((stop["unit"], stop["scenario"], stop["state"]), (self.VICTIM, G.PAUSED_PREEMPT, "paused"))
            self.assertIn("holds 11.2 GiB", stop["why"])
            with mock.patch.object(heavy, "gpu_build_reserve_gib", return_value=0.0):
                self.assertTrue(any("(#2757): 1; last: " + self.VICTIM in x for x in G.status_lines()))

    def test_18_shadow_only_logs(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)), \
                mock.patch.dict(os.environ, {"HEAVY_GPU_SCHED": "shadow", "HARNESS_NO_DOTENV": "1"}), \
                mock.patch.object(G, "_gov_paused", return_value={self.VICTIM: 1.0}), \
                mock.patch.object(G, "_scope_room", return_value=None), mock.patch.object(G, "requeue") as rq:
            G.Monitor().tick(self.case(t=time.time()))
            rq.assert_not_called()
            self.assertFalse((Path(d) / "stops.jsonl").exists())
            evs = G.read_lines("events", 0, time.time() + 10)
            self.assertEqual([e["event"] for e in evs if e.get("scenario") == G.PAUSED_PREEMPT], ["would_preempt"])


class BuildReserveTests(unittest.TestCase):
    """#2357: the production build reserve is the measured peak + margin, at least the floor, at most the configured."""

    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        for p in (mock.patch.object(heavy, "DIR", Path(self.d.name)),
                  mock.patch.dict(os.environ, {"HEAVY_GPU_BUILD_RESERVE_GIB": "5"})):
            p.start()
            self.addCleanup(p.stop)

    def fill(self, now, gib, hours=13):
        for h in range(hours, -1, -1):
            G.record_build_use(gib, now - h * 3600)

    def test_measured_peak_plus_margin(self):
        now = 1_800_000_000.0
        self.fill(now, 0.5)
        gib, why = G.build_reserve(now, use_cache=False)
        self.assertEqual(gib, 1.0)  # max(floor 1.0, 0.5 + 0.5)
        G.record_build_use(3.2, now)
        self.assertAlmostEqual(G.build_reserve(now, use_cache=False)[0], 3.7)

    def test_cap_is_the_configured_reserve(self):
        now = 1_800_000_000.0
        self.fill(now, 4.9)
        self.assertEqual(G.build_reserve(now, use_cache=False)[0], 5.0)

    def test_short_or_gappy_history_keeps_the_configured_reserve(self):
        now = 1_800_000_000.0
        self.fill(now, 0.5, hours=3)
        gib, why = G.build_reserve(now, use_cache=False)
        self.assertEqual(gib, 5.0)
        self.assertIn("less than", why)
        G.record_build_use(0.5, now - 20 * 3600)  # an old start, but hours 4-12 have no record
        f = G._build_use_file()
        d = json.loads(f.read_text())
        d["since"] = now - 20 * 3600
        f.write_text(json.dumps(d))
        self.assertIn("gaps", G.build_reserve(now, use_cache=False)[1])

    def test_peaks_older_than_the_window_do_not_count(self):
        now = 1_800_000_000.0
        G.record_build_use(4.5, now - 20 * 3600)
        self.fill(now, 0.5)
        self.assertEqual(G.build_reserve(now, use_cache=False)[0], 1.0)

    def test_kept_uses_the_measured_reserve(self):
        now = time.time()
        self.fill(now, 0.5)
        G._reserve_cache = (0.0, (0.0, ""))
        procs = [{"pid": 1, "gib": 0.5, "container": "rec", "unit": None}]
        with mock.patch.dict(os.environ, {"HEAVY_GPU_PROD_CONTAINERS": "rec"}), \
                mock.patch.object(heavy, "holders", return_value=[]), mock.patch.object(heavy, "waiting", return_value=[]):
            kept, why = heavy.build_gpu_kept(procs, [])
        G._reserve_cache = (0.0, (0.0, ""))
        self.assertAlmostEqual(kept, 0.5)  # 12-27: 4.5 GiB kept for builds that used 0.5; now 1.0 - 0.5
        self.assertIn("builds' peak", why)

    def test_holds_still_declare_more(self):
        now = time.time()
        self.fill(now, 0.5)
        G._reserve_cache = (0.0, (0.0, ""))
        hold = {"name": "hold: build", "slot": "gpu.0", "pid": 5, "gpu_gib": 4.5}
        with mock.patch.object(heavy, "waiting", return_value=[]):
            kept, _ = heavy.build_gpu_kept([], [hold])
        G._reserve_cache = (0.0, (0.0, ""))
        self.assertEqual(kept, 4.5)


class MonitorHandoffTests(unittest.TestCase):
    """#2366: a monitor whose heavy code is older than the checkout gives up its role; its job runs on."""

    def test_old_code_never_takes_the_lock(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)), \
                mock.patch.object(G, "code_changed", return_value=True), mock.patch.object(G, "Monitor") as mon:
            G._monitor_loop()
            mon.assert_not_called()
            self.assertFalse(G.monitor_alive())

    def test_code_change_hands_the_lock_over(self):
        changed = iter([False, False, True])
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)), \
                mock.patch.object(G, "code_changed", side_effect=lambda: next(changed, True)), \
                mock.patch.object(G, "CODE_CHECK_S", 0.0), mock.patch.object(G, "mode_live", return_value="on"), \
                mock.patch.object(G, "mode", return_value="on"), mock.patch.object(G, "snapshot", return_value=None), \
                mock.patch.object(G.time, "sleep"):
            G._monitor_loop()
            self.assertFalse(G.monitor_alive())  # the lock is free for a process with the new code
            evs = G.read_lines("events", 0, time.time() + 10)
            self.assertEqual([e["event"] for e in evs], ["monitor_handoff"])

    def test_code_stamp_sees_a_change(self):
        self.assertFalse(G.code_changed())
        with mock.patch.object(G, "_CODE", ()):
            self.assertTrue(G.code_changed())


class ShadowTests(unittest.TestCase):
    def test_12_timer_starts_a_monitor_when_none_runs(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)), \
                mock.patch.dict(os.environ, {"HEAVY_GPU_SCHED": "shadow", "HARNESS_NO_DOTENV": "1"}), \
                mock.patch.object(G, "_live", (0.0, "")), \
                mock.patch.object(G.subprocess, "run", return_value=mock.Mock(returncode=0, stderr="")) as run:
            self.assertEqual(G.ensure_monitor(busy=False), "")
            run.assert_not_called()
            self.assertEqual(G.ensure_monitor(busy=True), "started the monitor unit")
            self.assertIn("--unit=heavy-gpu-monitor", run.call_args[0][0])
            self.assertEqual(run.call_args[0][0][-1], "gpu-monitor")

    def test_mode_live_off_switch_in_dotenv(self):
        from harness import config
        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "BASE_DIR", Path(d)), \
                mock.patch.dict(os.environ, {"HEAVY_GPU_SCHED": "shadow"}), mock.patch.object(G, "_live", (0.0, "")):
            os.environ.pop("HARNESS_NO_DOTENV", None)
            (Path(d) / ".env").write_text("HEAVY_GPU_SCHED=off\n")
            self.assertEqual(G.mode_live(), "off")
            G._live = (0.0, "")
            (Path(d) / ".env").write_text("HEAVY_GPU_SCHED=on\n")  # never more than the process's own mode
            self.assertEqual(G.mode_live(), "shadow")

    def test_override_file_wins_over_inherited_env(self):
        # agents keep the .env value of the harness start; the override file (#1872) switches them at once
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"HEAVY_GPU_SCHED": "shadow"}), \
                mock.patch.object(heavy, "override_file", return_value=Path(d) / "overrides.json"):
            self.assertEqual(G.mode(), "shadow")
            (Path(d) / "overrides.json").write_text('{"settings": {"HEAVY_GPU_SCHED": "on"}}')
            self.assertEqual((G.mode(), heavy._gpu_mode()), ("on", "on"))
            (Path(d) / "overrides.json").write_text('{"settings": {"HEAVY_GPU_SCHED": "off"}}')
            self.assertEqual((G.mode(), heavy._gpu_mode()), ("off", "off"))
            (Path(d) / "overrides.json").write_text('{"settings": {"HEAVY_GPU_SCHED": "bad"}}')
            self.assertEqual(G.mode(), "off")

    def test_shadow_logs_and_does_not_act(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)), \
                mock.patch.dict(os.environ, {"HEAVY_GPU_SCHED": "shadow"}), \
                mock.patch.object(G, "_scope_room", return_value=None), \
                mock.patch.object(G, "pause") as pz, mock.patch.object(G, "requeue") as rq:
            m = G.Monitor()
            g = job("heavy-gpu-1", 9000, 4.0, pausable=True)
            m.tick(snap(2.0, t=time.time() - 5, jobs=[dict(g, use=3.0)], waiters=[waiter(5, 1.0, 0)]))
            m.tick(snap(0.5, t=time.time(), jobs=[g], waiters=[waiter(5, 1.0, 0)]))
            pz.assert_not_called()
            rq.assert_not_called()
            evs = [e["event"] for e in G.read_lines("events", 0, time.time() + 10)]
            self.assertIn("would_pause", evs)

    def test_report(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)):
            G._append("ticks", {"t": time.time() - 100, "dt": 10, "n": 10, "idle_fit_s": 7, "idle_wait_s": 9})
            G.event({"event": "would_admit", "pid": 3})
            r = G.report(1)
            self.assertEqual((r["idle_fit_s"], r["would_admit_jobs"]), (7, 1))


def CC(**kw):
    c = {"sm_pct": 10.0, "busy_s": 10.0, "quiet_s": 60.0, "pause_max_s": 1800.0, "run_s": 300.0, "prios": {"low"},
         "protect_sm_pct": 1.0, "protect_classes": set()}
    c.update(kw)
    return c


def gproc(pid, unit=None, container=None, cgroup=""):
    return {"pid": pid, "gib": 1.0, "cgroup": cgroup, "unit": unit, "container": container, "name": "python3"}


class ComputeYieldTests(unittest.TestCase):
    """#2509: low GPU jobs stop (SIGSTOP) while a GPU user of a higher rank uses the SM."""

    PMON = ("# gpu         pid   type     sm    mem    enc    dec    jpg    ofa    command \n"
            "# Idx           #    C/G      %      %      %      %      %      %    name \n"
            "    0    2911582     C     37      5      -      -      -      -    python3        \n"
            "    0    3119671     C      -      -      -      -      -      -    python3        \n")

    def test_parse_pmon(self):
        self.assertEqual(G.parse_pmon(self.PMON), {2911582: 37.0, 3119671: 0.0})

    def _snap(self, t, jobs, procs, holds=()):
        s = snap(10.0, t=t, jobs=jobs)
        s.update(procs=procs, holds=list(holds), unit_prio={j["unit"]: j["prio"] for j in jobs})
        return s

    def test_busy_ranks(self):
        low, norm = job("heavy-gpu-1", 0, 8.0), job("heavy-gpu-2", 0, 2.0, prio="normal")
        procs = [gproc(1, "heavy-gpu-1"), gproc(2, container="placeframe-reconstructor-cuda-1"), gproc(3),
                 gproc(4, "heavy-gpu-2"), gproc(5, cgroup="/user.slice/build/x")]
        s = self._snap(0, [low, norm], procs, holds=[{"name": "hold: big", "cgroup": "/user.slice/build"}])
        self.assertEqual(G.compute_busy(s, {1: 90.0, 3: 90.0}, CC()), (-1, ""))  # low job, unknown owner: no count
        normal, prod = G.prio_rank("normal"), G.prio_rank("prod")  # work item 2523: the heavy.rank scale
        self.assertEqual(G.compute_busy(s, {4: 50.0}, CC())[0], normal)
        self.assertEqual(G.compute_busy(s, {2: 37.0}, CC())[0], prod)  # a container ranks as prod
        self.assertEqual(G.compute_busy(s, {5: 37.0}, CC())[0], prod)  # a build hold's cgroup ranks as prod
        self.assertEqual(G.compute_busy(s, {2: 5.0}, CC())[0], -1)  # under the threshold
        self.assertEqual(G.compute_busy(s, {2: 50.0}, CC(sm_pct=0))[0], -1)  # off

    def test_plan_stop_only_when_outranked_and_both_use_the_sm(self):
        low = job("heavy-gpu-1", 0, 8.0)
        s = self._snap(100.0, [low], [])
        busy = [(92.0 + i, G.prio_rank("prod")) for i in range(8)]
        acts = G.compute_plan(s, busy, {}, {"heavy-gpu-1": 99.0}, {}, CC(), 100.0, 0.0)
        self.assertEqual([a["action"] for a in acts], ["stop"])
        self.assertEqual(G.compute_plan(s, busy[:2], {}, {"heavy-gpu-1": 99.0}, {}, CC(), 100.0, 0.0), [])
        self.assertEqual(G.compute_plan(s, busy, {}, {"heavy-gpu-1": 50.0}, {}, CC(), 100.0, 0.0), [])  # idle job
        half = [(92.0 + i, G.prio_rank("prod") if i % 3 == 0 else -1) for i in range(8)]  # 3 of 8: a short burst (a localize)
        self.assertEqual(G.compute_plan(s, half, {}, {"heavy-gpu-1": 99.0}, {}, CC(), 100.0, 0.0), [])
        norm = self._snap(100.0, [job("heavy-gpu-2", 0, 8.0, prio="normal")], [])
        self.assertEqual(G.compute_plan(norm, busy, {}, {"heavy-gpu-2": 99.0}, {}, CC(), 100.0, 0.0), [])
        win = {"heavy-gpu-1": {"unit": "heavy-gpu-1", "stopped": False, "run_until": 200.0}}
        self.assertEqual(G.compute_plan(s, busy, {}, {"heavy-gpu-1": 99.0}, win, CC(), 100.0, 0.0), [])

    def test_plan_continue_window_and_drop(self):
        low = job("heavy-gpu-1", 0, 8.0)
        s = self._snap(1000.0, [low], [])
        rec = {"heavy-gpu-1": {"unit": "heavy-gpu-1", "t": 900.0, "stopped": True}}
        self.assertEqual(G.compute_plan(s, [], {0: 990.0}, {}, rec, CC(), 1000.0, 0.0), [])
        self.assertEqual([a["action"] for a in G.compute_plan(s, [], {0: 930.0}, {}, rec, CC(), 1000.0, 0.0)],
                         ["continue"])
        self.assertEqual([a["action"] for a in G.compute_plan(s, [], {}, {}, rec, CC(), 1000.0, 980.0)], [])
        long = {"heavy-gpu-1": {"unit": "heavy-gpu-1", "t": 1000.0 - 1800, "stopped": True}}
        a = G.compute_plan(s, [], {0: 999.0}, {}, long, CC(), 1000.0, 0.0)
        self.assertEqual((a[0]["action"], a[0]["run_until"]), ("window", 1300.0))
        self.assertEqual([a["action"] for a in G.compute_plan(self._snap(1000.0, [], []), [], {0: 999.0}, {}, rec,
                                                              CC(), 1000.0, 0.0)], ["continue"])  # job gone
        paused = self._snap(1000.0, [dict(low, paused=True)], [])
        self.assertEqual([a["action"] for a in G.compute_plan(paused, [], {0: 999.0}, {}, rec, CC(), 1000.0, 0.0)],
                         ["drop"])
        self.assertEqual([a["action"] for a in G.compute_plan(s, [], {0: 999.0}, {}, rec, CC(sm_pct=0), 1000.0,
                                                              0.0)], ["continue"])

    def test_monitor_stops_then_continues(self):
        low = job("heavy-gpu-1", 0, 8.0)
        procs = [gproc(1, "heavy-gpu-1"), gproc(2, container="placeframe-reconstructor-cuda-1")]
        sigs = []
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)), \
                mock.patch.dict(os.environ, {"HEAVY_GPU_SCHED": "on", "HEAVY_GPU_COMPUTE_QUIET_S": "30"}), \
                mock.patch.object(G, "_scope_room", return_value=None), \
                mock.patch.object(G, "_signal_scope", side_effect=lambda u, sg: sigs.append((u, sg))), \
                mock.patch.object(G, "sm_use") as sm:
            m = G.Monitor()
            t0 = time.time()
            sm.return_value = {1: 60.0, 2: 37.0}
            for i in range(4):
                m.tick(self._snap(t0 + i, [low], procs))
            self.assertEqual(sigs, [("heavy-gpu-1", "SIGSTOP")])
            self.assertTrue(G.compute_records()[0]["stopped"])
            sm.return_value = {1: 0.0, 2: 0.0}
            m.tick(self._snap(t0 + 20, [low], procs))
            self.assertEqual(len(sigs), 1)  # not quiet long enough
            m.tick(self._snap(t0 + 40, [low], procs))
            self.assertEqual(sigs[-1], ("heavy-gpu-1", "SIGCONT"))
            self.assertEqual(G.compute_records(), [])
            evs = [e["event"] for e in G.read_lines("events", 0, time.time() + 100)]
            self.assertEqual([e for e in evs if e.startswith("compute")], ["compute_stop", "compute_continue"])

    def test_shadow_only_logs(self):
        low = job("heavy-gpu-1", 0, 8.0)
        procs = [gproc(1, "heavy-gpu-1"), gproc(2, container="placeframe-reconstructor-cuda-1")]
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)), \
                mock.patch.dict(os.environ, {"HEAVY_GPU_SCHED": "shadow"}), \
                mock.patch.object(G, "_scope_room", return_value=None), \
                mock.patch.object(G, "_signal_scope") as sg, \
                mock.patch.object(G, "sm_use", return_value={1: 60.0, 2: 37.0}):
            m = G.Monitor()
            t0 = time.time()
            for i in range(4):
                m.tick(self._snap(t0 + i, [low], procs))
            sg.assert_not_called()
            evs = [e["event"] for e in G.read_lines("events", 0, time.time() + 100)]
            self.assertIn("would_compute_stop", evs)

    def test_gpu_check_continues_without_monitor_and_stop_paths_continue(self):
        sigs = []
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)), \
                mock.patch.dict(os.environ, {"HEAVY_GPU_SCHED": "on"}), \
                mock.patch.object(G, "_signal_scope", side_effect=lambda u, sg: sigs.append((u, sg))):
            G.compute_stop("heavy-gpu-1", "test")
            with mock.patch.object(G, "monitor_alive", return_value=True):
                self.assertEqual(G._recover_compute(time.time()), [])
            with mock.patch.object(G, "monitor_alive", return_value=False):
                self.assertEqual(len(G._recover_compute(time.time())), 1)
            self.assertEqual(sigs[-1], ("heavy-gpu-1", "SIGCONT"))
            G.compute_stop("heavy-gpu-2", "test")
            G.thaw_if_paused("heavy-gpu-2")  # heavy._stop_unit and requeue
            self.assertEqual((sigs[-1], G.compute_records()), (("heavy-gpu-2", "SIGCONT"), []))
            G.compute_stop("heavy-gpu-3", "test")
            with mock.patch.object(G, "_cc", return_value=None), mock.patch.object(G, "_gpu_pids", return_value=[]):
                self.assertEqual(G.pause("heavy-gpu-3", "low water", 8.0), "sigstop")
            self.assertEqual(sigs[-2:], [("heavy-gpu-3", "SIGCONT"), ("heavy-gpu-3", "SIGSTOP")])
            self.assertEqual(G.compute_records(), [])


class BurstProtectionTests(unittest.TestCase):
    """#2807: one GPU use of a protected job (Gemma in a live call) stops all GPU jobs of a lower --prio."""
    GEMMA = "heavy-rs-gemma-9"

    def _snap(self, t, jobs, prio="prod", protect=True, first=()):
        s = snap(10.0, t=t, jobs=jobs)
        s.update(procs=[gproc(9, self.GEMMA)] + [gproc(j["pid"], j["unit"]) for j in jobs],
                 unit_prio={self.GEMMA: prio, **{j["unit"]: j["prio"] for j in jobs}},
                 unit_first={u: True for u in first}, unit_protect={self.GEMMA: True} if protect else {})
        return s

    def _monitor(self, d, mode="on", **env):
        self.sigs = []
        for p in (mock.patch.object(heavy, "DIR", Path(d)),
                  mock.patch.dict(os.environ, {"HEAVY_GPU_SCHED": mode, **env}),
                  mock.patch.object(G, "_scope_room", return_value=None),
                  mock.patch.object(G, "_signal_scope", side_effect=lambda u, sg: self.sigs.append((u, sg)))):
            p.start()
            self.addCleanup(p.stop)
        sm = mock.patch.object(G, "sm_use")
        self.addCleanup(sm.stop)
        return G.Monitor(), sm.start()

    def test_one_burst_stops_normal_and_low_until_quiet(self):
        jobs = [job("heavy-gpu-1", 1, 8.0), job("heavy-gpu-2", 2, 8.0, prio="normal"),
                job("heavy-gpu-3", 3, 8.0, prio="prod")]
        with tempfile.TemporaryDirectory() as d:
            m, sm = self._monitor(d)
            t0 = time.time()
            sm.return_value = {1: 40.0, 2: 40.0, 3: 40.0, 9: 0.0}
            m.tick(self._snap(t0, jobs[:2]))
            self.assertEqual(self.sigs, [])
            sm.return_value = {1: 40.0, 2: 40.0, 3: 40.0, 9: 7.0}  # a burst of 1 s in a mean over 14 s
            m.tick(self._snap(t0 + 1, jobs))
            self.assertEqual(sorted(self.sigs), [("heavy-gpu-1", "SIGSTOP"), ("heavy-gpu-2", "SIGSTOP")])
            sm.return_value = {}
            m.tick(self._snap(t0 + 55, jobs[:2]))
            self.assertEqual(len(self.sigs), 2)
            m.tick(self._snap(t0 + 62, jobs[:2]))
            self.assertEqual(sorted(self.sigs[2:]), [("heavy-gpu-1", "SIGCONT"), ("heavy-gpu-2", "SIGCONT")])

    def test_without_protection_the_burst_and_normal_jobs_do_not_count(self):
        jobs = [job("heavy-gpu-1", 1, 8.0), job("heavy-gpu-2", 2, 8.0, prio="normal")]
        with tempfile.TemporaryDirectory() as d:
            m, sm = self._monitor(d)
            t0 = time.time()
            for i in range(12):
                sm.return_value = {1: 40.0, 2: 0.0, 9: 90.0 if i % 4 == 0 else 0.0}
                m.tick(self._snap(t0 + i, jobs, protect=False))
            self.assertEqual(self.sigs, [])

    def test_never_the_same_or_a_higher_prio(self):
        norm, prod = job("heavy-gpu-2", 2, 8.0, prio="normal"), job("heavy-gpu-3", 3, 8.0, prio="prod")
        own = {"heavy-gpu-2": 100.0, "heavy-gpu-3": 100.0}
        for prio, first in (("normal", ()), ("prod", (self.GEMMA,))):  # a first prod does not stop a plain prod
            s = self._snap(100.0, [norm, prod] if prio == "normal" else [prod], prio=prio, first=first)
            rank, _ = G.protect_busy(s, {9: 50.0}, CC())
            self.assertEqual(G.compute_plan(s, [], {}, own, {}, CC(), 100.0, 0.0, {r: 100.0 for r in range(rank)}), [])

    def test_limit_window_and_other_prod_use(self):
        norm = job("heavy-gpu-2", 2, 8.0, prio="normal")
        s = self._snap(2000.0, [norm])
        r = G.prio_rank("normal")

        def acts(rec, prot, snap_=s, above=None):
            return [a["action"] for a in G.compute_plan(snap_, [], above or {}, {"heavy-gpu-2": 2000.0},
                                                        {"heavy-gpu-2": rec}, CC(), 2000.0, 0.0, prot)]
        stopped = {"unit": "heavy-gpu-2", "t": 1900.0, "stopped": True}
        self.assertEqual(acts(stopped, {r: 1990.0}), [])
        self.assertEqual(acts({**stopped, "t": 200.0}, {r: 1990.0}), ["window"])
        self.assertEqual(acts({**stopped, "stopped": False, "run_until": 2100.0}, {r: 1990.0}), [])
        self.assertEqual(acts(stopped, {r: 1930.0}, above={r: 2000.0}), ["continue"])  # another prod job does not hold it
        self.assertEqual(acts(stopped, {r: 1990.0}, self._snap(2000.0, [norm], protect=False)), ["continue"])  # ended

    def test_shadow_logs_and_sends_no_signal(self):
        with tempfile.TemporaryDirectory() as d:
            m, sm = self._monitor(d, mode="shadow")
            sm.return_value = {2: 40.0, 9: 7.0}
            m.tick(self._snap(time.time(), [job("heavy-gpu-2", 2, 8.0, prio="normal")]))
            evs = [e for e in G.read_lines("events", 0, time.time() + 100) if e["event"] == "would_compute_stop"]
            self.assertEqual((self.sigs, len(evs), evs[0]["unit"]), ([], 1, "heavy-gpu-2"))
            self.assertIn(self.GEMMA, evs[0]["busy"])

    def test_dead_monitor_continues_a_normal_job(self):
        with tempfile.TemporaryDirectory() as d:
            self._monitor(d)
            G.compute_stop("heavy-gpu-2", "burst")
            with mock.patch.object(G, "monitor_alive", return_value=False):
                self.assertEqual(len(G._recover_compute(time.time())), 1)
            self.assertEqual(self.sigs[-1], ("heavy-gpu-2", "SIGCONT"))

    def test_snapshot_finds_the_flag_and_the_class_of_a_running_job(self):
        held = [{"slot": "rs-gemma.0", "unit": self.GEMMA, "prio": "prod"},
                {"slot": "gpu.0", "unit": "heavy-gpu-2", "pid": 2, "prio": "normal", "protect_compute": True},
                {"slot": "gpu.1", "unit": "heavy-gpu-3", "pid": 3}]
        tot = {"total": 24.0, "free": 10.0, "util": 0.0}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)):
            s = G.snapshot(tot, procs=[], held=held, waits=[])
            self.assertEqual(set(s["unit_protect"]), {"heavy-gpu-2"})
            f = Path(d) / "overrides.json"
            f.write_text(json.dumps({"settings": {"HEAVY_GPU_PROTECT_CLASSES": "rs-gemma"}}))
            with mock.patch.object(heavy, "override_file", return_value=f):
                s = G.snapshot(tot, procs=[], held=held, waits=[])
            self.assertEqual(set(s["unit_protect"]), {"heavy-gpu-2", self.GEMMA})
            f.write_text(json.dumps({"settings": {"HEAVY_GPU_COMPUTE_PRIOS": "low,normal"}}))
            with mock.patch.object(heavy, "override_file", return_value=f), \
                    mock.patch.dict(os.environ, {"HEAVY_GPU_COMPUTE_PRIOS": "low"}):
                self.assertEqual(G.compute_cfg()["prios"], {"low", "normal"})

    def test_unified_memory_only_the_compute_yield(self):
        out = mock.Mock(stdout="[N/A], [N/A], 96\n")
        with mock.patch.object(G.subprocess, "run", return_value=out), \
                mock.patch.object(heavy, "unified_ram", return_value=True):
            tot = G._gpu_totals()
        self.assertEqual((tot["unified"], tot["util"]), (True, 96.0))
        with mock.patch.object(G.subprocess, "run", return_value=out), \
                mock.patch.object(heavy, "unified_ram", return_value=False):
            self.assertIsNone(G._gpu_totals())
        with tempfile.TemporaryDirectory() as d:
            m, sm = self._monitor(d)
            sm.return_value = {2: 40.0, 9: 7.0}
            s = {**self._snap(time.time(), [job("heavy-gpu-2", 2, 8.0, prio="normal")]), "free": 0.1, "unified": True}
            with mock.patch.object(G, "low_water") as low, mock.patch.object(G, "plan") as plan:
                m.tick(s)
            low.assert_not_called()
            plan.assert_not_called()
            self.assertEqual(self.sigs, [("heavy-gpu-2", "SIGSTOP")])

    def test_option_reaches_run(self):
        seen = {}
        with mock.patch.object(heavy, "run", lambda *a, **k: seen.update(a=a) or 0):
            heavy.main(["--class", "gpu", "--protect-compute", "--", "true"])
            self.assertIs(seen["a"][-1], True)
            heavy.main(["--class", "gpu", "--", "true"])
            self.assertIs(seen["a"][-1], False)


if __name__ == "__main__":
    unittest.main()


class PhoneFirstEverywhereTests(unittest.TestCase):
    """Placeframe work item 2526 (user 12-29: phone and user-review work first everywhere): the "first" mark counts
    in the GPU queue order, the victim choice and the compute yield rank."""

    def test_rank_with_first(self):
        self.assertGreater(G.prio_rank("prod", True), G.prio_rank("prod"))
        self.assertLess(G.prio_rank("prod", True), G.prio_rank("prod") + 2)
        self.assertEqual(G.prio_rank("low"), heavy.rank("low"))

    def test_queue_puts_first_ahead_within_prod(self):
        c = {"requeue_max": 3}
        plain = {"pid": 1, "prio": "prod", "requeues": 0, "since": 1.0}
        first = {"pid": 2, "prio": "prod", "first": True, "requeues": 0, "since": 5.0}
        self.assertEqual([w["pid"] for w in G.queue([plain, first], 10.0, c)], [2, 1])

    def test_compute_busy_counts_the_first_mark(self):
        s = {"unit_prio": {"u1": "prod"}, "unit_first": {"u1": True}, "holds": [],
             "procs": [{"pid": 10, "unit": "u1"}]}
        r, _ = G.compute_busy(s, {10: 90.0}, {"sm_pct": 10, "prios": ("low",)})
        self.assertEqual(r, G.prio_rank("prod", True))
