"""heavy disk IO budget (work item 2535, harness/heavy_io.py): admission, rate measurement, throttle decision.

Only fakes: no real disk load, no real cgroup freeze.

    .venv/bin/python -m unittest tests.test_heavy_io
"""

import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from harness import config, heavy, heavy_io

ROOT = Path(__file__).resolve().parent.parent


def setUpModule():
    env = mock.patch.dict(os.environ)
    env.start()
    unittest.addModuleCleanup(env.stop)
    for k in [k for k in os.environ if k.startswith("HEAVY_")]:
        del os.environ[k]
    files = mock.patch.object(heavy, "override_file", return_value=ROOT / "tests" / "absent-overrides.json")
    files.start()
    unittest.addModuleCleanup(files.stop)
    # work item 2676: no real pressure profile (the machine's IO pressure would keep the test jobs waiting)
    prof = mock.patch.object(config, "HEAVY_PROFILE", "off")
    prof.start()
    unittest.addModuleCleanup(prof.stop)
    for p in (mock.patch.object(config, "HEAVY_RAM_ADMIT", "off"),
              mock.patch.object(config, "HEAVY_DISK_MODE", "on"),
              mock.patch.object(config, "HEAVY_DISK_BUDGET", "nvme=200,hdd=60"),
              mock.patch.object(config, "HEAVY_DISK_JOB_MB", "nvme=100,hdd=30"),
              mock.patch.object(config, "HEAVY_DISK_CLASSES", "hdd-io=hdd,video-decode=nvme"),
              mock.patch.object(config, "HEAVY_DISK_DEVICES", "nvme=nvme0n1,hdd=sda")):
        p.start()
        unittest.addModuleCleanup(p.stop)


class FakeBusy:
    def __init__(self, pct=None):
        self.v = pct

    def pct(self, disk):
        return self.v


def holder(cls, pid, **kw):
    return {"slot": f"{cls}.0", "pid": pid, "who": f"w{pid}", "name": f"job{pid}", **kw}


class SettingsTests(unittest.TestCase):
    def test_job_disk_flag_class_default_and_none(self):
        self.assertEqual(heavy_io.job_disk("default", "hdd"), "hdd")
        self.assertEqual(heavy_io.job_disk("hdd-io", None), "hdd")
        self.assertEqual(heavy_io.job_disk("video-decode", None), "nvme")
        self.assertIsNone(heavy_io.job_disk("hdd-io", "none"))
        self.assertIsNone(heavy_io.job_disk("default", None))
        with self.assertRaises(ValueError):
            heavy_io.job_disk("default", "floppy")

    def test_io_class_is_one_slot_on_nvme_by_default(self):
        # #2661: big copies run one at a time inside the NVMe budget; HEAVY_SLOTS and --disk still decide.
        with mock.patch.object(config, "HEAVY_DISK_CLASSES", "hdd-io=hdd,video-decode=nvme,io=nvme"):
            self.assertEqual(heavy_io.job_disk(heavy.IO_CLASS, None), "nvme")
            self.assertEqual(heavy_io.job_disk(heavy.IO_CLASS, "hdd"), "hdd")
            self.assertIsNone(heavy_io.job_disk(heavy.IO_CLASS, "none"))
        with mock.patch.object(config, "HEAVY_SLOTS", "default=3"):
            self.assertEqual(heavy.slots()["io"], 1)
            self.assertEqual(heavy.slots()["hdd-io"], 1)
        with mock.patch.object(config, "HEAVY_SLOTS", "io=2,default=3"):
            self.assertEqual(heavy.slots()["io"], 2)

    def test_config_default_disk_classes_name_io(self):
        src = (ROOT / "harness" / "config.py").read_text()
        self.assertIn('HEAVY_DISK_CLASSES: str = "hdd-io=hdd,video-decode=nvme,io=nvme"', src)

    def test_share_default_and_flag(self):
        self.assertEqual(heavy_io.share("hdd"), 30)
        self.assertEqual(heavy_io.share("hdd", 45), 45)
        self.assertEqual(heavy_io.share("nvme", None), 100)

    def test_env_wins_over_config(self):
        with mock.patch.dict(os.environ, {"HEAVY_DISK_BUDGET": "hdd=80", "HEAVY_DISK_MODE": "admit"}):
            self.assertEqual(heavy_io.budgets(), {"hdd": 80.0})
            self.assertEqual(heavy_io.mode(), "admit")

    def test_docker_flags(self):
        self.assertEqual(heavy_io.docker_flags("hdd", 30),
                         "--device-read-bps /dev/sda:30mb --device-write-bps /dev/sda:30mb")
        self.assertEqual(heavy_io.docker_flags("tape", 30), "")


