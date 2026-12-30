"""heavy gives RAM back (work item 2784, harness/heavy_ram.py). Only fakes: no real job is stopped.

    .venv/bin/python -m unittest tests.test_heavy_ram
"""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import config, heavy, heavy_gpu, heavy_ram

ROOT = Path(__file__).resolve().parent.parent
GIB = heavy.GIB
T = 1_000_000.0


def job(unit, prio="low", gib=4.8, run_s=3600, t=T, **kw):
    return {"unit": unit, "slot": "gpu.0", "prio": prio, "resumable": True, "run_since": t - run_s,
            "ram_give": {"t": t, "b": int(gib * GIB)}, **kw}


class Slot:
    def __init__(self):
        self.info = {}

    def update(self, extra):
        self.info.update(extra)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.avail = 2.4
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for k in [k for k in os.environ if k.startswith("HEAVY_")]:
            del os.environ[k]
        for p in (mock.patch.object(heavy, "DIR", self.data / "heavy"),
                  mock.patch.object(heavy, "LOG", self.data / "heavy" / "jobs.jsonl"),
                  mock.patch.object(config, "DATA_DIR", self.data),
                  mock.patch.object(config, "HEALTH_WARN_PCT", 10.0),
                  mock.patch.object(heavy, "override_file", return_value=ROOT / "tests" / "absent-overrides.json"),
                  mock.patch.object(heavy, "gpu_ram", return_value={}),
                  mock.patch.object(heavy_ram, "_memory", lambda: (int(self.avail * GIB), 31 * GIB))):
            p.start()
            self.addCleanup(p.stop)


