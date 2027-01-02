"""heavy pressure governor and node pressure profile (work items 2676, 2723, 2724:
harness/pressure.py, harness/heavy_gov.py, harness/heavy_use.py).

Only fakes: fake /proc files, fake cgroup folders, fake PSI numbers. No real freeze of another job.

    .venv/bin/python -m unittest tests.test_heavy_gov
"""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from harness import config, heavy, heavy_gov, heavy_use, pressure

ROOT = Path(__file__).resolve().parent.parent
P = pressure.profile()


def setUpModule():
    env = mock.patch.dict(os.environ)
    env.start()
    unittest.addModuleCleanup(env.stop)
    for k in [k for k in os.environ if k.startswith(("HEAVY_", "PRESSURE_"))]:
        del os.environ[k]
    for p in (mock.patch.object(heavy, "override_file", return_value=ROOT / "tests" / "absent-overrides.json"),
              mock.patch.object(config, "HEAVY_PROFILE", "compute-bound"),
              mock.patch.object(config, "HEAVY_DISK_DEVICES", "nvme=nvme0n1,hdd=sda")):
        p.start()
        unittest.addModuleCleanup(p.stop)


def N(io=1.0, mem=0.0, swap=0.0, **disks):
    """Pressure numbers: disks as name=(busy %, await ms)."""
    return {"t": time.time(), "io_psi": io, "mem_psi": mem, "swap_mbs": swap,
            "disks": {d: {"busy": b, "await_ms": a, "iops": 100.0} for d, (b, a) in disks.items()}}


def over_state(n=None, **kw):
    n = n or N(io=70, sda=(95, 50))
    tr = {"over": True, "over_since": time.time() - 100, "reasons": pressure.over_reasons(n, P),
          "busy": pressure.not_calm(n, P)}
    t = n["t"]
    keys = heavy_gov._by_key(tr["busy"])
    watch = {"t": t, "from": t - 200, "over": {k: t - 100 for k in heavy_gov._by_key(tr["reasons"])},
             "hot": {k: t for k in keys}, "hist": []}
    return {"numbers": n, "track": tr, "paused": {}, "watch": watch, **kw}


def use(mbs=0.0, stall=0.0, on=("sda",), cstall=0.0, **disks):
    """The measured use of a job; disks: containers, name=[MB/s, IOs/s]."""
    return {"mbs": mbs, "stall": stall, "on": None if on is None else list(on),
            "ctr": {"stall": cstall, "disks": disks}}


HEAVY_IO = use(mbs=40, stall=50)


def job(pid, prio="normal", since=0.0, **kw):
    return {"slot": "default.0", "unit": f"heavy-default-{pid}", "pid": pid, "prio": prio, "since": since,
            "who": f"w{pid}", "name": f"job{pid}", "gov": True, **kw}


class ProfileTests(unittest.TestCase):
    def test_numbers_from_proc_files(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "pressure").mkdir()
            (root / "pressure" / "io").write_text("some avg10=70.00 avg60=65.50 avg300=60.00 total=1\n"
                                                  "full avg10=60.00 avg60=55.00 avg300=50.00 total=1\n")
            (root / "pressure" / "memory").write_text("some avg10=1.00 avg60=2.00 avg300=3.00 total=1\n")

            def write(swap, ios, ms, busy):
                (root / "vmstat").write_text(f"nr_free_pages 1\npswpin {swap}\npswpout 0\n")
                (root / "diskstats").write_text(
                    f"   8       0 sda {ios} 0 0 {ms} 0 0 0 0 0 {busy} 0\n"
                    f"   8       1 sda1 {ios} 0 0 {ms} 0 0 0 0 0 {busy} 0\n")
                return pressure.sample(root, {"sda"})

            a = write(0, 1000, 10000, 5000)
            a["t"] -= 10
            b = write(2560, 4000, 70000, 14500)  # 2560 pages of 4 KiB in 10 s, 3000 IOs in 10 s
            n = pressure.numbers(a, b, root, page=4096)
        self.assertEqual(n["io_psi"], 65.5)
        self.assertEqual(n["mem_psi"], 2.0)
        self.assertAlmostEqual(n["swap_mbs"], 1.0, places=0)
        self.assertEqual(list(n["disks"]), ["sda"])  # not the partition
        self.assertEqual(n["disks"]["sda"]["busy"], 95.0)
        self.assertEqual(n["disks"]["sda"]["await_ms"], 20.0)

    def test_over_reasons_each_kind(self):
        self.assertEqual(pressure.over_reasons(N(), P), [])
        kinds = [r["kind"] for r in pressure.over_reasons(N(io=31, mem=11, swap=21, sda=(90, 20)), P)]
        self.assertEqual(kinds, ["io", "mem", "swap", "disk"])
        self.assertEqual(pressure.over_reasons(N(nvme0n1=(100, 0.3)), P), [])  # busy but fast: not saturated

    def test_hysteresis_hold_between_levels_and_calm(self):
        s = pressure.track({}, N(io=50), P, 0)
        self.assertFalse(s["over"])  # a reason must hold over_hold_s
        s = pressure.track(s, N(io=50), P, P["over_hold_s"])
        self.assertTrue(s["over"])
        s = pressure.track(s, N(io=27), P, 100)  # between the levels: still over, no reason now
        self.assertTrue(s["over"])
        self.assertEqual(s["reasons"], [])
        s = pressure.track(s, N(io=10), P, 200)
        self.assertTrue(s["over"])  # calm must hold resume_hold_s
        s = pressure.track(s, N(io=27), P, 230)
        self.assertIsNone(s["calm_since"])  # a break starts the calm time again
        s = pressure.track(s, N(io=10), P, 400)
        s = pressure.track(s, N(io=10), P, 400 + P["resume_hold_s"])
        self.assertFalse(s["over"])

    def test_a_short_spike_does_not_make_the_node_over(self):
        s = pressure.track({}, N(io=50), P, 0)
        s = pressure.track(s, N(io=5), P, 10)
        s = pressure.track(s, N(io=50), P, 20)
        s = pressure.track(s, N(io=50), P, 40)
        self.assertFalse(s["over"])

    def test_disk_only_and_saturated_disks(self):
        st = over_state()["track"]
        self.assertTrue(pressure.disk_only(st))
        self.assertEqual(pressure.saturated_disks(st), {"sda"})
        st = over_state(N(io=70, mem=20, sda=(95, 50)))["track"]
        self.assertFalse(pressure.disk_only(st))
        st = over_state(N(io=70))["track"]  # IO pressure that no disk explains
        self.assertFalse(pressure.disk_only(st))

    def test_env_overrides_a_threshold(self):
        self.assertEqual(pressure.profile(get=lambda k: 50 if k == "io_psi_max" else None)["io_psi_max"], 50)