class AdmitTests(unittest.TestCase):
    """The budget admit and wait rules (heavy_io.room)."""

    def room(self, own=30, held=(), waiters=(), busy=None, psi=None, ok=False, info=None):
        with mock.patch.object(heavy_io, "psi_some", return_value=psi):
            return heavy_io.room("hdd", own, info or {"pid": 1, "prio": "normal"}, FakeBusy(busy), list(held),
                                 list(waiters), pressure_ok=ok)

    def test_fits_in_the_budget(self):
        self.assertEqual(self.room(held=[holder("default", 2, disk="hdd", io_mb=30)]), (None, None))

    def test_waits_when_the_budget_is_full(self):
        held = [holder("default", 2, disk="hdd", io_mb=30), holder("hdd-io", 3)]  # the hdd-io holder: 30 by default
        why, kind = self.room(held=held)
        self.assertEqual(kind, "budget")
        self.assertIn("60 of 60 MB/s", why)
        self.assertIn("w3 (job3) 30", why)

    def test_a_job_alone_on_its_disk_always_fits(self):
        self.assertEqual(self.room(own=500), (None, None))

    def test_other_disks_and_own_slot_do_not_count(self):
        held = [holder("video-decode", 2), holder("default", 1, disk="hdd", io_mb=60),
                holder("hdd-io", 4, disk=None)]  # --disk none
        self.assertEqual(self.room(own=60, held=held), (None, None))

    def test_higher_rank_waiter_goes_first(self):
        w = {"pid": 9, "disk": "hdd", "blocked": "disk", "prio": "prod", "who": "p", "name": "upload"}
        why, kind = self.room(waiters=[w])
        self.assertEqual(kind, "prio")
        self.assertEqual(self.room(waiters=[w], info={"pid": 1, "prio": "prod"}), (None, None))
        self.assertEqual(self.room(waiters=[{**w, "disk": "nvme"}]), (None, None))

    def test_pressure_waits_until_the_wait_limit(self):
        self.assertEqual(self.room(psi=55)[1], "pressure")
        self.assertEqual(self.room(busy=95)[1], "pressure")
        self.assertEqual(self.room(busy=50, psi=10), (None, None))
        self.assertEqual(self.room(psi=55, ok=True), (None, None))
        self.assertEqual(self.room(psi=55, busy=20), (None, None))  # the stall is on another disk
        self.assertEqual(self.room(psi=55, busy=60)[1], "pressure")
        self.assertEqual(self.room(psi=55, info={"pid": 1, "prio": "prod"}), (None, None))  # prod: the budget only

    def test_mode_off_admits_all(self):
        with mock.patch.dict(os.environ, {"HEAVY_DISK_MODE": "off"}):
            self.assertEqual(self.room(psi=99, held=[holder("hdd-io", 2, io_mb=60)]), (None, None))

    def test_allowance_is_the_unused_budget(self):
        self.assertEqual(heavy_io.allowance("hdd", 30, held=[]), 60)
        self.assertEqual(heavy_io.allowance("hdd", 30, held=[holder("default", 2, disk="hdd", io_mb=40)]), 30)
        self.assertEqual(heavy_io.allowance("hdd", 30, held=[holder("default", 2, disk="hdd", io_mb=20)]), 40)