class RuleTests(Base):
    def steps(self, me, held, t0=T, n=10, every=5.0, use=4.8):
        """Poll the job `me` n times: [(time after t0, action)] of the stops."""
        out = []
        for i in range(n):
            now = t0 + i * every
            fresh = [{**h, "ram_give": {**h["ram_give"], "t": now}} for h in held]
            with mock.patch.object(heavy, "holders", return_value=fresh), \
                    mock.patch.object(heavy_ram, "used_now", return_value=int(use * GIB)):
                act = heavy_ram.step({**me}, Slot(), now=now)
            if act:
                out.append((now - t0, act))
        return out

    def test_the_incident_stops_the_low_job_after_30_s(self):
        me = job("heavy-gpu-1")
        got = self.steps(me, [me])
        self.assertEqual([t for t, _ in got], [30.0])
        self.assertEqual(got[0][1]["scenario"], heavy_gpu.RAM_PREEMPT)
        self.assertIn(heavy_gpu.RAM_PREEMPT, heavy_gpu.PREEMPTS)
        self.assertIn("gives 4.8 GiB back", got[0][1]["why"])

    def test_the_time_is_a_setting_and_0_is_off(self):
        me = job("heavy-gpu-1")
        os.environ["HEAVY_RAM_PREEMPT_MIN"] = "2"
        self.assertEqual([t for t, _ in self.steps(me, [me], n=25)], [120.0])
        os.environ["HEAVY_RAM_PREEMPT_MIN"] = "0"
        self.assertEqual(self.steps(me, [me], t0=T + 9000, n=50), [])
        self.assertIn("off", heavy_ram.status_lines()[0])

    def test_enough_ram_or_a_break_starts_the_time_again(self):
        me = job("heavy-gpu-1")
        self.avail = 3.2  # above 10 % of 31 GiB
        self.assertEqual(self.steps(me, [me], n=20), [])
        c = heavy_ram.cfg()
        st = heavy_ram.track({}, 2 * GIB, 31 * GIB, c, T)
        self.assertEqual(heavy_ram.track(st, 2 * GIB, 31 * GIB, c, T + 5)["low_since"], T)
        self.assertIsNone(heavy_ram.track(st, 4 * GIB, 31 * GIB, c, T + 5)["low_since"])
        self.assertEqual(heavy_ram.track(st, 2 * GIB, 31 * GIB, c, T + 60)["low_since"], T + 60)  # nobody polled

    def test_one_stop_per_settle_time(self):
        a, b = job("heavy-gpu-1"), job("heavy-ml-cpu-2", gib=2)
        self.assertEqual(len(self.steps(a, [a, b], n=8)), 1)
        self.assertEqual([t for t, _ in self.steps(b, [b], t0=T + 40, n=30)], [110.0])  # 30 + 120 s after T

    def test_order_lowest_rank_then_most_ram_all_classes(self):
        held = [job("heavy-gpu-1", "normal", 9), job("heavy-ml-cpu-2", "low", 2), job("heavy-gpu-3", "low", 4)]
        self.assertEqual([h["unit"] for h in heavy_ram.candidates(held, heavy_ram.cfg(), T)],
                         ["heavy-gpu-3", "heavy-ml-cpu-2", "heavy-gpu-1"])
        self.assertEqual(self.steps(held[1], held), [])  # another job stops first

    def test_never_these_jobs(self):
        for bad in (job("heavy-gpu-1", "prod"), job("heavy-gpu-1", resumable=False), job("heavy-gpu-1", preempt="never"),
                    job("heavy-gpu-1", name="hold: x"), job("heavy-colab-1"), job("heavy-gpu-1", gib=0.9),
                    job("heavy-gpu-1", run_s=200), job("heavy-gpu-1", ram_stops=[T - 3000, T - 1000]),
                    job("heavy-gpu-1", ram_give={"t": T - 60, "b": 5 * GIB}), job("heavy-gpu-1", ram_give=None)):
            self.assertEqual(heavy_ram.candidates([bad], heavy_ram.cfg(), T), [], bad)
        self.assertEqual(len(heavy_ram.candidates([job("heavy-gpu-1", ram_stops=[T - 4000, T - 1000])],
                                                  heavy_ram.cfg(), T)), 1)

    def test_restart_waits_for_room_that_stays(self):
        info = {"unit": "heavy-gpu-1"}
        heavy_ram.requeued(info, {"bytes": int(4.8 * GIB)}, now=T)
        self.assertEqual((info["queue_since"], info["ram_stops"]), (T, [T]))
        self.avail = 7.2  # right after the stop: the job would make it low again
        why = heavy_ram.wait_why(info, T + 10)
        self.assertEqual(heavy.wait_reason(why, None), "ram")
        self.avail = 10
        self.assertIsNotNone(heavy_ram.wait_why(info, T + 100))
        self.avail = 5
        self.assertIsNotNone(heavy_ram.wait_why(info, T + 200))  # a spike starts the time again
        self.avail = 10
        self.assertIsNotNone(heavy_ram.wait_why(info, T + 300))
        self.assertIsNotNone(heavy_ram.wait_why(info, T + 590))
        self.assertIsNone(heavy_ram.wait_why(info, T + 600))
        self.avail = 5
        self.assertIsNone(heavy_ram.wait_why(info, T + heavy_ram.WAIT_MAX_S))  # no job starves
        self.assertIsNone(heavy_ram.wait_why({}, T))

    def test_used_now_counts_the_scope_the_containers_and_unified_gpu_memory(self):
        cg = self.data / "cg"
        for d, b in (("user.slice/user-1.slice/user@1.service/app.slice/heavy-gpu-1.scope", 100),
                     ("system.slice/docker-abc.scope", 20)):
            (cg / d).mkdir(parents=True)
            (cg / d / "memory.stat").write_text(f"anon {b}\nfile 999\n")
        with mock.patch.object(heavy, "CGROUP_ROOT", cg), \
                mock.patch.object(heavy, "gpu_ram", return_value={"heavy-gpu-1": 3}):
            self.assertEqual(heavy_ram.used_now("heavy-gpu-1", {"abc": {}, "gone": {}}), 123)

    def test_poll_logs_a_stop_only_of_a_live_job_and_never_raises(self):
        act = {"scenario": 19, "why": "low", "bytes": GIB}
        info = {"unit": "heavy-gpu-1", "prio": "low"}
        dead, live = mock.Mock(poll=lambda: 0), mock.Mock(poll=lambda: None)
        with mock.patch.object(heavy_ram, "step", return_value=act):
            self.assertIsNone(heavy_ram.poll(info, Slot(), dead))
            self.assertEqual(heavy.recent_stops(), [])
            self.assertEqual(heavy_ram.poll(info, Slot(), live), act)
        self.assertEqual([(r["scenario"], r["by"]) for r in heavy.recent_stops()], [(19, "heavy RAM rule (#2784)")])
        self.assertIn("stops in 24 h: 1", "\n".join(heavy_ram.status_lines()))
        self.assertIn('"ram_stop"', (self.data / "heavy" / "governor.jsonl").read_text())
        with mock.patch.object(heavy_ram, "step", side_effect=ValueError("x")), mock.patch("sys.stderr"):
            self.assertIsNone(heavy_ram.poll(info, Slot(), live))