class CandidateTests(unittest.TestCase):
    def pids(self, held, st, **kw):
        return [h["pid"] for h in heavy_gov.candidates(held, st, P, **kw)]

    def test_never_prod_holds_old_heavy_or_colab(self):
        held = [job(1, prio="prod"), job(2, name="hold: big x"), {**job(3), "gov": False},
                {**job(4), "slot": "colab.0"}, {**job(5), "unit": "discord-agent"}, job(6)]
        held = [{**h, "gov_io": HEAVY_IO} for h in held]
        self.assertEqual(self.pids(held, over_state()), [6])

    def test_only_jobs_that_cause_the_disk_load(self):
        held = [job(1, disk="hdd", gov_io=use(mbs=30)), job(2, disk="hdd", gov_io=use(mbs=0.1, stall=1)),
                job(3, disk="hdd"),  # not measured yet
                job(4, gov_io=use(mbs=80, on=["nvme0n1"])),  # much IO, on another disk
                job(5, gov_io=use(mbs=0.5, stall=40)),  # seeks: few MB/s, much waiting
                job(6, disk_none=True, gov_io=use(mbs=50)),  # the measured use counts, not the flag
                job(7, gov_io=use(mbs=50, on=None)),  # its files are not known
                job(8, gov_io=use(sda=[0.4, 40.0])),  # a container: 40 of 100 IOs/s
                job(9, gov_io=use(sda=[0.4, 11.0])),  # 11 % of the IOs
                job(10, gov_io=use(nvme0n1=[90, 900.0])),
                job(11, gov_io=use(cstall=30, sda=[0.4, 5.0]))]
        self.assertEqual(set(self.pids(held, over_state())), {1, 5, 6, 7, 8, 11})

    def test_io_pressure_that_no_disk_explains_takes_only_io_jobs(self):
        held = [job(1, slot="gpu.0", gov_io=use(mbs=0.2, stall=0.5)), job(3),
                job(2, gov_io=use(mbs=20, on=["nvme0n1"]))]
        self.assertEqual(self.pids(held, over_state(N(io=70))), [2])

    def test_a_disk_below_the_pause_level_explains_the_io_pressure(self):
        held = [job(1, gov_io=use(mbs=20, on=["nvme0n1"])), job(2, gov_io=use(mbs=20))]
        st = {}
        for i in range(6):
            n = {**N(io=40, sda=(85, 60)), "t": 1000.0 + 10 * i}
            st.update(numbers=n)
            heavy_gov._watch(st, P)
        self.assertEqual(self.pids(held, st), [2])

    def test_memory_pressure_takes_every_job(self):
        held = [job(1, disk="hdd"), job(2, disk="nvme"), job(3)]
        self.assertEqual(set(self.pids(held, over_state(N(mem=30)))), {1, 2, 3})

    def test_no_pause_time_counts_for_io_only(self):
        held = [job(1, gov_io=HEAVY_IO)]
        nopause = {"heavy-default-1": {"until": 2000}}
        self.assertEqual(self.pids(held, over_state(nopause=nopause), now=1999), [])
        self.assertEqual(self.pids(held, over_state(nopause=nopause), now=2001), [1])
        self.assertEqual(self.pids(held, over_state(N(mem=30), nopause=nopause), now=1999), [1])

    def test_order_lowest_rank_then_newest(self):
        held = [job(1, prio="normal", since=1), job(2, prio="low", since=1), job(3, prio="low", since=5),
                job(4, prio="normal", since=9, first=True)]
        self.assertEqual(self.pids(held, over_state(N(mem=30))), [3, 2, 1, 4])


class DecideTests(unittest.TestCase):
    def test_only_the_first_candidate_pauses_and_settle(self):
        held = [job(1, prio="low", gov_io=HEAVY_IO), job(2, gov_io=HEAVY_IO)]
        st = over_state()
        act, why = heavy_gov.decide("heavy-default-1", st, held, P, 1000)
        self.assertEqual(act, "pause")
        self.assertIn("40 MB/s on disk sda", why)
        self.assertIsNone(heavy_gov.decide("heavy-default-2", st, held, P, 1000)[0])
        st["last_action"] = 1000 - P["settle_s"] + 1
        self.assertEqual(heavy_gov.decide("heavy-default-1", st, held, P, 1000), (None, "settle"))

    def test_no_pause_between_the_levels(self):
        st = over_state(N(io=27, sda=(80, 50)))
        self.assertEqual(heavy_gov.decide("heavy-default-1", st, [job(1, gov_io=HEAVY_IO)], P, 1000)[1], "not over")

    def test_resume_order_min_pause(self):
        st = over_state()
        st["track"]["over"] = False
        st["paused"] = {"heavy-default-1": {"pid": 1, "since": 900, "prio": "low"},
                        "heavy-default-2": {"pid": 2, "since": 1050, "prio": "normal"}}
        self.assertEqual(heavy_gov.decide("heavy-default-2", st, [], P, 1100)[1], "min pause (70 s left)")
        self.assertEqual(heavy_gov.decide("heavy-default-2", st, [], P, 1100 + P["min_pause_s"])[0], "resume")
        self.assertEqual(heavy_gov.decide("heavy-default-1", st, [], P, 1100 + P["min_pause_s"])[1],
                         "another job resumes first")


