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

from harness import heavy, heavy_gpu as G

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


def C(**kw):
    c = {"low": 1.0, "margin": 1.0, "ramp_s": 120.0, "pause_max_s": 900.0, "head_s": 600.0, "max_jobs": 4,
         "default_gib": 4.5, "requeue_max": 2, "unknown_gib": 2.0, "unknown_s": 600.0, "alarm_s": 600.0,
         "grow_gib": 0.1, "near_oom_gib": 0.25}
    c.update(kw)
    return c


def job(unit, since, use, need=4.0, pausable=False, prio="low", preempt="requeue", requeues=0, paused=False):
    return {"unit": unit, "pid": int(unit.rsplit("-", 1)[-1]), "cls": "gpu", "prio": prio, "since": since,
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


if __name__ == "__main__":
    unittest.main()