class WaitTests(unittest.TestCase):
    """The disk budget in heavy's wait loop and in heavy.Lease, with slot files in a temporary folder."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        for p in (mock.patch.object(heavy, "DIR", self.data / "heavy"),
                  mock.patch.object(config, "DATA_DIR", self.data),
                  mock.patch.object(config, "HEAVY_SLOTS", "hdd-io=1,default=3"),
                  mock.patch.object(heavy_io, "psi_some", return_value=None),
                  mock.patch.object(heavy_io.Busy, "pct", return_value=None)):
            p.start()
            self.addCleanup(p.stop)

    def test_run_waits_for_the_disk_budget_then_gives_up(self):
        held = heavy.take_slot("default", {"who": "other", "cmd": "rsync", "pid": 2, "disk": "hdd", "io_mb": 50})
        self.addCleanup(held.release)
        f = self.data / "giveup.json"
        with mock.patch.object(heavy, "POLL", 0.05), mock.patch.object(heavy, "sweep", return_value=[]), \
                mock.patch.dict(os.environ, {"HEAVY_GIVEUP_FILE": str(f)}):
            rc = heavy.run("default", ["true"], "64M", "0", None, max_wait=0.2, force=False, name="t", disk="hdd")
        self.assertEqual(rc, 75)
        g = json.loads(f.read_text())
        self.assertEqual(g["reason"], "disk")
        self.assertIn("the hdd disk budget is in use: 50 of 60 MB/s", g["why"])

    def test_force_skips_the_pressure_not_the_budget(self):
        info = {"pid": os.getpid(), "who": "me", "cmd": "x", "prio": "normal", "disk": "hdd", "io_mb": 30}
        with mock.patch.object(heavy_io, "psi_some", return_value=90.0):
            slot = heavy._wait_slot("default", info, "64M", 0.1, True, "normal", None, disk="hdd")
        self.assertIsNotNone(slot)
        (h,) = heavy.holders("default")
        self.assertEqual((h["disk"], h["io_mb"]), ("hdd", 30))
        slot.update({"io_mbs": 12.5, "io_frozen": 0.3})
        self.assertEqual(heavy.holders("default")[0]["io_mbs"], 12.5)
        lines = "\n".join(heavy_io.status_lines(busy=FakeBusy(40)))
        self.assertIn("hdd (sda): 30 of 60 MB/s in use, 40 % busy", lines)
        self.assertIn("share 30 MB/s, measured 12.5 MB/s, frozen 30%", lines)
        other = {**info, "pid": 2, "io_mb": 40}
        self.assertIsNone(heavy._wait_slot("default", other, "64M", 0.1, True, "normal", None, disk="hdd"))
        slot.release()

    def test_lease_with_a_disk_waits_for_the_budget(self):
        t = [0.0]

        def sleep(s):
            t[0] += s
        held = heavy.take_slot("default", {"who": "other", "pid": 2, "disk": "hdd", "io_mb": 40})
        self.addCleanup(held.release)
        b = heavy.Lease("hdd-io", "copy", max_wait_s=6, poll_s=5, disk="hdd", clock=lambda: t[0], sleep=sleep)
        self.assertFalse(b.take())
        self.assertIn("the hdd disk budget is in use", b.why)
        held.release()
        self.assertTrue(b.take())
        self.assertEqual(heavy.holders("hdd-io")[0]["io_mb"], 30)
        b.release()


class YieldTests(unittest.TestCase):
    """Work item 2996: a low job yields its disk while a job of a higher priority waits for it."""
    LOW = {"slot": "default.1", "pid": 2, "who": "w2", "name": "index", "prio": "low", "disk": "hdd", "io_mb": 30.0}

    def w(self, **kw):
        return {"pid": 9, "who": "w9", "name": "check", "disk": "hdd", "blocked": "disk", "prio": "normal", **kw}

    def share(self, waiters=(), now=30.0, prio="low", held=(), full=30.0):
        s, w = heavy_io.yield_share("hdd", full, now, prio, 2, list(held), list(waiters))
        return s, w and w["pid"]

    def test_low_yields_while_a_higher_priority_waits(self):
        self.assertEqual(self.share([self.w()]), (5.0, 9))
        self.assertEqual(self.share([self.w(prio="prod")]), (5.0, 9))
        self.assertEqual(self.share([self.w()], full=3.0, now=3.0), (3.0, 9))  # its share is below the floor

    def test_no_yield_for_other_waiters(self):
        for w in (self.w(prio="low"), self.w(prio="low", first=True), self.w(disk="nvme"), self.w(blocked="slot"),
                  self.w(blocked="pressure", why="non-prod jobs start when it is calm")):  # it waits for memory
            self.assertEqual(self.share([w]), (30.0, None))

    def test_a_waiter_of_the_pressure_profile_counts(self):
        from harness import heavy_gov, pressure
        n = {"t": time.time(), "io_psi": 1.0, "mem_psi": 0.0, "swap_mbs": 0.0,
             "disks": {"sda": {"busy": 95.0, "await_ms": 50.0, "iops": 9.0}}}
        st = {"numbers": n, "track": {"over": True}, "watch": {"t": n["t"], "from": 0, "over": {}, "hist": [],
                                                               "hot": {"disk:sda": n["t"]}}}
        with mock.patch.object(config, "HEAVY_PROFILE", "compute-bound"), \
                mock.patch.object(heavy_gov, "refresh", return_value=st):  # the real text of heavy_gov.admit
            why = heavy_gov.admit({"pid": 9, "prio": "normal", "disk": "hdd"})
        self.assertIn(pressure.DEFAULT_PROFILE, why)
        self.assertEqual(self.share([self.w(blocked="pressure", why=why)]), (5.0, 9))

    def test_normal_and_prod_are_not_shrunk(self):
        for prio in ("normal", "prod", None):
            self.assertEqual(self.share([self.w(prio="prod")], prio=prio), (30.0, None))

    def test_the_share_comes_back_as_far_as_the_budget_allows(self):
        self.assertEqual(self.share(now=5.0), (30.0, None))
        h = [holder("default", 3, disk="hdd", io_mb=40)]
        self.assertEqual(self.share(now=5.0, held=h), (20.0, None))
        self.assertEqual(self.share(now=5.0, held=h * 2), (5.0, None))
        self.assertEqual(self.share(now=30.0, held=h * 2), (30.0, None))  # it never yielded: no change

    def test_switch_off(self):
        for v in ("0", "off"):
            with mock.patch.dict(os.environ, {"HEAVY_DISK_YIELD_MB": v}):
                self.assertEqual(self.share([self.w()]), (30.0, None))
                self.assertEqual(self.share([self.w()], now=5.0), (30.0, None))

    def test_admission(self):
        def room(info, *held):
            return heavy_io.room("hdd", 30, info, FakeBusy(), list(held), [], pressure_ok=True)[1]
        normal, low = {"pid": 1, "prio": "normal"}, {"pid": 1, "prio": "low"}
        n = holder("default", 3, prio="normal", disk="hdd", io_mb=30)
        yields = {**self.LOW, "io_mb": 5.0, "io_full": 30.0}
        self.assertEqual(room(normal, n, self.LOW), "budget")  # an old slot file, or a low job before it yields
        self.assertIsNone(room(normal, n, yields))  # 30 + 30: the floor does not keep the normal job out
        self.assertEqual(room(normal, n, n, yields), "budget")
        self.assertEqual(room(low, n, yields), "budget")  # a low job counts the floor
        # a waiting heavy with older code knows only "io_mb": the smaller share lets it in
        old = {k: v for k, v in yields.items() if k != "io_full"}
        self.assertIsNone(room(normal, old))
        self.assertIsNone(room(normal, {k: v for k, v in self.LOW.items() if k != "io_mb"}))  # the default share

    def test_status_says_who_yields_and_why(self):
        h = {**self.LOW, "io_mb": 5.0, "io_full": 30.0, "io_yield": "the normal job w9 (check) waits for the hdd disk"}
        with mock.patch.object(heavy_io, "psi_some", return_value=None):
            text = "\n".join(heavy_io.status_lines([h], FakeBusy()))
        self.assertIn("share 5 MB/s; YIELDS (full share 30): the normal job w9 (check) waits for the hdd disk", text)


class CountTests(unittest.TestCase):
    """Work item 3007: the counted share of a job from its measured use."""

    def count(self, *parts, own=30.0):
        c = heavy_io.Count(own)
        for rate, s in parts:
            for _ in range(int(s / 5)):
                c.add(rate, 5.0)
        return c

    def test_warm_up_floor_margin_and_limit(self):
        self.assertIsNone(self.count((2, 295)).share())
        self.assertEqual(self.count((2, 300)).share(), 5.0)
        self.assertEqual(self.count((8, 300)).share(), 12.0)
        self.assertEqual(self.count((25, 300)).share(), 30.0)
        self.assertEqual(self.count((1, 300), own=2.0).share(), 2.0)  # never over the declared share

    def test_peak_of_ten_minutes(self):
        self.assertEqual(self.count((12, 60), (1, 540)).share(), 18.0)
        self.assertEqual(self.count((12, 60), (1, 660)).share(), 5.0)
        self.assertEqual(self.count((1, 300), (60, 5)).share(), 7.5)  # 5 s at 60 MB/s: smoothed over 1 min

    def test_a_rise_counts_before_the_minute_ends(self):
        c = self.count((1, 600), (30, 20))
        self.assertEqual(c.share(), 15.0)
        for _ in range(8):
            c.add(30, 5.0)
        self.assertEqual(c.share(), 30.0)

    def test_no_io_seen_keeps_the_declared_share(self):
        self.assertIsNone(self.count((0, 3000)).share())
        self.assertEqual(self.count((1, 60), (0, 3000)).share(), 5.0)

    def steps(self, thr, polls, ctrs=None, mbs=2.0, client=False, paused=False):
        """polls of 5 s at mbs MB/s: the last slot fields."""
        cg = Path("/nonexistent/u.scope")
        with mock.patch.object(heavy_io, "scope_cgroup", return_value=cg), \
                mock.patch.object(heavy_io, "docker_client", return_value=client), \
                mock.patch.object(heavy_io, "psi_some", return_value=None), \
                mock.patch.object(heavy, "holders", return_value=[]), \
                mock.patch.object(heavy_io, "scope_bytes", side_effect=lambda c: int(self.bytes)):
            for _ in range(polls):
                self.t += 5.0
                self.bytes += mbs * 5e6
                out = thr.step(1, ctrs or {}, paused)
        return out

    def throttle(self, busy=10, **kw):
        self.t, self.bytes = 0.0, 0.0
        thr = heavy_io.Throttle("u", "hdd", 30, "low", **kw)
        thr.meter, thr.busy = heavy_io.Meter(clock=lambda: self.t), FakeBusy(busy)
        return thr

    def test_step_writes_the_counted_share_and_skips_paused_time(self):
        thr = self.throttle()
        self.assertIsNone(self.steps(thr, 31)["io_count"])
        self.assertIsNone(self.steps(thr, 300, mbs=0, paused=True)["io_count"])
        self.assertIsNone(self.steps(thr, 29)["io_count"])
        self.assertEqual(self.steps(thr, 1)["io_count"], 5.0)
        out = self.steps(thr, 24, mbs=40)  # it wants more on a calm disk: no freeze
        self.assertEqual((out["io_count"], out["io_frozen"]), (30.0, 0.0))

    def test_the_throttled_time_is_taken_out(self):
        thr = self.throttle()
        thr.cg, thr.rate, thr.frac, thr.meter.dt = Path("/nonexistent/u.scope"), 5.0, 0.5, 5.0
        with mock.patch.object(heavy_io, "docker_client", return_value=False):
            for _ in range(60):
                c = thr._counted({}, False)
        self.assertEqual(c, 15.0)  # 5 MB/s while frozen half the time: 10 x 1.5

    def test_no_measure_for_containers_holds_and_the_switch(self):
        self.assertIsNone(self.steps(self.throttle(), 100, client=True)["io_count"])  # docker without a label
        self.assertIsNone(self.steps(self.throttle(), 100, ctrs={"c": {"cpu_s": 1}})["io_count"])  # no io.stat
        self.assertEqual(self.steps(self.throttle(), 100, ctrs={"c": {"read": 0, "written": 0}}, client=True)["io_count"],
                         5.0)
        self.assertIsNone(self.steps(self.throttle(hold=True), 100)["io_count"])
        for v in ("declared", "off"):
            with mock.patch.dict(os.environ, {"HEAVY_DISK_COUNT": v}):
                self.assertIsNone(self.steps(self.throttle(), 100)["io_count"])

    def test_docker_client(self):
        with tempfile.TemporaryDirectory() as d:
            for pid, comm in ((11, "bash"), (12, "docker")):
                Path(d, str(pid)).mkdir()
                Path(d, str(pid), "comm").write_text(comm + "\n")
            with mock.patch.object(heavy_io.iomon, "PROC", Path(d)):
                for pids, want in (((11, 13), False), ((11, 12), True)):
                    with mock.patch.object(heavy_io.iomon, "cgroup_procs", return_value=dict.fromkeys(pids, "/x")):
                        self.assertEqual(heavy_io.docker_client(heavy_io.CG_ROOT / "x"), want)


class LoanTests(unittest.TestCase):
    """Work item 3007: a start on room that the measured use of the running jobs freed."""

    def setUp(self):
        self.a = holder("default", 2, prio="low", disk="hdd", io_mb=30, io_count=5.0)
        self.b = holder("default", 3, prio="low", disk="hdd", io_mb=30, io_count=5.0)

    def room(self, *held, prio="low", busy=10, psi=None, calm=None, ok=True, own=30):
        from harness import heavy_gov
        self.info = {"pid": 1, "prio": prio, "io_loan": 1.0}
        with mock.patch.object(heavy_io, "psi_some", return_value=psi), \
                mock.patch.object(heavy_gov, "disk_not_calm", side_effect=[calm]):
            return heavy_io.room("hdd", own, self.info, FakeBusy(busy), list(held), [], pressure_ok=ok)

    def test_a_job_of_the_same_priority_starts_on_freed_room(self):
        self.assertEqual(self.room(self.a, self.b), (None, None))
        self.assertAlmostEqual(self.info["io_loan"], time.time(), delta=5)
        self.assertEqual(self.room(self.a), (None, None))  # the declared shares fit: no loan
        self.assertNotIn("io_loan", self.info)
        self.assertEqual(self.room(self.a, {**self.b, "io_count": 30.0})[1], "budget")
        self.assertEqual(self.room(self.a, {**self.b, "io_count": None})[1], "budget")  # no measure

    def test_a_busy_disk_gives_no_loan_to_any_priority(self):
        for prio in ("low", "normal", "prod"):  # pressure_ok: after 900 s of waits, or --force
            for kw in ({"busy": 95}, {"busy": 60, "psi": 50}, {"calm": "sda await 80 ms"}):
                why, kind = self.room(self.a, self.b, prio=prio, **kw)
                self.assertEqual(kind, "budget")
                self.assertIn("the disk is not calm", why)
                self.assertNotIn("io_loan", self.info)
        self.assertEqual(self.room(self.a, prio="prod", busy=95), (None, None))  # no loan: as before

    def test_one_loan_at_a_time(self):
        c = holder("default", 4, prio="low", disk="hdd", io_mb=10, io_loan=time.time() - 60)
        why, kind = self.room(self.a, self.b, c, own=10)
        self.assertEqual(kind, "budget")
        self.assertIn("w4 (job4) started on such room 60 s ago", why)
        self.assertEqual(self.room(self.a, self.b, {**c, "io_loan": time.time() - 301}, own=10), (None, None))

    def test_no_reading_no_loan(self):
        from harness import heavy_gov
        with mock.patch.object(heavy_io, "psi_some", return_value=None), \
                mock.patch.object(heavy_gov, "disk_not_calm", side_effect=OSError("x")):
            self.assertEqual(heavy_io.room("hdd", 30, {"pid": 1}, FakeBusy(1), [self.a, self.b], [])[1], "budget")

    def test_switch_and_hand_written_io_mb(self):
        with mock.patch.dict(os.environ, {"HEAVY_DISK_COUNT": "declared"}):
            self.assertEqual(self.room(self.a, self.b)[1], "budget")
        byhand = {**self.a, "io_mb": 5, "io_count": None}  # older code, io_mb changed by hand
        self.assertEqual(self.room(byhand), (None, None))
        self.assertNotIn("io_loan", self.info)
        self.assertEqual(heavy_io.users("hdd", [{**self.a, "io_mb": 3, "io_count": 12.0}])[0]["counted"], 3)

    def test_a_yielding_job_counts_the_smaller_value(self):
        y = {**self.a, "io_mb": 5.0, "io_full": 30.0, "io_count": 20.0}
        self.assertEqual(heavy_io.users("hdd", [y])[0]["counted"], 5.0)
        # back (#2996): the job gets the room that the others do not use
        self.assertEqual(heavy_io.yield_share("hdd", 30, 5.0, "low", 9, [self.a, self.b], [])[0], 30)
        full = [{**h, "io_count": 30.0} for h in (self.a, self.b)]
        self.assertEqual(heavy_io.yield_share("hdd", 30, 5.0, "low", 9, full, [])[0], 5.0)

    def test_the_lender_keeps_its_share_and_the_loan_gives_way(self):
        loan = holder("default", 4, prio="low", disk="hdd", io_mb=30, io_count=30.0, io_loan=1.0)
        busy_b = {**self.b, "io_count": 30.0}
        self.assertEqual(heavy_io.allowance("hdd", 30, [self.a, busy_b, loan], 2, prio="low"), 30)  # a wants it back

        def borrower(*held, prio="low"):
            return heavy_io.allowance("hdd", 30, list(held), 4, loan=True, prio=prio)
        self.assertEqual(borrower(self.a, self.b), 30)
        self.assertEqual(borrower({**self.a, "io_count": 15.0}, busy_b), 15)
        self.assertEqual(borrower({**self.a, "io_count": 30.0}, busy_b), 5)
        self.assertEqual(borrower({**self.a, "io_count": 30.0}, busy_b, prio="normal"), 30)  # it outranks them
        self.assertEqual(borrower(self.a), 30)  # the declared shares fit again
        self.assertEqual(borrower(), 60)

    def test_slot_take_keeps_the_loan_and_status_shows_both_shares(self):
        from harness import heavy_gov
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d) / "heavy"), \
                mock.patch.object(config, "DATA_DIR", Path(d)), \
                mock.patch.object(config, "HEAVY_SLOTS", "hdd-io=1,default=4"), \
                mock.patch.object(heavy_io, "psi_some", return_value=None), \
                mock.patch.object(heavy_io.Busy, "pct", return_value=10.0), \
                mock.patch.object(heavy_gov, "disk_not_calm", return_value=None):
            slots = [heavy.take_slot("default", h) for h in (self.a, self.b)]
            info = {"pid": os.getppid(), "who": "me", "name": "new", "prio": "low", "disk": "hdd", "io_mb": 30}
            slots.append(heavy._wait_slot("default", info, "64M", 0.1, False, "low", None, disk="hdd"))
            lease = heavy.Lease("hdd-io", "copy", disk="hdd", io_mb=10)
            try:
                self.assertIsNotNone(slots[-1])
                mine = next(h for h in heavy.holders() if h["pid"] == os.getppid())
                self.assertAlmostEqual(mine["io_loan"], time.time(), delta=5)
                self.assertFalse(lease.take())  # a second start must wait for the measure
                self.assertIn("its use is measured for 300 s first", lease.why)
                text = "\n".join(heavy_io.status_lines(busy=FakeBusy(10)))
                self.assertIn("hdd (sda): 40 of 60 MB/s in use (declared 90), 10 % busy", text)
                self.assertIn("share 30 MB/s, counted 5 MB/s", text)
                self.assertIn("share 30 MB/s, started on freed room", text)
            finally:
                lease.release()
                for s in slots:
                    if s:
                        s.release()


class MeterTests(unittest.TestCase):
    def test_rate_of_the_scope_sum_and_containers(self):
        t = [0.0]
        m = heavy_io.Meter(clock=lambda: t[0])
        self.assertIsNone(m.rate(0, 0))
        t[0] = 2.0  # the processes read 40 MB, the containers wrote 20 MB
        self.assertAlmostEqual(m.rate(40_000_000, 20_000_000), 30.0)
        t[0] = 3.0  # a process ended outside a reaper of the scope: the sum drops, no negative rate
        self.assertAlmostEqual(m.rate(10_000_000, 21_000_000), 1.0)

    def test_scope_bytes_sums_the_process_files(self):
        with tempfile.TemporaryDirectory() as d:
            for pid, r, w in ((11, 5, 7), (12, 100, 0)):
                Path(d, str(pid)).mkdir()
                Path(d, str(pid), "io").write_text(f"rchar: 9\nread_bytes: {r}\nwrite_bytes: {w}\n")
            with mock.patch.object(heavy_io.iomon, "PROC", Path(d)), \
                    mock.patch.object(heavy_io.iomon, "cgroup_procs", return_value={11: "/x", 12: "/x", 13: "/x"}):
                self.assertEqual(heavy_io.scope_bytes(heavy_io.CG_ROOT / "x"), 112)  # 13: ended, skipped

    def test_busy_pct_between_two_reads(self):
        reads = iter([{"sda": (0, 0, 1000)}, {"sda": (0, 0, 1900)}, {"sda": (0, 0, 2000)}])
        t = [0.0]

        def sleep(s):
            t[0] += s
        b = heavy_io.Busy(stats=lambda: next(reads), clock=lambda: t[0], sleep=sleep)
        self.assertAlmostEqual(b.pct("hdd"), 100.0)  # 900 ms busy in 0.5 s: capped at 100
        t[0] += 1.0
        self.assertAlmostEqual(b.pct("hdd"), 10.0)
        t[0] += 0.01  # the second check of one admission: the same answer, no new read
        self.assertAlmostEqual(b.pct("hdd"), 10.0)
        self.assertIsNone(b.pct("tape"))

    def test_scope_cgroup_only_for_the_own_unit(self):
        self.assertIsNone(heavy_io.scope_cgroup(os.getpid(), "heavy-x-1"))


class ThrottleTests(unittest.TestCase):
    def test_no_freeze_when_not_busy_exempt_or_within(self):
        self.assertEqual(heavy_io.freeze_frac(150, 60, busy=False), 0.0)
        self.assertEqual(heavy_io.freeze_frac(150, 60, busy=True, is_exempt=True), 0.0)
        self.assertEqual(heavy_io.freeze_frac(62, 60, busy=True), 0.0)

    def test_freeze_fraction(self):
        self.assertEqual(heavy_io.freeze_frac(120, 60, busy=True), 0.5)
        # frozen half the time, it measured 60 MB/s: its unthrottled rate is still 120, so it stays at 0.5
        self.assertEqual(heavy_io.freeze_frac(60, 60, busy=True, prev=0.5), 0.5)
        self.assertEqual(heavy_io.freeze_frac(1000, 60, busy=True), 0.8)  # HEAVY_DISK_FREEZE_MAX
        self.assertEqual(heavy_io.freeze_frac(10, 60, busy=True, prev=0.5), 0.0)  # it slowed down by itself

    def test_step_and_duty_cycles_write_cgroup_freeze(self):
        with tempfile.TemporaryDirectory() as d:
            cg = Path(d) / "heavy-default-1.scope"
            cg.mkdir()
            (cg / "cgroup.freeze").write_text("0")
            thr = heavy_io.Throttle("heavy-default-1", "hdd", 30, "normal")
            t = [0.0]
            thr.meter = heavy_io.Meter(clock=lambda: t[0])
            thr.busy = FakeBusy(95)
            byts = iter([0, 120_000_000])
            with mock.patch.object(heavy_io, "scope_cgroup", return_value=cg), \
                    mock.patch.object(heavy_io, "scope_bytes", side_effect=lambda c: next(byts)), \
                    mock.patch.object(heavy_io, "psi_some", return_value=None), \
                    mock.patch.object(heavy, "holders", return_value=[]):
                self.assertEqual(thr.step(1, {}), {"io_mbs": None, "io_frozen": 0.0, "io_count": None})
                t[0] = 1.0
                self.assertEqual(thr.step(1, {}),  # allowance 60 of 60
                                 {"io_mbs": 120.0, "io_frozen": 0.5, "io_count": None})
            writes = []

            class Proc:
                args = ["x"]

                def wait(self, timeout):
                    writes.append((cg / "cgroup.freeze").read_text())
                    raise subprocess.TimeoutExpired("x", timeout)
            with mock.patch.object(heavy_io, "PERIOD_S", 0.02):
                t0 = time.monotonic()
                with self.assertRaises(subprocess.TimeoutExpired):
                    thr.wait(Proc(), 0.1)
                self.assertLess(time.monotonic() - t0, 1.0)
            self.assertTrue(writes and set(writes) == {"0"})  # thawed while it waits for the process
            self.assertEqual((cg / "cgroup.freeze").read_text(), "0")  # thawed at the end
            thr.frac = 0.0
            with self.assertRaises(subprocess.TimeoutExpired):
                thr.wait(Proc(), 0.01)

    def test_prod_and_holds_are_not_frozen(self):
        for thr in (heavy_io.Throttle("u", "hdd", 30, "prod"), heavy_io.Throttle("u", "hdd", 30, "low", hold=True)):
            t = [0.0]
            thr.meter = heavy_io.Meter(clock=lambda: t[0])
            thr.busy = FakeBusy(99)
            byts = iter([0, 500_000_000])
            with mock.patch.object(heavy_io, "scope_cgroup", return_value=Path("/nonexistent/u.scope")), \
                    mock.patch.object(heavy_io, "scope_bytes", side_effect=lambda c: next(byts)), \
                    mock.patch.object(heavy, "holders", return_value=[]):
                thr.step(1, {})
                t[0] = 1.0
                self.assertEqual(thr.step(1, {})["io_frozen"], 0.0)


if __name__ == "__main__":
    unittest.main()