class Node:
    """A node over time: readings each 10 s through the real hysteresis."""

    SDA = (100, 60)

    def setUp(self):
        self.t = 10000.0
        self.st = {"paused": {}}

    def read(self, seconds=10, old_code=False, **kw):
        for _ in range(int(seconds // 10)):
            self.t += 10
            n = {**N(**kw), "t": self.t}
            self.st.update(numbers=n, track=pressure.track(self.st.get("track") or {}, n, P, self.t))
            if not old_code:
                heavy_gov._watch(self.st, P)

    def pause(self, pid, mem=False, **kw):
        keys = [k for k in heavy_gov._by_key(heavy_gov.active_reasons(self.st, P)) if k not in ("mem", "swap")]
        self.st["paused"][f"heavy-default-{pid}"] = {
            "pid": pid, "since": self.t, "prio": "normal", "disk": None, "io": None, "mem": mem,
            "base": heavy_gov._means(self.st, keys, self.t - 60, self.t), **kw}
        self.st["last_action"] = self.t

    def pause_old(self, pid, **kw):
        self.st["paused"][f"heavy-default-{pid}"] = {"pid": pid, "since": self.t, "prio": "normal", "why": "x", **kw}
        self.st["last_action"] = self.t

    def decide(self, pid, held=()):
        return heavy_gov.decide(f"heavy-default-{pid}", self.st, list(held), P, self.t)


class ResumeWhileOverTests(Node, unittest.TestCase):
    def test_a_job_paused_for_swap_resumes_while_sda_stays_busy(self):
        self.read(60, io=70, swap=48, sda=self.SDA)
        self.assertEqual(self.decide(1, [job(1, gov_io=use())])[0], "pause")
        self.pause(1, mem=True, io=use())
        self.read(120, io=70, swap=48, sda=self.SDA)
        self.assertIn("thrashes", self.decide(1)[1])
        self.read(50, io=70, sda=self.SDA)
        self.assertIsNone(self.decide(1)[0])
        self.read(10, io=70, sda=self.SDA)
        self.assertEqual(self.decide(1)[0], "resume")
        self.assertTrue(self.st["track"]["over"])

    def test_swap_between_the_levels_starts_the_hold_again(self):
        self.read(60, io=70, swap=48, sda=self.SDA)
        self.pause(1, mem=True, io=use())
        self.read(120, io=70, swap=10, sda=self.SDA)
        self.assertIn("swap (calm in", self.decide(1)[1])
        self.read(60, io=70, sda=self.SDA)
        self.assertEqual(self.decide(1)[0], "resume")

    def test_swap_that_was_never_over_does_not_count(self):
        self.read(300, io=70, swap=10, sda=self.SDA)
        self.assertEqual(set(heavy_gov._left(self.st, P)), {"io", "disk:sda"})

    def test_a_swap_reason_must_hold_also_while_the_node_is_over(self):
        self.read(300, io=70, sda=self.SDA)
        me = [job(1, gov_io=use())]
        self.assertIsNone(self.decide(1, me)[0])
        self.read(10, io=70, swap=48, sda=self.SDA)
        self.assertIsNone(self.decide(1, me)[0])  # a spike
        self.read(30, io=70, swap=48, sda=self.SDA)
        self.assertEqual(self.decide(1, me)[0], "pause")

    def test_order_skips_jobs_that_may_not_resume(self):
        self.read(60, io=70, swap=48, sda=self.SDA)
        self.pause(1, mem=True, io=HEAVY_IO, first=True)
        self.pause(2, mem=True, io=use(), prio="low")
        self.pause(3, mem=True, io=use(mbs=50, on=["nvme0n1"]))
        self.pause(4, mem=True, disk="hdd", first=True)  # not measured before the pause: --disk counts
        self.read(180, io=70, sda=self.SDA)
        self.assertIn("40 MB/s on disk sda", self.decide(1)[1])
        self.assertIn("declares disk sda", self.decide(4)[1])
        self.assertEqual(self.decide(2), (None, "another job resumes first"))
        self.assertEqual(self.decide(3)[0], "resume")

    def test_readings_of_older_code_leave_a_gap(self):
        self.read(60, io=70, sda=self.SDA)
        self.pause(1, io=HEAVY_IO)
        self.read(60, io=70, sda=self.SDA, old_code=True)
        self.read(70, io=70, sda=self.SDA)
        self.assertNotIn("do not cover", self.decide(1)[1])
        self.read(60, io=70, sda=self.SDA, old_code=True)
        self.read(10, io=70, sda=self.SDA)
        self.assertIn("do not cover", self.decide(1)[1])
        json.dumps(self.st)


class UselessPauseTests(Node, unittest.TestCase):
    def test_a_pause_that_does_not_lower_the_pressure_ends_and_is_not_repeated(self):
        me = job(1, gov_io=HEAVY_IO)
        self.read(100, io=60, sda=self.SDA)
        self.assertEqual(self.decide(1, [me])[0], "pause")
        self.pause(1, io=HEAVY_IO)
        self.read(110, io=55, sda=self.SDA)
        self.assertIn("min pause", self.decide(1)[1])
        self.read(10, io=55, sda=self.SDA)
        act, why = self.decide(1)
        self.assertEqual(act, "resume")
        self.assertIn("IO pressure 60 -> 55 %", why)
        s = heavy_gov.no_pause_s("heavy-default-1", self.st, P, self.t)
        self.assertEqual(s, P["cooldown_s"])
        self.st["paused"].clear()
        self.st["nopause"] = {"heavy-default-1": {"until": self.t + s}}
        self.read(s - 10, io=60, sda=self.SDA)
        self.assertEqual(self.decide(1, [me])[1], "no candidate")
        self.read(10, io=60, sda=self.SDA)
        self.assertEqual(self.decide(1, [me])[0], "pause")

    def test_a_pause_that_helps_stays_until_the_limit(self):
        self.read(100, io=70, sda=self.SDA)
        self.pause(1, io=HEAVY_IO)
        self.read(P["max_pause_s"] - 10, io=40, sda=self.SDA)
        act, why = self.decide(1)
        self.assertIsNone(act)
        self.assertIn("it resumes in 10 s at the latest", why)
        self.read(10, io=40, sda=self.SDA)
        act, why = self.decide(1)
        self.assertEqual(act, "resume")
        self.assertIn("the longest pause", why)
        self.assertEqual(heavy_gov.no_pause_s("heavy-default-1", self.st, P, self.t), P["cooldown_s"])

    def test_a_disk_pause_is_measured_on_the_disk(self):
        self.read(100, io=20, sda=(95, 60))
        self.pause(1, io=HEAVY_IO)
        self.read(120, io=20, sda=(95, 30))
        self.assertIsNone(self.decide(1)[0])
        self.assertIsNone(heavy_gov.useless(self.st["paused"]["heavy-default-1"], self.st, P))

    def test_a_resume_on_a_calm_node_gives_the_short_time(self):
        self.read(100, io=70, sda=self.SDA)
        self.pause(1, io=HEAVY_IO)
        self.read(120)
        self.assertEqual(self.decide(1)[0], "resume")
        self.assertEqual(heavy_gov.no_pause_s("heavy-default-1", self.st, P, self.t), P["min_run_s"])


class StarvationTests(Node, unittest.TestCase):
    def test_no_resume_into_swap_thrash_also_after_the_limit(self):
        self.read(60, swap=48)
        self.pause(1, mem=True, io=use())
        self.read(2 * P["max_pause_s"], swap=48)
        self.assertIn("thrashes", self.decide(1)[1])
        self.read(60, swap=15)  # between the levels: the limit wins
        act, why = self.decide(1)
        self.assertEqual(act, "resume")
        self.assertIn("the longest pause", why)

    def test_rescue_of_a_job_of_older_code(self):
        self.read(60, io=70, sda=self.SDA)
        self.pause_old(1)
        self.pause_old(2, disk=None, disk_none=False, io_mbs=0.1)  # a record of work item 2723
        with mock.patch.object(heavy_gov, "thaw_unit") as thaw, mock.patch.object(heavy_gov, "log"):
            self.read(P["max_pause_s"] - 10, io=70, sda=self.SDA)
            self.assertIsNone(heavy_gov.rescue(self.st, P, self.t))
            self.assertIn("before work item 2724", heavy_gov.resume_block("heavy-default-1", self.st, P, self.t))
            self.read(10, io=70, sda=self.SDA)
            self.assertEqual(heavy_gov.rescue(self.st, P, self.t), "heavy-default-1")
            self.assertIsNone(heavy_gov.rescue(self.st, P, self.t))  # settle_s
            self.read(P["settle_s"], io=70, sda=self.SDA)
            self.assertEqual(heavy_gov.rescue(self.st, P, self.t), "heavy-default-2")
        self.assertEqual([c.args[0] for c in thaw.call_args_list], ["heavy-default-1", "heavy-default-2"])
        self.assertEqual(set(self.st["paused"]), {"heavy-default-1", "heavy-default-2"})  # the older code sees them
        self.assertEqual(heavy_gov.resume_order(self.st), [])
        self.assertIn("runs again heavy-default-1", "\n".join(heavy_gov.status_lines(self.st)))

    def test_no_rescue_of_new_jobs_or_into_thrash(self):
        self.read(60, io=70, swap=48, sda=self.SDA)
        self.pause_old(1)
        with mock.patch.object(heavy_gov, "thaw_unit") as thaw, mock.patch.object(heavy_gov, "log"):
            self.read(P["max_pause_s"] + 100, io=70, swap=48, sda=self.SDA)
            self.assertIsNone(heavy_gov.rescue(self.st, P, self.t))
            self.st["paused"].clear()
            self.pause(2, io=HEAVY_IO)
            self.read(P["max_pause_s"] + 100, io=70, sda=self.SDA)
            self.assertIsNone(heavy_gov.rescue(self.st, P, self.t))  # its own heavy resumes it
        thaw.assert_not_called()


class StatusTests(Node, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.t = time.time() - 360
        self.read(60, io=70, sda=self.SDA)

    def lines(self, util=0.0):
        with mock.patch.object(heavy, "gpu_util", return_value=util), \
                mock.patch.object(heavy, "holders", return_value=[]):
            return "\n".join(heavy_gov.status_lines(self.st))

    def test_why_it_is_still_paused(self):
        self.pause(1, io=HEAVY_IO)
        self.pause(2, io=use())
        self.read(300, io=40, sda=self.SDA)
        text = self.lines()
        self.assertIn("still paused: over: it does 40 MB/s on disk sda; it resumes in", text)
        self.assertIn("still paused: it resumes at its next poll", text)
        self.assertIn("no running heavy job causes this", text)
        self.assertNotIn("GPU IDLE", text)

    def test_idle_gpu_while_a_gpu_job_is_paused(self):
        self.st["paused"]["heavy-gpu-short-9"] = {"pid": 9, "since": self.t, "why": "swap"}
        self.read(300, io=70, sda=self.SDA)
        self.assertIn("GPU IDLE (0 %) while a GPU job is paused: heavy-gpu-short-9", self.lines())
        self.assertNotIn("GPU IDLE", self.lines(util=80))
        with mock.patch.object(heavy_gov, "log") as log:
            for now, util in ((100, 0), (130, 0), (160, 0), (170, None), (200, 0), (230, 70), (240, 70)):
                heavy_gov._note_gpu(self.st, util, now)
        self.assertEqual([c.args[0] for c in log.call_args_list], ["gpu_idle", "gpu_busy"])
        self.assertEqual(log.call_args.kwargs["idle_s"], 130)

    def test_a_build_class_is_no_gpu_job(self):
        self.st["paused"] = {"heavy-default-1": {}, "heavy-gpu-2": {"thawed": 1}, "heavy-gpu-3": {}}
        self.assertEqual(heavy_gov.paused_gpu(self.st), ["heavy-gpu-3"])


class SelfhealTests(unittest.TestCase):
    """The self-heal loop writes to owners only when heavy has no job left to pause (work items 2690, 2724)."""

    def left(self, held, st):
        from harness import selfheal
        with mock.patch.object(heavy, "holders", return_value=held), \
                mock.patch.object(heavy_gov, "load", return_value=st):
            return selfheal.heavy_can_pause()

    def test_only_a_job_that_causes_the_load_holds_the_loop(self):
        self.assertTrue(self.left([job(1, gov_io=HEAVY_IO)], over_state()))
        self.assertFalse(self.left([job(1, gov_io=use()), job(2)], over_state()))
        nopause = {"heavy-default-1": {"until": time.time() + 60}}
        self.assertFalse(self.left([job(1, gov_io=HEAVY_IO)], over_state(nopause=nopause)))
        self.assertTrue(self.left([job(1, gov_io=use())], over_state(N(mem=30))))


class UseTests(unittest.TestCase):
    """The measurement (harness/heavy_use.py) on fake cgroup and /proc files."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cg = self.root / "heavy-default-1.scope"
        self.ctr = self.root / "system.slice" / "docker-abc.scope"
        self.cg.mkdir()
        self.ctr.mkdir(parents=True)
        self.now, self.bytes = 0.0, 0
        for p in (mock.patch("harness.heavy_io.CG_ROOT", self.root),
                  mock.patch("harness.heavy_io.scope_bytes", side_effect=lambda cg: self.bytes),
                  mock.patch("harness.iomon.cgroup_procs", return_value={7: "x"}),
                  mock.patch("harness.iomon.dev_name", side_effect=lambda d: {"8:0": "sda", "8:3": "sda3",
                                                                              "252:1": "data"}.get(d, "nvme0n1")),
                  mock.patch("harness.iomon.phys_disks",
                             side_effect=lambda n: ["nvme0n1" if n == "nvme0n1" else "sda"]),
                  mock.patch.dict(heavy_use._disks, clear=True)):
            p.start()
            self.addCleanup(p.stop)
        self.u = heavy_use.Use(clock=lambda: self.now)

    def step(self, t, mb=0.0, stall_s=0.0, ios=0, ctr_mb=0, disks=("sda",)):
        self.now, self.bytes = t, int(mb * 1e6)
        (self.cg / "io.pressure").write_text(f"some avg10=0.00 avg60=0.00 avg300=0.00 total={int(stall_s * 1e6)}\n"
                                             f"full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")
        (self.ctr / "io.pressure").write_text("some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")
        line = f"rbytes={ctr_mb * 1000000} wbytes=0 rios={ios} wios=0 dbytes=0 dios=0\n"
        (self.ctr / "io.stat").write_text(f"8:0 {line}252:1 {line}")
        with mock.patch.object(heavy_use, "open_disks", return_value=set(disks)) as od:
            r = self.u.step(self.cg, ["abc"])
        self.scanned = od.called
        return r

    def test_rates_of_scope_and_containers(self):
        self.assertIsNone(self.step(0, mb=5000, stall_s=900, ios=10 ** 6))  # the totals before the start do not count
        self.assertIsNone(self.step(5, mb=5000, stall_s=900, ios=10 ** 6))
        r = self.step(20, mb=5010, stall_s=908, ios=10 ** 6 + 1000)
        self.assertEqual((r["mbs"], r["stall"], r["on"]), (0.5, 40.0, ["sda"]))
        self.assertEqual(r["ctr"]["disks"], {"sda": [0.0, 50.0]})  # the LVM line is not counted again
        json.dumps(r)

    def test_a_quiet_job_is_not_scanned(self):
        self.step(0)
        r = self.step(20)
        self.assertFalse(self.scanned)
        self.assertEqual((r["mbs"], r["stall"], r["on"]), (0.0, 0.0, None))

    def test_a_counter_that_drops_is_no_rate(self):
        self.step(0, mb=900)
        self.assertEqual(self.step(20, mb=100)["mbs"], 0.0)

    def test_open_disks(self):
        d = self.root / "proc" / "7"
        (d / "fdinfo").mkdir(parents=True)
        (d / "ns").mkdir()
        (d / "ns" / "mnt").symlink_to("mnt:[1]")
        (d / "mountinfo").write_text("30 1 252:1 / /mnt/hdd rw - ext4 x rw\n31 1 0:5 / /dev rw - devtmpfs x rw\n")
        (d / "fdinfo" / "0").write_text("pos:\t0\nflags:\t0\nmnt_id:\t31\n")
        (d / "maps").write_text("7f0000000000-7f0000001000 r--p 00000000 103:05 9   /usr/lib/x.so.6\n")
        self.assertEqual(heavy_use.open_disks([7, 8], self.root / "proc"), set())
        (d / "fdinfo" / "5").write_text("pos:\t0\nflags:\t0\nmnt_id:\t30\n")
        self.assertEqual(heavy_use.open_disks([7], self.root / "proc"), {"sda"})
        (d / "maps").write_text("7f0000000000-7f0010000000 r--p 00000000 103:05 9   /models/a b.safetensors\n")
        self.assertEqual(heavy_use.open_disks([7], self.root / "proc"), {"sda", "nvme0n1"})


class AdmitTests(unittest.TestCase):
    def check(self, st, info, mode="compute-bound"):
        with mock.patch.object(heavy_gov, "refresh", return_value=st), \
                mock.patch.object(config, "HEAVY_PROFILE", mode):
            return heavy_gov.admit(info)

    def setUp(self):
        heavy_gov._io_blocked.clear()

    def test_disk_pressure_blocks_only_jobs_of_that_disk(self):
        for st in (over_state(), over_state(N(io=40, sda=(85, 60)))):  # also below the pause level of the disk
            self.assertIn("compute-bound profile", self.check(st, {"prio": "normal", "disk": "hdd"}))
            self.assertIsNone(self.check(st, {"prio": "normal", "disk": "nvme"}))
            self.assertIsNone(self.check(st, {"prio": "normal"}))
            self.assertIsNone(self.check(st, {"prio": "prod", "disk": "hdd"}))
            self.assertIsNone(self.check(st, {"prio": "low", "disk": "hdd", "name": "hold: x"}))

    def test_io_pressure_that_no_disk_explains_blocks_disk_jobs_only(self):
        st = over_state(N(io=70))
        self.assertIsNone(self.check(st, {"prio": "low", "disk_none": True}))
        self.assertIsNone(self.check(st, {"prio": "low"}))
        self.assertIsNotNone(self.check(st, {"prio": "low", "disk": "nvme"}))

    def test_a_disk_job_does_not_wait_for_hours(self):
        st, info = over_state(), {"prio": "normal", "disk": "hdd", "unit": "heavy-hdd-io-1"}
        with mock.patch.object(heavy_gov, "refresh", return_value=st):
            self.assertIsNotNone(heavy_gov.admit(info, now=1000))
            self.assertIsNotNone(heavy_gov.admit(info, now=1000 + P["max_pause_s"] - 1))
            self.assertIsNone(heavy_gov.admit(info, now=1000 + P["max_pause_s"]))

    def test_a_job_stopped_while_paused_waits_for_every_disk_and_with_no_limit(self):  # #2757
        info = {"prio": "low", "unit": "heavy-gpu-1", "gov_requeued": True}
        st = over_state()
        self.assertIsNone(self.check(st, {**info, "gov_requeued": False}))
        self.assertIn("stopped while it was paused", self.check(st, info))
        with mock.patch.object(heavy_gov, "refresh", return_value=st):
            self.assertIsNotNone(heavy_gov.admit(info, now=1000))
            self.assertIsNotNone(heavy_gov.admit(info, now=1000 + 10 * P["max_pause_s"]))
        self.assertIsNotNone(self.check(over_state(N(mem=30)), info))
        st = over_state(N())
        st["watch"]["hot"] = {}
        self.assertIsNone(self.check(st, info))  # calm

    def test_memory_pressure_blocks_every_nonprod_job(self):
        st = over_state(N(mem=30, swap=40))
        self.assertIsNotNone(self.check(st, {"prio": "low", "disk": "nvme"}))
        self.assertIsNotNone(self.check(st, {"prio": "normal"}))
        self.assertIsNone(self.check(st, {"prio": "prod"}))

    def test_a_reason_now_blocks_before_the_hold(self):
        st = over_state(N(mem=30))
        st["track"]["over"] = False
        self.assertIsNotNone(self.check(st, {"prio": "normal"}))
        st = over_state(N(swap=10))  # between the levels, and it was never over
        st["watch"]["hot"] = {}
        self.assertIsNone(self.check(st, {"prio": "normal"}))

    def test_shadow_and_off_never_block(self):
        st = over_state(N(mem=30))
        self.assertIsNone(self.check(st, {"prio": "low"}, mode="shadow"))
        self.assertIsNone(self.check(st, {"prio": "low"}, mode="off"))

    def test_wait_reason(self):
        self.assertEqual(heavy.wait_reason("the node is over", "pressure"), "pressure")


class GovStepTests(unittest.TestCase):
    """Gov.step on a fake scope folder: the job freezes only its own scope; the state file records it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.cg = self.dir / "heavy-default-1.scope"
        self.cg.mkdir()
        (self.cg / "cgroup.freeze").write_text("0")
        for p in (mock.patch.object(heavy, "DIR", self.dir / "heavy"),
                  mock.patch.object(heavy_gov, "_docker", return_value=(0, "")),
                  mock.patch.object(heavy_gov, "_alive", return_value=True),
                  mock.patch("harness.heavy_io.scope_cgroup", return_value=self.cg),
                  mock.patch("harness.heavy_io.scope_bytes", return_value=0),
                  mock.patch.object(heavy_use.Use, "step", return_value=HEAVY_IO)):
            p.start()
            self.addCleanup(p.stop)
        (self.dir / "heavy").mkdir()
        self.unit = "heavy-default-1"
        self.info = {"pid": os.getpid(), "unit": self.unit, "prio": "low", "who": "me", "name": "dummy",
                     "disk": "hdd", "gov": True, "gov_io": HEAVY_IO}

    def put(self, st):
        heavy_gov.state_path().write_text(json.dumps(st))

    def test_pause_then_resume(self):
        g = heavy_gov.Gov(self.unit, self.info)
        self.put(over_state())
        holder = {**self.info, "slot": "default.0", "since": 1, "gov_io_mbs": 7.5}
        with mock.patch.object(heavy, "holders", return_value=[holder]):
            g.step(1, now=time.time())
        self.assertTrue(g.paused)
        self.assertEqual((self.cg / "cgroup.freeze").read_text(), "1")
        st = heavy_gov.load()
        self.assertIn(self.unit, st["paused"])
        self.assertEqual([st["paused"][self.unit][k] for k in ("disk", "disk_none", "io_mbs", "mem")],
                         ["hdd", False, 7.5, False])
        self.assertEqual(st["paused"][self.unit]["io"], HEAVY_IO)
        self.assertTrue(any("paused" in line for line in heavy_gov.status_lines(st)))
        # calm, after min_pause_s and settle_s: it resumes
        st["track"] = {"over": False, "reasons": [], "busy": []}
        st["numbers"]["t"] = time.time() + 1000
        st["paused"][self.unit]["since"] = st["last_action"] = time.time() - 1000
        self.put(st)
        with mock.patch.object(heavy, "holders", return_value=[holder]):
            g.step(1, now=time.time() + 1000)
        self.assertFalse(g.paused)
        self.assertEqual((self.cg / "cgroup.freeze").read_text(), "0")
        self.assertEqual(heavy_gov.load()["paused"], {})
        events = [json.loads(x)["event"] for x in heavy_gov.log_path().read_text().splitlines()]
        self.assertEqual(events, ["pause", "resume"])
        self.assertGreater(heavy_gov.load()["nopause"][self.unit]["until"], time.time() + 1000)

    def test_a_job_with_little_io_is_not_paused(self):
        g, slot = heavy_gov.Gov(self.unit, self.info), mock.Mock()
        self.put(over_state())
        with mock.patch.object(heavy_use.Use, "step", return_value=use()), \
                mock.patch.object(heavy, "holders", return_value=[{**self.info, "slot": "gpu.0", "gov_io": use()}]):
            g.step(1, slot, now=time.time())
        self.assertFalse(g.paused)
        self.assertEqual((self.cg / "cgroup.freeze").read_text(), "0")
        self.assertIn(mock.call({"gov_io": use()}), slot.update.call_args_list)

    # ---- work item 3007: may a job start on freed room of the disk
    def test_disk_not_calm(self):
        from harness import config
        now = time.time()

        def why(rows, disk="hdd", first=100):
            n = {**N(sda=(50, 5)), "t": now}
            w = {"t": now, "from": now - first, "over": {}, "hot": {},
                 "hist": [[now - a, 1, 0, 0, {"sda": ms}] for a, ms in rows]}
            with mock.patch.object(heavy_gov, "refresh", return_value={"numbers": n, "watch": w}), \
                    mock.patch.object(config, "HEAVY_DISK_DEVICES", "nvme=nvme9n9,hdd=sda"):
                return heavy_gov.disk_not_calm(disk)
        self.assertIsNone(why([(90, 80.0), (50, 25.0), (0, 12.0)]))  # the 80 ms are older than 60 s
        self.assertIn("sda mean await 40 ms", why([(50, 80.0), (0, 0.0)]))
        self.assertIn("do not cover", why([(0, 0.0)], first=30))
        self.assertIn("no reading of nvme9n9", why([(0, 0.0)], disk="nvme"))

    # ---- work item 2996: a low job yields its disk
    def yield_setup(self, prio="low", **st):
        from harness import heavy_io
        self.info["prio"] = prio
        self.put({"numbers": N(sda=(80, 40)), "track": {"over": True, "reasons": [], "busy": []}, **st})
        slot = heavy.take_slot("default", {**self.info, "io_mb": 30.0})
        self.addCleanup(slot.release)
        g = heavy_gov.Gov(self.unit, self.info, heavy_io.Throttle(self.unit, "hdd", 30.0, prio))
        g.cg, g.io = self.cg, HEAVY_IO
        return g, slot

    def waiter(self, on=True, **kw):
        heavy._say_wait({"pid": os.getppid(), "who": "w", "name": "check", "prio": "normal", "disk": "hdd",
                         "blocked": "disk", **kw}, "hdd-io", "waits" if on else None)

    def mine(self):
        return next(h for h in heavy.holders() if h.get("unit") == self.unit)

    def frozen(self):
        return (self.cg / "cgroup.freeze").read_text() == "1"

    def test_yield_share_then_pause_in_turns_then_back(self):
        # the governor itself may not pause this job (cooldown), as on 01-01
        g, slot = self.yield_setup(nopause={self.unit: {"until": time.time() + 9000}})
        t = time.time()
        g.yield_step(slot, now=t)
        self.assertNotIn("io_full", self.mine())
        self.waiter()
        g.yield_step(slot, now=t)
        self.assertEqual((self.mine()["io_mb"], self.mine()["io_full"]), (5.0, 30.0))
        self.assertFalse(self.frozen())  # the smaller share alone may let the waiter start
        g.yield_step(slot, now=t + 30)
        self.assertTrue(self.frozen() and g.paused)
        st = heavy_gov.load()
        self.assertEqual(st["paused"][self.unit]["yield"], "hdd")
        self.assertIn("waits for the hdd disk", "\n".join(heavy_gov.status_lines(st)))
        self.assertIsNone(heavy_gov._next(st, P, t + 9000))  # only its own heavy resumes it
        g.step(1, slot, now=t + 200)
        self.assertTrue(self.frozen())
        g.yield_step(slot, now=t + 329)
        self.assertTrue(self.frozen())
        g.yield_step(slot, now=t + 330)  # the pause is bounded: 300 s, then 60 s of run (5 of 30 MB/s)
        self.assertFalse(self.frozen() or g.paused)
        self.assertEqual(heavy_gov.load()["paused"], {})
        g.io = HEAVY_IO
        g.yield_step(slot, now=t + 389)
        self.assertFalse(self.frozen())
        g.yield_step(slot, now=t + 390)
        self.assertTrue(self.frozen())
        self.waiter(on=False)
        g.yield_step(slot, now=t + 395)  # no one waits: it runs at once with its full share
        self.assertFalse(self.frozen())
        self.assertEqual((self.mine()["io_mb"], self.mine()["io_full"], self.mine()["gov_paused"]), (30.0, None, None))

    def test_a_normal_job_does_not_yield(self):
        g, slot = self.yield_setup("normal")
        self.waiter(prio="prod")
        for dt in (0, 60, 600):
            g.yield_step(slot, now=time.time() + dt)
        self.assertFalse(self.frozen())
        self.assertEqual(self.mine()["io_mb"], 30.0)

    def test_yield_switch_off_ends_a_pause(self):
        g, slot = self.yield_setup()
        self.waiter()
        g.yield_step(slot, now=time.time())
        g.yield_step(slot, now=time.time() + 60)
        self.assertTrue(self.frozen())
        with mock.patch.dict(os.environ, {"HEAVY_DISK_YIELD_MB": "0"}):
            g.yield_step(slot, now=time.time() + 65)
            self.assertFalse(self.frozen())
            g.yield_step(slot, now=time.time() + 600)
        self.assertFalse(self.frozen())
        self.assertEqual((self.mine()["io_mb"], self.mine()["io_full"]), (30.0, None))

    def test_yield_without_io_or_with_the_profile_off_changes_only_the_share(self):
        g, slot = self.yield_setup()
        self.waiter()
        g.io = use()
        g.yield_step(slot, now=time.time())
        g.yield_step(slot, now=time.time() + 60)
        self.assertFalse(self.frozen())
        g.io = HEAVY_IO
        with mock.patch.object(config, "HEAVY_PROFILE", "off"):
            g.yield_step(slot, now=time.time() + 60)
        self.assertFalse(self.frozen())
        self.assertEqual(self.mine()["io_mb"], 5.0)

    def test_a_stop_during_a_yield_pause_thaws(self):
        g, slot = self.yield_setup()
        self.waiter()
        g.yield_step(slot, now=time.time())
        g.yield_step(slot, now=time.time() + 60)
        self.assertTrue(self.frozen())
        g.thaw()
        self.assertFalse(self.frozen() or g.yielding)
        self.assertEqual(heavy_gov.load()["paused"], {})

    def test_a_running_job_thaws_a_starved_job_of_older_code(self):
        g = heavy_gov.Gov(self.unit, self.info)
        self.put(over_state(paused={"heavy-gpu-2": {"pid": 2, "since": time.time() - 9000}},
                            gpu_idle={"since": 1, "logged": True}))
        with mock.patch.object(heavy, "gpu_util", return_value=0.0), \
                mock.patch.object(heavy_gov, "thaw_unit") as thaw, \
                mock.patch.object(heavy, "holders", return_value=[]):
            g.step(1, now=time.time())
        thaw.assert_called_once_with("heavy-gpu-2", mock.ANY)
        self.assertTrue(heavy_gov.load()["paused"]["heavy-gpu-2"]["thawed"])

    def test_shadow_logs_only(self):
        g = heavy_gov.Gov(self.unit, self.info)
        self.put(over_state())
        with mock.patch.object(config, "HEAVY_PROFILE", "shadow"), \
                mock.patch.object(heavy, "holders", return_value=[{**self.info, "slot": "default.0"}]):
            g.step(1, now=time.time())
        self.assertFalse(g.paused)
        self.assertEqual((self.cg / "cgroup.freeze").read_text(), "0")
        self.assertTrue(json.loads(heavy_gov.log_path().read_text())["shadow"])

    def test_thaw_before_stop(self):
        g = heavy_gov.Gov(self.unit, self.info)
        self.put(over_state())
        with mock.patch.object(heavy, "holders", return_value=[{**self.info, "slot": "default.0"}]):
            g.step(1, now=time.time())
        g.thaw()
        self.assertEqual((self.cg / "cgroup.freeze").read_text(), "0")
        self.assertEqual(heavy_gov.load()["paused"], {})

    def test_a_paused_job_whose_heavy_died_is_thawed(self):
        st = over_state(paused={self.unit: {"pid": 999999, "since": 1}})
        st["sample"] = {"t": time.time() - 20, "swap": 0, "disks": {}}
        st["numbers"]["t"] = time.time() - 20
        self.put(st)
        with mock.patch.object(heavy_gov, "_alive", return_value=False), \
                mock.patch.object(heavy_gov, "thaw_unit") as thaw, \
                mock.patch.object(pressure, "sample", return_value={"t": time.time(), "swap": 0, "disks": {}}):
            st = heavy_gov.refresh()
        thaw.assert_called_once_with(self.unit, mock.ANY)
        self.assertEqual(st["paused"], {})

    def test_thaw_unit_by_name_only(self):
        root = self.dir / "cg"
        scope = root / "user.slice/user-1.slice/user@1.service/app.slice/heavy-default-7.scope"
        scope.mkdir(parents=True)
        (scope / "cgroup.freeze").write_text("1")
        with mock.patch.object(heavy, "CGROUP_ROOT", root):
            heavy_gov.thaw_unit("discord-agent")  # not a heavy job's name: nothing
            self.assertEqual((scope / "cgroup.freeze").read_text(), "1")
            heavy_gov.thaw_unit("heavy-default-7")
        self.assertEqual((scope / "cgroup.freeze").read_text(), "0")


class FakeDocker:
    """Containers with a fake cgroup folder and fake /proc states; kill and exec change the states as docker does."""

    def __init__(self, root: Path):
        self.root, self.c, self.calls, self.fail = root, {}, [], set()

    def add(self, cid, unit="heavy-default-1", states="SSS", pid_mode="", paused=False, freeze="0"):
        d = self.root / f"system.slice/docker-{cid}.scope"
        d.mkdir(parents=True)
        (d / "cgroup.freeze").write_text(freeze)
        self.c[cid] = {"unit": unit, "st": list(states), "pid_mode": pid_mode, "paused": paused}

    def states(self, cid):
        return list(self.c[cid]["st"]) if cid in self.c else None

    def __call__(self, *a):
        self.calls.append(a)
        if a[0] in self.fail:
            return 1, "it failed"
        if a[0] == "ps":
            unit = next(x for x in a if x.startswith("label=")).split("=", 2)[2]
            want = "status=paused" in a
            return 0, "\n".join(k for k, v in self.c.items() if v["unit"] == unit and v["paused"] == want)
        cid = next((x for x in a if x in self.c), None)
        if cid is None:
            return 1, "no such container"
        c = self.c[cid]
        if a[0] == "inspect":
            return 0, c["pid_mode"] if "PidMode" in a[2] else f"{str(c['paused']).lower()} /n-{cid} {c['unit']}"
        if a[0] == "unpause":
            c["paused"] = False
            return 0, cid
        new = "T" if "STOP" in " ".join(a) else "S"
        which = range(1) if a[0] == "kill" else range(1, len(c["st"]))
        for i in which:
            c["st"][i] = new
        return 0, cid


class ContainerTests(GovStepTests):
    """Work item 2798: SIGSTOP and SIGCONT of the whole container, retries, and the regular check."""

    def setUp(self):
        super().setUp()
        self.d = FakeDocker(self.dir / "cg")
        for p in (mock.patch.object(heavy, "CGROUP_ROOT", self.dir / "cg"),
                  mock.patch.object(heavy_gov, "_docker", side_effect=self.d),
                  mock.patch.object(heavy_gov, "_states", side_effect=self.d.states)):
            p.start()
            self.addCleanup(p.stop)

    def pause(self):
        g = heavy_gov.Gov(self.unit, self.info)
        self.put(over_state())
        with mock.patch.object(heavy, "holders", return_value=[{**self.info, "slot": "default.0"}]):
            g.step(1, now=time.time())
        self.assertTrue(g.paused)
        return g

    def events(self):
        return [json.loads(x)["event"] for x in heavy_gov.log_path().read_text().splitlines()]

    def test_all_processes_stop_and_continue(self):
        self.d.add("a")
        self.d.add("other", unit="heavy-default-2")
        self.d.add("theirs", paused=True)  # someone paused it: it stays paused
        g = self.pause()
        self.assertEqual(self.d.states("a"), ["T"] * 3)
        self.assertEqual(self.d.states("other"), ["S"] * 3)
        self.assertEqual(heavy_gov.load()["paused"][self.unit]["ctrs"], ["a"])
        g.thaw()
        self.assertEqual(self.d.states("a"), ["S"] * 3)
        self.assertTrue(self.d.c["theirs"]["paused"])
        self.assertFalse([c for c in self.d.calls if c[0] in ("pause", "unpause") or "theirs" in c])

    def test_the_ids_are_saved_before_the_first_signal(self):
        self.d.add("a")
        with mock.patch.object(heavy_gov, "_stop_ctr", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.pause()
        self.assertEqual(heavy_gov.load()["paused"][self.unit]["ctrs"], ["a"])

    def test_a_shared_pid_namespace_never_gets_kill_all(self):
        for cid, m in (("a", "host"), ("b", "container:x")):
            self.d.add(cid, pid_mode=m)
        g = self.pause()
        g.thaw()
        self.assertFalse([c for c in self.d.calls if c[0] == "exec"])
        self.assertEqual(self.d.states("a"), ["S"] * 3)
        self.d.fail = {"inspect"}  # the namespace is not known: no signal at all
        self.d.calls.clear()
        self.assertIn("inspect", heavy_gov._signal_ctr("a", "STOP"))
        self.assertEqual([c[0] for c in self.d.calls], ["inspect"])

    def test_a_failed_resume_is_logged_and_tried_again(self):
        self.d.add("a")
        g = self.pause()
        self.d.fail = {"exec"}
        g.thaw()
        self.assertEqual(self.d.states("a"), ["S", "T", "T"])
        st = heavy_gov.load()
        self.assertEqual((st["paused"], st["stuck"]["a"]["unit"]), ({}, self.unit))
        self.d.fail = set()
        heavy_gov.repair_stuck()  # not due yet
        self.assertEqual(self.d.states("a"), ["S", "T", "T"])
        st["stuck"]["a"]["t"] -= heavy_gov.STUCK_RETRY_S
        self.put(st)
        heavy_gov.repair_stuck("heavy-default-2")  # another unit
        self.assertEqual(self.d.states("a"), ["S", "T", "T"])
        heavy_gov.repair_stuck(self.unit)
        self.assertEqual(self.d.states("a"), ["S"] * 3)
        self.assertEqual(heavy_gov.load()["stuck"], {})
        self.assertEqual(self.events(), ["pause", "thaw_failed", "resume", "thaw_repaired"])

    def test_a_stop_that_fails_leaves_the_container_running(self):
        self.d.add("a")
        self.d.fail = {"exec"}  # only PID 1 stops
        g = self.pause()
        self.assertEqual(self.d.states("a"), ["S"] * 3)
        rec = json.loads(heavy_gov.log_path().read_text().splitlines()[-1])
        self.assertIn("it runs on", rec["ctr_errors"]["a"])
        self.assertEqual(heavy_gov.load()["stuck"], {})
        g.thaw()

    def test_a_container_that_uses_cpu_is_not_reported(self):
        self.d.add("a", unit="", freeze="1")
        seen, f = {}, self.dir / "cg/system.slice/docker-a.scope/cpu.stat"
        for n, want in ((1, 0), (2, 0), (2, 1)):
            f.write_text(f"usage_usec {n}\nuser_usec 0\n")
            now = seen.get("a", {}).get("now", 1000) + 120 * n
            out = heavy_gov.check_containers(seen, now + (120 if want else 0))
            self.assertEqual(len(out), want)

    def test_a_container_that_ended_is_not_stuck(self):
        self.d.add("a")
        g = self.pause()
        del self.d.c["a"]
        g.thaw()
        self.assertEqual(heavy_gov.load().get("stuck"), {})

    def test_the_check_continues_the_containers_of_a_dead_heavy(self):
        self.d.add("a")
        self.pause()
        self.assertEqual(heavy_gov.check_containers({}), [])  # heavy lives: it stays paused
        self.assertEqual(self.d.states("a"), ["T"] * 3)
        with mock.patch.object(heavy_gov, "_alive", return_value=False):
            self.assertEqual(heavy_gov.check_containers({}), [])
        self.assertEqual(self.d.states("a"), ["S"] * 3)
        self.assertEqual(heavy_gov.load()["paused"], {})

    def test_a_record_of_older_code_is_unpaused(self):
        self.d.add("a", paused=True)
        self.put({"paused": {self.unit: {"pid": 1}}})
        heavy_gov.thaw_unit(self.unit)
        self.assertFalse(self.d.c["a"]["paused"])

    def test_a_stop_signal_during_the_pause_does_not_block(self):
        self.d.add("a")
        g = heavy_gov.Gov(self.unit, self.info)
        self.put(over_state())
        real = heavy_gov._stop_ctr

        def stop(cid):
            real(cid)
            g.thaw()  # as heavy's SIGTERM handler, while step holds the lock

        with mock.patch.object(heavy, "holders", return_value=[{**self.info, "slot": "default.0"}]), \
                mock.patch.object(heavy_gov, "_stop_ctr", side_effect=stop):
            g.step(1, now=time.time())
        self.assertFalse(g.paused)
        self.assertEqual(self.d.states("a"), ["S"] * 3)
        self.assertIsNone(heavy_gov._lock.owner)

    def test_the_check_reports_a_frozen_container_once(self):
        self.d.add("bad", unit="", freeze="1")
        self.d.add("theirs", unit="", freeze="1", paused=True)
        self.d.add("old", unit="heavy-default-7", freeze="1")  # an older heavy keeps this job paused
        self.d.add("fine", unit="")
        self.put({"paused": {"heavy-default-7": {"pid": 7}}})
        seen = {}
        self.assertEqual(heavy_gov.check_containers(seen, 1000), [])
        self.assertEqual(heavy_gov.check_containers(seen, 1000 + heavy_gov.FROZEN_S - 1), [])
        out = heavy_gov.check_containers(seen, 1000 + heavy_gov.FROZEN_S)
        self.assertEqual([x["cid"] for x in out], ["bad"])
        self.assertIn("cgroup.freeze", out[0]["text"])
        self.assertEqual(heavy_gov.check_containers(seen, 9000), [])
        (self.dir / "cg/system.slice/docker-bad.scope/cgroup.freeze").write_text("0")
        heavy_gov.check_containers(seen, 9100)
        self.assertNotIn("bad", seen)
        self.assertEqual(self.events(), ["container_hangs", "container_ok"])

    def test_states_from_proc(self):
        mock.patch.stopall()
        proc, cg = self.dir / "proc", self.dir / "cg/system.slice/docker-x.scope"
        for pid, s in ((5, "T"), (6, "S")):
            (proc / str(pid)).mkdir(parents=True)
            (proc / str(pid) / "stat").write_text(f"{pid} (a) b) {s} 1 2")
        cg.mkdir(parents=True)
        (cg / "cgroup.procs").write_text("5\n6\n7\n")
        with mock.patch.object(heavy, "CGROUP_ROOT", self.dir / "cg"):
            self.assertEqual(heavy_gov._states("x", proc), ["T", "S"])
            self.assertIsNone(heavy_gov._states("gone", proc))


class WaitSlotTests(unittest.TestCase):
    def test_a_job_waits_for_the_profile_and_gives_up(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(heavy, "DIR", Path(d)), \
                mock.patch.object(heavy, "gate", return_value=None), \
                mock.patch.object(heavy, "room", return_value=None), \
                mock.patch.object(heavy_gov, "admit", return_value="the node is over the compute-bound profile"):
            waits = {}
            slot = heavy._wait_slot("default", {"pid": os.getpid(), "unit": "heavy-default-1"}, "1G", 0.0, False,
                                    "normal", None, waits)
        self.assertIsNone(slot)
        self.assertEqual(waits["last_reason"], "pressure")


class NodeCliTests(unittest.TestCase):
    """pressure run (remote Linux nodes): pause the job's process group while over, resume when calm."""

    def test_run_pauses_and_resumes(self):
        seq = iter([N(), N(io=80), N(io=80), N()] + [N()] * 1000)
        env = {f"PRESSURE_{k}": "0" for k in ("OVER_HOLD_S", "RESUME_HOLD_S", "SETTLE_S", "MIN_PAUSE_S", "SAMPLE_S")}
        sigs = []
        real_killpg = os.killpg

        def killpg(pgid, sig):
            sigs.append(sig)
            real_killpg(pgid, sig)

        with mock.patch.dict(os.environ, env), mock.patch.object(pressure, "numbers", side_effect=lambda a, b: next(seq)), \
                mock.patch.object(pressure.time, "sleep"), mock.patch.object(pressure.os, "killpg", side_effect=killpg), \
                mock.patch.object(pressure, "_say") as say:
            rc = pressure.run_main(["sh", "-c", "sleep 1; exit 4"], poll=0.05)
        self.assertEqual(rc, 4)
        import signal
        self.assertEqual(sigs[:2], [signal.SIGSTOP, signal.SIGCONT])
        said = " ".join(c.args[0] for c in say.call_args_list)
        self.assertIn("PAUSED", said)
        self.assertIn("RESUMED", said)

    def test_check_exit_code(self):
        with mock.patch.object(pressure, "numbers", return_value=N(mem=50)), mock.patch.object(pressure.time, "sleep"), \
                mock.patch("builtins.print"):
            self.assertEqual(pressure.check_main(), pressure.OVER_RC)
        with mock.patch.object(pressure, "numbers", return_value=N()), mock.patch.object(pressure.time, "sleep"), \
                mock.patch("builtins.print"):
            self.assertEqual(pressure.check_main(), 0)


if __name__ == "__main__":
    unittest.main()