class RunTests(Base):
    """heavy.run with a fake process: the first run is stopped, the second one ends."""

    def go(self, stop_rc=-15, **kw):
        started, waits, infos = [], [], []

        class Proc:
            pid = 1

            def __init__(self):
                self.rc = 0 if started else None

            def wait(self, timeout=None):
                if self.rc is None:
                    if not kw.get("resumable"):  # it ends by itself after one poll
                        self.rc = 0
                    raise subprocess.TimeoutExpired("x", timeout)
                return self.rc

            def poll(self):
                return self.rc

        def popen(args, **_):
            p = Proc()
            started.append(p)
            return p

        def stop_unit(unit):
            if started[0].rc is None:
                started[0].rc = stop_rc
            return True

        def poll(info, slot, proc, ctrs=None):
            infos.append(info)
            return {"scenario": 19, "why": "low RAM", "bytes": GIB}

        real = heavy_ram.wait_why
        with mock.patch.object(heavy.subprocess, "Popen", popen), mock.patch.object(heavy, "_stop_unit", stop_unit), \
                mock.patch.object(heavy_ram, "poll", poll), mock.patch.object(heavy, "_unit_gone"), \
                mock.patch.object(heavy_ram, "wait_why", lambda i: waits.append(dict(i)) or real(i) and None), \
                mock.patch.object(heavy, "gate", return_value=None), mock.patch.object(heavy, "room", return_value=None), \
                mock.patch.object(heavy, "sweep"), mock.patch.object(heavy, "yield_to", return_value=None), \
                mock.patch.object(heavy, "no_expand", return_value=[]), mock.patch.object(heavy, "unified_ram", return_value=False), \
                mock.patch("harness.heavy_gov.admit", return_value=None), \
                mock.patch("harness.heavy_gov.Gov.step"), mock.patch.object(heavy, "_backoff_wait") as backoff, \
                mock.patch.object(heavy, "_usage", return_value={}), mock.patch.object(heavy, "_ctr_usage"), \
                mock.patch("sys.stderr"):
            rc = heavy.run("ml-cpu", ["true"], "1G", "0", None, max_wait=30, force=False, prio="low", **kw)
        backoff.assert_not_called()
        rec = json.loads((self.data / "heavy" / "jobs.jsonl").read_text().splitlines()[-1])
        return rc, len(started), waits, infos, rec

    def test_a_cpu_job_waits_again_and_runs_again(self):
        rc, n, waits, _, rec = self.go(resumable=True)
        self.assertEqual((rc, n, rec["preempts"], len(rec["ram_stops"])), (0, 2, 1, 1))
        self.assertEqual(waits[0]["ram_requeued"]["b"], GIB)
        self.assertNotIn("ram_requeued", rec)  # only for the wait after the stop

    def test_exit_0_at_the_stop_is_done(self):
        rc, n, _, _, rec = self.go(stop_rc=0, resumable=True)
        self.assertEqual((rc, n, rec.get("preempts")), (0, 1, None))

    def test_a_job_that_is_not_resumable_is_never_polled(self):
        self.assertEqual(self.go()[1:4:2], (1, []))


if __name__ == "__main__":
    unittest.main()
