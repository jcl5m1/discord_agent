"""heavy pressure governor and node pressure profile (work item 2676: harness/pressure.py, harness/heavy_gov.py).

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

from harness import config, heavy, heavy_gov, pressure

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
    return {"numbers": n, "track": tr, "paused": {}, **kw}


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
        s = pressure.track(s, N(io=20), P, 100)  # between the levels: still over, no reason now
        self.assertTrue(s["over"])
        self.assertEqual(s["reasons"], [])
        s = pressure.track(s, N(io=10), P, 200)
        self.assertTrue(s["over"])  # calm must hold resume_hold_s
        s = pressure.track(s, N(io=20), P, 300)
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
    def test_never_prod_holds_old_heavy_or_colab(self):
        held = [job(1, prio="prod"), job(2, name="hold: big x"), {**job(3), "gov": False},
                {**job(4), "slot": "colab.0"}, {**job(5), "unit": "discord-agent"}, job(6, disk="hdd")]
        self.assertEqual([h["pid"] for h in heavy_gov.candidates(held, over_state())], [6])

    def test_disk_attribution(self):
        held = [job(1, disk="hdd"), job(2, disk="nvme"), job(3, disk_none=True, gov_io_mbs=50),
                job(4, gov_io_mbs=5.0), job(5, gov_io_mbs=0.1), job(6)]
        self.assertEqual({h["pid"] for h in heavy_gov.candidates(held, over_state())}, {1, 4})

    def test_memory_pressure_takes_every_job(self):
        held = [job(1, disk="hdd"), job(2, disk="nvme"), job(3)]
        st = over_state(N(mem=30))
        self.assertEqual({h["pid"] for h in heavy_gov.candidates(held, st)}, {1, 2, 3})

    def test_order_lowest_rank_then_newest(self):
        held = [job(1, prio="normal", since=1), job(2, prio="low", since=1), job(3, prio="low", since=5),
                job(4, prio="normal", since=9, first=True)]
        st = over_state(N(mem=30))
        self.assertEqual([h["pid"] for h in heavy_gov.candidates(held, st)], [3, 2, 1, 4])


class DecideTests(unittest.TestCase):
    def test_only_the_first_candidate_pauses_and_settle(self):
        held = [job(1, prio="low", disk="hdd"), job(2, disk="hdd")]
        st = over_state()
        self.assertEqual(heavy_gov.decide("heavy-default-1", st, held, P, 1000)[0], "pause")
        self.assertIsNone(heavy_gov.decide("heavy-default-2", st, held, P, 1000)[0])
        st["last_action"] = 1000 - P["settle_s"] + 1
        self.assertEqual(heavy_gov.decide("heavy-default-1", st, held, P, 1000), (None, "settle"))

    def test_no_pause_between_the_levels(self):
        st = over_state()
        st["track"]["reasons"] = []
        self.assertEqual(heavy_gov.decide("heavy-default-1", st, [job(1, disk="hdd")], P, 1000)[1], "not over")

    def test_resume_order_min_pause_and_over(self):
        st = over_state()
        st["track"]["over"] = False
        st["paused"] = {"heavy-default-1": {"pid": 1, "since": 900, "prio": "low"},
                        "heavy-default-2": {"pid": 2, "since": 1050, "prio": "normal"}}
        self.assertEqual(heavy_gov.decide("heavy-default-2", st, [], P, 1100)[1], "min pause (70 s left)")
        self.assertEqual(heavy_gov.decide("heavy-default-2", st, [], P, 1100 + P["min_pause_s"])[0], "resume")
        self.assertEqual(heavy_gov.decide("heavy-default-1", st, [], P, 1100 + P["min_pause_s"])[1],
                         "another job resumes first")
        st["track"]["over"] = True
        act, why = heavy_gov.decide("heavy-default-2", st, [], P, 5000)  # a record of an older heavy
        self.assertIsNone(act)
        self.assertIn("before work item 2723", why)


class ResumeWhileOverTests(unittest.TestCase):
    """Work item 2723: only disks that the job does not use are still busy (gx10, 12-30 13:30 UTC)."""

    SDA = (100, 60)

    def setUp(self):
        self.t = 10000.0
        self.st = {"paused": {}}

    def read(self, seconds=10, old_code=False, **kw):
        """Readings each 10 s with these numbers, through the real hysteresis."""
        for _ in range(int(seconds // 10)):
            self.t += 10
            n = {**N(**kw), "t": self.t}
            self.st.update(numbers=n, track=pressure.track(self.st.get("track") or {}, n, P, self.t))
            if not old_code:
                heavy_gov._note_holds(self.st, P)

    def pause(self, pid, **kw):
        rec = {"pid": pid, "since": self.t, "prio": "normal", "disk": None, "disk_none": False, "io_mbs": None, **kw}
        self.st["paused"][f"heavy-default-{pid}"] = rec
        self.st["last_action"] = self.t

    def decide(self, pid, held=()):
        return heavy_gov.decide(f"heavy-default-{pid}", self.st, list(held), P, self.t)

    def test_gx10_disk_none_resumes_while_sda_stays_busy(self):
        self.read(60, io=70, swap=48, sda=self.SDA)
        me = job(1, disk_none=True)
        self.assertEqual(self.decide(1, [me])[0], "pause")
        self.pause(1, disk_none=True)
        self.read(170, io=70, swap=0, sda=self.SDA)
        act, why = self.decide(1)
        self.assertIsNone(act)
        self.assertIn("swap (calm in 10 s", why)
        self.read(10, io=70, swap=0, sda=self.SDA)
        act, why = self.decide(1)
        self.assertEqual(act, "resume")
        self.assertIn("only disk sda", why)
        self.assertTrue(self.st["track"]["over"])

    def test_no_flapping(self):
        self.read(60, io=70, swap=48, sda=self.SDA)
        self.pause(1, disk_none=True)
        self.read(170, io=70, sda=self.SDA)
        self.read(10, io=70, swap=10, sda=self.SDA)  # below the pause level, above the resume level
        self.read(170, io=70, sda=self.SDA)
        self.assertIsNone(self.decide(1)[0])  # the hold started again
        self.read(10, io=70, sda=self.SDA)
        self.assertEqual(self.decide(1)[0], "resume")
        self.st["paused"].clear()
        self.read(120, io=70, sda=self.SDA)
        self.read(10, io=60, sda=(50, 5))  # the disk dips, avg60 is still high: the disk explains it
        self.assertIsNone(self.decide(1, [job(1, disk_none=True)])[0])
        self.read(10, io=70, mem=7, sda=self.SDA)
        self.pause(1, disk_none=True)
        self.read(120, io=70, sda=self.SDA)
        self.assertIn("memory pressure", self.decide(1)[1])

    def test_a_new_swap_reason_enters_while_the_node_stays_over(self):
        self.read(300, io=70, sda=self.SDA)
        self.assertIsNone(self.decide(1, [job(1, disk_none=True)])[0])
        self.read(10, io=70, swap=48, sda=self.SDA)
        self.assertEqual(self.decide(1, [job(1, disk_none=True)])[0], "pause")

    def test_a_job_on_the_busy_disk_waits_for_that_disk_only(self):
        self.read(60, io=70, sda=self.SDA, nvme0n1=self.SDA)
        self.pause(1, disk="hdd")
        self.pause(2, disk="nvme")
        self.read(300, io=70, sda=self.SDA)
        self.assertIn("it uses disk sda", self.decide(1)[1])
        self.assertEqual(self.decide(2)[0], "resume")
        self.read(170, io=70, nvme0n1=self.SDA)
        self.assertIsNone(self.decide(1)[0])  # sda must be calm for resume_hold_s
        self.read(10, io=70, nvme0n1=self.SDA)
        self.assertEqual(self.decide(1)[0], "resume")

    def test_order_skips_jobs_that_may_not_resume(self):
        self.read(60, io=70, swap=48, sda=self.SDA)
        self.pause(1, disk="hdd", prio="normal", first=True)
        self.st["paused"]["heavy-default-4"] = {"pid": 4, "since": 1, "prio": "normal", "first": True}  # older heavy
        self.pause(2, disk_none=True, prio="low")
        self.pause(3, disk="nvme", prio="normal")
        self.read(180, io=70, sda=self.SDA)
        self.assertIsNone(self.decide(1)[0])
        self.assertIsNone(self.decide(4)[0])
        self.assertEqual(self.decide(2), (None, "another job resumes first"))
        self.assertEqual(self.decide(3)[0], "resume")

    def test_a_job_without_disk_uses_the_rate_before_the_pause(self):
        self.read(60, io=70, swap=48, sda=self.SDA)
        self.pause(1, io_mbs=50.0)
        self.pause(2, io_mbs=None)
        self.pause(3, io_mbs=0.1)
        self.read(300, io=70, sda=self.SDA)
        self.assertIn("50 MB/s before the pause", self.decide(1)[1])
        self.assertIn("not known", self.decide(2)[1])
        self.assertEqual(self.decide(3)[0], "resume")

    def test_io_pressure_that_no_disk_explains_keeps_it_paused(self):
        self.read(60, io=70, swap=48)
        self.pause(1, disk_none=True)
        self.read(400, io=70)
        self.assertIn("no disk explains", self.decide(1)[1])

    def test_mixed_code(self):
        self.read(60, io=70, swap=48, sda=self.SDA, old_code=True)
        self.pause(1, disk_none=True)
        self.read(170, io=70, sda=self.SDA)  # no holds yet: they start at the first reading
        self.assertIn("do not cover", self.decide(1)[1])
        self.read(20, io=70, sda=self.SDA)
        self.assertEqual(self.decide(1)[0], "resume")
        self.read(60, io=70, swap=48, sda=self.SDA, old_code=True)  # readings that no new process saw
        self.read(10, io=70, sda=self.SDA)
        self.assertIn("do not cover", self.decide(1)[1])
        json.dumps(self.st)

    def test_status_says_why_it_is_still_paused(self):
        self.t = time.time() - 360
        self.read(60, io=70, swap=48, sda=self.SDA)
        self.pause(1, disk="hdd")
        self.pause(2, disk_none=True)
        self.read(300, io=70, sda=self.SDA)
        text = "\n".join(heavy_gov.status_lines(self.st))
        self.assertIn("still paused: over: it uses disk sda", text)
        self.assertIn("still paused: it resumes at its next poll", text)


class AdmitTests(unittest.TestCase):
    def check(self, st, info, mode="compute-bound"):
        with mock.patch.object(heavy_gov, "refresh", return_value=st), \
                mock.patch.object(config, "HEAVY_PROFILE", mode):
            return heavy_gov.admit(info)

    def test_disk_pressure_blocks_only_jobs_of_that_disk(self):
        st = over_state()
        self.assertIn("compute-bound profile", self.check(st, {"prio": "normal", "disk": "hdd"}))
        self.assertIsNone(self.check(st, {"prio": "normal", "disk": "nvme"}))
        self.assertIsNone(self.check(st, {"prio": "normal"}))
        self.assertIsNone(self.check(st, {"prio": "prod", "disk": "hdd"}))
        self.assertIsNone(self.check(st, {"prio": "low", "disk": "hdd", "name": "hold: x"}))

    def test_memory_pressure_blocks_every_nonprod_job(self):
        st = over_state(N(mem=30, swap=40))
        self.assertIsNotNone(self.check(st, {"prio": "low", "disk": "nvme"}))
        self.assertIsNotNone(self.check(st, {"prio": "normal"}))
        self.assertIsNone(self.check(st, {"prio": "prod"}))

    def test_a_reason_now_blocks_before_the_hold(self):
        st = over_state(N(mem=30))
        st["track"]["over"] = False
        self.assertIsNotNone(self.check(st, {"prio": "normal"}))
        st["track"]["reasons"] = []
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
                  mock.patch.object(heavy_gov, "_docker", return_value=[]),
                  mock.patch.object(heavy_gov, "_alive", return_value=True),
                  mock.patch("harness.heavy_io.scope_cgroup", return_value=self.cg),
                  mock.patch("harness.heavy_io.scope_bytes", return_value=0)):
            p.start()
            self.addCleanup(p.stop)
        (self.dir / "heavy").mkdir()
        self.unit = "heavy-default-1"
        self.info = {"pid": os.getpid(), "unit": self.unit, "prio": "low", "who": "me", "name": "dummy",
                     "disk": "hdd", "gov": True}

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
        self.assertEqual([st["paused"][self.unit][k] for k in ("disk", "disk_none", "io_mbs")], ["hdd", False, 7.5])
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
        thaw.assert_called_once_with(self.unit)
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
