"""heavy: machine-wide slots, the health gate, the memory limit, stopping with the caller.

    .venv/bin/python -m unittest tests.test_heavy
"""

import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from harness import config, heavy, heavy_io

os.environ.pop("HEAVY_RAM_MAX_FRACTION", None)  # the margin rule in these tests; RamFractionTests set it


def setUpModule():
    """Make the tests independent of the host (#1246): config loads .env into os.environ, and its HEAVY_* settings
    (the GPU build reserve, the #1181 admission, idle-GPU slots) changed what gpu_room and the wait loop do.
    Each test sets the HEAVY_* settings it needs."""
    env = mock.patch.dict(os.environ)
    env.start()
    unittest.addModuleCleanup(env.stop)
    for k in [k for k in os.environ if k.startswith("HEAVY_")]:
        del os.environ[k]
    # nor the machine's data/heavy/overrides.json (#1872); OverrideTests use their own file
    files = mock.patch.object(heavy, "override_file", return_value=ROOT / "tests" / "absent-overrides.json")
    files.start()
    unittest.addModuleCleanup(files.stop)
    # work item 2676: no real pressure profile (the machine's IO pressure would keep the test jobs waiting)
    prof = mock.patch.object(config, "HEAVY_PROFILE", "off")
    prof.start()
    unittest.addModuleCleanup(prof.stop)
    # the old RAM rules in these tests (MeasuredRamTests set HEAVY_RAM_ADMIT); decisions never go to the machine's data
    ram = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(ram.cleanup)
    # work item 2535: no real IO pressure or disk busy % (a class with a default disk checks them); DiskTests set them
    for p in (mock.patch.object(config, "HEAVY_RAM_ADMIT", "off"),
              mock.patch.object(heavy, "ram_dir", return_value=Path(ram.name)),
              mock.patch.object(heavy, "_unified", (False, float("inf"))),  # #2736: not the host's GPU
              mock.patch.object(heavy_io, "psi_some", return_value=None),
              mock.patch.object(heavy_io.Busy, "pct", return_value=None)):
        p.start()
        unittest.addModuleCleanup(p.stop)

ROOT = Path(__file__).resolve().parent.parent
heavy_mod = heavy  # (RunTests has a method named heavy)
HAS_SYSTEMD = shutil.which("systemd-run") and subprocess.run(
    ["systemctl", "--user", "show-environment"], capture_output=True).returncode == 0

# heavy in a child process, isolated from the machine (#1717): its own data folder (no live health gate, holds, waiters
# or slots of other test runs), no .env and no HEAVY_* settings, and no sweep of the machine's real scopes.
_CHILD = ("import sys; from pathlib import Path; from harness import config, heavy; "
          "config.HEAVY_PROFILE = 'off'; config.DATA_DIR = Path(sys.argv[1]); heavy.DIR = config.DATA_DIR / 'heavy'; "
          "heavy.LOG = heavy.DIR / 'jobs.jsonl'; heavy.sweep = lambda: []; sys.exit(heavy.main(sys.argv[2:]))")


def isolated_heavy(test: unittest.TestCase, *args: str) -> subprocess.Popen:
    """heavy --class test-heavy ARGS in a child, with a temporary data folder; killed at the end of the test."""
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    env = {k: v for k, v in os.environ.items() if not k.startswith("HEAVY_")}
    env.update(HARNESS_NO_DOTENV="1", PYTHONPATH=str(ROOT))
    p = subprocess.Popen([sys.executable, "-c", _CHILD, tmp.name, "--class", "test-heavy", *args],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, cwd=ROOT)
    test.addCleanup(lambda: p.poll() is None and p.kill())
    return p


def wait_for_scope(test: unittest.TestCase, p: subprocess.Popen) -> str:
    """The unit of p's job once its scope is active. A deadline, not a timing: a loaded machine starts it late."""
    unit, end = f"heavy-test-heavy-{p.pid}", time.monotonic() + 60
    while subprocess.run(["systemctl", "--user", "is-active", f"{unit}.scope"], capture_output=True,
                         text=True).stdout.strip() != "active":
        if p.poll() is not None:
            test.fail(f"heavy exited ({p.returncode}) before the job's scope started: {p.stderr.read()}")
        if time.monotonic() > end:
            test.fail("the job's scope did not start")
        time.sleep(0.1)
    return unit


def heavy_sleep(fn):
    """Replace the sleep of heavy's own code only. heavy.time is the time module: patching heavy.time.sleep also
    replaced the sleep of subprocess.run, so a slow nvidia-smi in heavy.status() called fn again (RecursionError, #1717)."""
    return mock.patch.object(heavy, "time", mock.Mock(wraps=time, sleep=fn))


class SlotAndGateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        for p in (mock.patch.object(heavy, "DIR", self.data / "heavy"),
                  mock.patch.object(config, "DATA_DIR", self.data),
                  mock.patch.object(config, "HEAVY_SLOTS", "video-decode=1,default=2")):
            p.start()
            self.addCleanup(p.stop)

    def test_one_slot_per_class_and_holders(self):
        a = heavy.take_slot("video-decode", {"who": "a", "cmd": "ffmpeg 1"})
        self.assertIsNotNone(a)
        self.assertIsNone(heavy.take_slot("video-decode", {"who": "b"}))
        self.assertEqual([h["who"] for h in heavy.holders("video-decode")], ["a"])
        self.assertIsNotNone(heavy.take_slot("default", {"who": "c"}))  # other classes are free
        a.release()
        self.assertEqual(heavy.holders("video-decode"), [])
        self.assertIsNotNone(heavy.take_slot("video-decode", {"who": "b"}))

    def test_gate_closes_on_memory_warn_and_full_disk(self):
        self.assertIsNone(heavy.gate())
        (self.data / "health.json").write_text(json.dumps({"ts": time.time(), "level": "warn",
                                                           "reasons": ["15% of RAM available"]}))
        self.assertIn("memory warn", heavy.gate())
        (self.data / "health.json").write_text(json.dumps({"ts": time.time() - 3600, "level": "warn"}))
        self.assertIsNone(heavy.gate())  # stale state: ignored
        (self.data / "disk.json").write_text(json.dumps({"ts": time.time(), "level": "full", "pct": 99.9}))
        self.assertIn("disk full", heavy.gate())

    def test_waits_then_gives_up(self):
        held = heavy.take_slot("video-decode", {"who": "other", "cmd": "ffmpeg"})
        self.addCleanup(held.release)
        with mock.patch.object(heavy, "POLL", 0.05), mock.patch.object(heavy, "sweep", return_value=[]):
            rc = heavy.run("video-decode", ["true"], "64M", "0", None, max_wait=0.2, force=False)
        self.assertEqual(rc, 75)

    def test_give_up_file(self):
        """placeframe #2455: with HEAVY_GIVEUP_FILE set, a give-up writes why; without it, no file."""
        held = heavy.take_slot("video-decode", {"who": "other", "cmd": "ffmpeg"})
        self.addCleanup(held.release)
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "sub" / "giveup.json"
            with mock.patch.object(heavy, "POLL", 0.05), mock.patch.object(heavy, "sweep", return_value=[]), \
                    mock.patch.dict(os.environ, {"HEAVY_GIVEUP_FILE": str(f)}):
                rc = heavy.run("video-decode", ["true"], "64M", "0", None, max_wait=0.2, force=False, name="t")
            self.assertEqual(rc, 75)
            g = json.loads(f.read_text())
            self.assertEqual((g["rc"], g["class"], g["name"], g["reason"]), (75, "video-decode", "t", "slot"))
            self.assertIn("slots are in use", g["why"])
            self.assertEqual(list(Path(d, "sub").iterdir()), [f])  # no temporary file left
            env = {k: v for k, v in os.environ.items() if k != "HEAVY_GIVEUP_FILE"}
            f.unlink()
            with mock.patch.object(heavy, "POLL", 0.05), mock.patch.object(heavy, "sweep", return_value=[]), \
                    mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(heavy.run("video-decode", ["true"], "64M", "0", None, max_wait=0.2, force=False), 75)
            self.assertFalse(f.exists())


class InputTests(unittest.TestCase):
    def test_inputs_from_flag_and_arguments(self):
        with tempfile.TemporaryDirectory() as d:
            video = Path(d) / "a.insv"
            video.write_bytes(b"x" * 3000)
            other = Path(d) / "b.insv"
            other.write_bytes(b"x" * 3000)
            folder = Path(d) / "imgs"
            folder.mkdir()
            for i in range(3):
                (folder / f"{i}.jpg").write_bytes(b"j" * 10)
            ins = heavy.inputs(["ffmpeg", "-i", str(video), "-vf", "fps=1", f"--in={other}", "/no/such/file",
                                str(Path(d) / "out.mp4")], [str(folder)])
        self.assertEqual([i["path"] for i in ins], [str(folder), str(video), str(other)])
        self.assertEqual((ins[0]["files"], ins[0]["bytes"]), (3, 30))
        self.assertEqual(ins[1]["bytes"], 3000)
        self.assertEqual(ins[1]["id"], ins[2]["id"])  # same size and first MiB: same content id
        self.assertEqual(len(ins[1]["id"]), 16)

    def test_cgroup_usage_of_a_missing_cgroup_is_empty(self):
        self.assertEqual(heavy._cg_usage(Path("/sys/fs/cgroup/no-such-group")), {})


class SweepTests(unittest.TestCase):
    def test_sweep_stops_only_scopes_whose_heavy_is_gone(self):
        listing = ("heavy-video-decode-111.scope loaded active running x\n"
                   "heavy-gpu-222.scope loaded active running x\nheavy-odd.scope loaded active running x\n")
        alive = {"111": b"python3 /x/bin/heavy --class video-decode", "222": None}

        def read_bytes(self):
            pid = self.parts[2]
            if alive.get(pid) is None:
                raise OSError("gone")
            return alive[pid]

        stopped = []
        with mock.patch.object(heavy.subprocess, "run", return_value=mock.Mock(stdout=listing)), \
                mock.patch.object(heavy.Path, "read_bytes", read_bytes), \
                mock.patch.object(heavy, "_stop_unit", side_effect=lambda u: stopped.append(u) or True), \
                mock.patch("harness.heavy_colab.sweep", return_value=[]):  # a live Colab record must not matter
            heavy.sweep()
        self.assertEqual(stopped, ["heavy-gpu-222"])  # 111's heavy runs; 'odd' isn't heavy's name


class IoTests(unittest.TestCase):
    def test_disk_under_an_lvm_volume_is_not_counted_twice(self):
        with tempfile.TemporaryDirectory() as d:
            cg = Path(d)
            (cg / "io.stat").write_text("252:0 rbytes=1000 wbytes=200 rios=1\n259:5 rbytes=1000 wbytes=200 rios=1\n"
                                        "8:16 rbytes=50 wbytes=0\n")
            with mock.patch.object(heavy, "_under_dm", return_value={"259:5"}):
                use = heavy._cg_usage(cg)
        self.assertEqual((use["read"], use["written"]), (1050, 200))


GIB = 1024 ** 3
HOLD = {"pid": 4242, "who": "map-updater", "name": "hold: big reconstruction 6d515cee (15252 images, up to 21 GiB)"}


class RoomNextToHoldsTests(unittest.TestCase):
    """A big job waits while it would not fit in memory next to the active holds."""

    def test_parse_mem(self):
        self.assertEqual(heavy.parse_mem("5G"), 5 * GIB)
        self.assertEqual(heavy.parse_mem("512M"), 512 * 1024 ** 2)
        self.assertEqual(heavy.parse_mem("1.5G"), int(1.5 * GIB))
        self.assertIsNone(heavy.parse_mem("infinity"))

    def test_one_hold_over_many_slots_counts_once(self):
        hs = heavy.holds([{**HOLD, "slot": f"default.{n}"} for n in range(3)] + [{"who": "a", "name": "job"}])
        self.assertEqual(len(hs), 1)
        self.assertEqual(hs[0]["peak"], 21 * GIB)

    def test_fits(self):
        with mock.patch.dict(os.environ, {"HEAVY_MEM_MARGIN_GIB": "2"}):
            self.assertIsNone(heavy.room("android-emulator", "5G", [HOLD], avail=40 * GIB))  # 5+21 <= 38

    def test_waits_and_says_why(self):
        with mock.patch.dict(os.environ, {"HEAVY_MEM_MARGIN_GIB": "2"}):
            why = heavy.room("android-emulator", "5G", [HOLD], avail=int(4.1 * GIB))
        self.assertIn("big reconstruction 6d515cee holds up to 21 GiB; 4.1 GiB free", why)

    def test_margin_from_env(self):
        with mock.patch.dict(os.environ, {"HEAVY_MEM_MARGIN_GIB": "10"}):
            self.assertIsNotNone(heavy.room("default", "5G", [HOLD], avail=30 * GIB))  # 5+21 > 20
        with mock.patch.dict(os.environ, {"HEAVY_MEM_MARGIN_GIB": "0"}):
            self.assertIsNone(heavy.room("default", "5G", [HOLD], avail=30 * GIB))

    def test_used_memory_of_the_hold_is_subtracted(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "x").mkdir()
            (Path(d) / "x" / "memory.current").write_text(str(16 * GIB))
            with mock.patch.object(heavy, "CGROUP_ROOT", Path(d)):
                hold = {**HOLD, "cgroup": "x"}
                self.assertIsNone(heavy.room("android-emulator", "5G", [hold], avail=13 * GIB))  # 5+5 <= 11
            self.assertIsNotNone(heavy.room("android-emulator", "5G", [HOLD], avail=13 * GIB))

    def test_small_jobs_and_no_hold_are_not_checked(self):
        self.assertIsNone(heavy.room("default", "1G", [HOLD], avail=1 * GIB))
        self.assertIsNone(heavy.room("android-emulator", "5G", [], avail=1 * GIB))
        self.assertIsNone(heavy.room("android-emulator", "5G", [{"who": "a", "name": "ffmpeg"}], avail=GIB))

    def test_small_non_prod_job_waits_for_a_declared_hold(self):  # placeframe #2140
        with mock.patch.dict(os.environ, {"HEAVY_MEM_MARGIN_GIB": "2"}):
            why = heavy.room("gpu", "3.5G", [HOLD], avail=14 * GIB, prio="normal")
            self.assertIn("big reconstruction 6d515cee holds up to 21 GiB", why)
            self.assertIn("big reconstruction 6d515cee", heavy.room("gpu", "3900M", [HOLD], avail=14 * GIB))
            self.assertIsNone(heavy.room("gpu", "3.5G", [HOLD], avail=14 * GIB, prio="prod"))
            self.assertIsNone(heavy.room("gpu", "3.5G", [HOLD], avail=40 * GIB, prio="low"))
            self.assertIsNone(heavy.room("gpu", "1G", [HOLD], avail=14 * GIB, prio="low"))  # below the minimum
            self.assertIsNone(heavy.room("gpu", "3.5G", [], avail=1 * GIB, prio="low"))
            with mock.patch.dict(os.environ, {"HEAVY_RAM_MAX_FRACTION": "0.9"}):  # the margin rule also then
                self.assertIsNotNone(heavy.room("gpu", "3.5G", [HOLD], avail=14 * GIB, prio="low"))
            with mock.patch.dict(os.environ, {"HEAVY_HOLD_SMALL_MIN_GIB": "4"}):
                self.assertIsNone(heavy.room("gpu", "3.5G", [HOLD], avail=14 * GIB, prio="low"))

    def test_no_declared_peak_falls_back_to_big(self):
        hold = {**HOLD, "name": "hold: big reconstruction 6d515cee"}
        self.assertIn("no declared peak", heavy.room("android-emulator", "1G", [hold], avail=100 * GIB))
        self.assertIn("no declared peak", heavy.room("default", "6G", [hold], avail=100 * GIB))
        self.assertIsNone(heavy.room("default", "2G", [hold], avail=100 * GIB))
        self.assertIsNone(heavy.room("default", "6G", [{**hold, "name": "hold: a small build"}], avail=GIB))


class PassHoldTests(unittest.TestCase):
    """placeframe #1119 (demo mode): a "big" hold that lets jobs of some kinds or priorities pass, and blocks a priority."""
    DEMO = {"slot": "demo-hold.0", "pid": 7, "who": "demo", "name": "hold: big demo mode (#1119)",
            "pass_kinds": ["phone", "demo"], "block_prio": ["low"]}

    def test_big_job_waits_unless_its_kind_passes(self):
        self.assertIn("no declared peak", heavy.room("default", "6G", [self.DEMO], avail=100 * GIB))
        self.assertIn("no declared peak", heavy.room("default", "6G", [self.DEMO], avail=100 * GIB, kind="research", prio="prod"))
        self.assertIsNone(heavy.room("default", "6G", [self.DEMO], avail=100 * GIB, kind="phone", prio="prod"))
        self.assertIsNone(heavy.room("default", "6G", [self.DEMO], avail=100 * GIB, kind="demo"))

    def test_pass_prio(self):
        hold = {**self.DEMO, "pass_prio": ["prod"]}
        self.assertIsNone(heavy.room("default", "6G", [hold], avail=100 * GIB, prio="prod"))
        self.assertIsNotNone(heavy.room("default", "6G", [hold], avail=100 * GIB, prio="normal"))

    def test_blocked_prio_waits_also_when_small(self):
        why = heavy.room("default", "1G", [self.DEMO], avail=100 * GIB, prio="low")
        self.assertIn("low jobs wait", why)
        self.assertIsNone(heavy.room("default", "1G", [self.DEMO], avail=100 * GIB, prio="normal"))
        self.assertIsNone(heavy.room("default", "1G", [self.DEMO], avail=100 * GIB, prio="low", kind="phone"))

    def test_other_holds_still_count_for_a_passing_job(self):
        build = {"slot": "gpu.0", "pid": 8, "who": "m", "name": "hold: big reconstruction 6d515cee"}
        self.assertIsNotNone(heavy.room("default", "6G", [self.DEMO, build], avail=100 * GIB, kind="phone"))

    def test_holds_and_status_show_the_lists(self):
        h = heavy.holds([self.DEMO])[0]
        self.assertEqual((h["pass_kinds"], h["pass_prio"], h["block_prio"]), (["phone", "demo"], [], ["low"]))
        with mock.patch.object(heavy, "holders", return_value=[self.DEMO]), \
                mock.patch.object(heavy, "gpu_status", return_value=[]), \
                mock.patch.object(heavy, "gate", return_value=None), \
                mock.patch.object(heavy, "waiting", return_value=[]), \
                mock.patch.object(heavy, "recent_stops", return_value=[]):
            out = heavy.status()
        self.assertIn("passes kinds phone,demo", out)
        self.assertIn("blocks prio low", out)


class ReserveTests(unittest.TestCase):
    """HEAVY_RESERVE: a class with memory that holds cannot take (placeframe #728: the ingest part of an upload)."""

    def test_reserved_class_does_not_count_the_hold(self):
        with mock.patch.object(heavy.config, "HEAVY_RESERVE", "ingest=6"), \
                mock.patch.dict(os.environ, {"HEAVY_MEM_MARGIN_GIB": "2"}):
            self.assertIsNone(heavy.room("ingest", "5G", [HOLD], avail=int(12.5 * GIB)))  # 5 <= 10.5
            self.assertIsNotNone(heavy.room("ml-cpu", "5G", [HOLD], avail=int(12.5 * GIB)))  # 5+21 > 10.5
            why = heavy.room("ingest", "5G", [HOLD], avail=6 * GIB)  # 5 > 4: the free memory still counts
            self.assertIn("in the ingest reserve (6 GiB; holds not counted)", why)

    def test_reserve_is_shared_by_the_class(self):
        running = {"who": "a", "name": "conv", "unit": "heavy-ingest-9", "mem": "5G"}
        with mock.patch.object(heavy.config, "HEAVY_RESERVE", "ingest=6"), \
                mock.patch.object(heavy, "running", lambda held=None: []):
            self.assertIsNotNone(heavy.room("ingest", "5G", [HOLD, running], avail=25 * GIB))  # 5+5 > 6: the hold counts
            self.assertIsNone(heavy.room("ingest", "1G", [HOLD, running], avail=40 * GIB))  # small: not checked

    def test_no_reserve(self):
        with mock.patch.object(heavy.config, "HEAVY_RESERVE", ""):
            self.assertIsNotNone(heavy.room("ingest", "5G", [HOLD], avail=int(12.5 * GIB)))


class RoomNextToRunningJobsTests(unittest.TestCase):
    """A big job also keeps free (--mem - used now) of each running big heavy job (#452)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ctrs = {}
        for p in (mock.patch.object(heavy, "CGROUP_ROOT", self.root),
                  mock.patch.object(heavy, "_containers", lambda: self.ctrs),
                  mock.patch.dict(os.environ, {"HEAVY_MEM_MARGIN_GIB": "2"})):
            p.start()
            self.addCleanup(p.stop)

    def job(self, unit, mem, used=0, ctr_used=None):
        cg = self.root / "user.slice/user-1000.slice/user@1000.service/app.slice" / f"{unit}.scope"
        cg.mkdir(parents=True)
        (cg / "memory.current").write_text(str(int(used)))
        if ctr_used is not None:
            c = self.root / "system.slice" / f"docker-{unit}.scope"
            c.mkdir(parents=True)
            (c / "memory.current").write_text(str(int(ctr_used)))
            self.ctrs[unit] = [f"system.slice/docker-{unit}.scope"]
        return {"pid": 1, "unit": unit, "who": "a", "name": "", "mem": mem}

    def test_a_16g_job_using_10g_keeps_6g(self):
        j = self.job("heavy-gpu-1", "16G", used=GIB, ctr_used=9 * GIB)  # scope + its container
        self.assertEqual([r["used"] for r in heavy.running([j])], [10 * GIB])
        self.assertIsNone(heavy.room("gpu", "8G", [j], avail=16 * GIB))  # 8+6 <= 14
        self.assertIsNotNone(heavy.room("gpu", "8G", [j], avail=int(15.9 * GIB)))

    def test_a_job_over_its_cap_keeps_nothing(self):
        j = self.job("heavy-gpu-1", "8G", used=9 * GIB)
        self.assertIsNone(heavy.room("gpu", "8G", [j], avail=10 * GIB))

    def test_small_running_jobs_keep_nothing_and_small_new_jobs_are_not_checked(self):
        small = self.job("heavy-video-decode-1", "2G")
        self.assertEqual(heavy.running([small]), [])
        self.assertIsNone(heavy.room("gpu", "8G", [small], avail=10 * GIB))
        big = self.job("heavy-gpu-2", "16G")
        self.assertIsNone(heavy.room("default", "1G", [big], avail=GIB))

    def test_with_a_hold_and_the_reason(self):
        j = self.job("heavy-gpu-1", "16G", used=10 * GIB)
        nolimit = self.job("heavy-default-2", "infinity", used=50 * GIB)
        why = heavy.room("ml-cpu", "8G", [j, nolimit, HOLD], avail=36 * GIB)  # 8+6+21 > 34
        self.assertEqual(why, "running heavy-gpu-1 may still use 6.0 GiB, heavy-default-2 has no limit; "
                              "big reconstruction 6d515cee holds up to 21 GiB; 36.0 GiB free, this job needs 8G"
                              " + 6.0 GiB kept for running jobs + 21.0 GiB kept for holds + 2 GiB margin")
        self.assertIsNone(heavy.room("ml-cpu", "8G", [j, nolimit, HOLD], avail=37 * GIB))  # 8+6+21 <= 35


class WaitForHoldTests(unittest.TestCase):
    """run(): the job waits while the hold is active, status says why, and it starts when the hold ends."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        for p in (mock.patch.object(heavy, "DIR", self.data / "heavy"),
                  mock.patch.object(heavy, "LOG", self.data / "heavy" / "jobs.jsonl"),
                  mock.patch.object(config, "DATA_DIR", self.data),
                  mock.patch.object(config, "HEAVY_SLOTS", "android-emulator=1,default=1"),
                  mock.patch.object(heavy, "POLL", 0.05), mock.patch.object(heavy, "sweep", return_value=[]),
                  mock.patch.object(heavy, "mem_available", return_value=int(4.1 * GIB)),
                  mock.patch.object(heavy, "gpu_procs", return_value=None)):  # status(): never the live GPU
            p.start()
            self.addCleanup(p.stop)

    def test_waits_then_gives_up_and_status_says_why(self):
        hold = heavy.take_slot("default", {**HOLD, "pid": os.getpid()})
        self.addCleanup(hold.release)
        seen = []
        real_sleep = time.sleep

        def sleep(s):
            seen.append(heavy.status())
            real_sleep(s)

        with heavy_sleep(sleep), mock.patch("sys.stderr") as err:
            rc = heavy.run("android-emulator", ["true"], "5G", "0", None, max_wait=0.2, force=True)
        self.assertEqual(rc, 75)  # --force does not skip the room rule
        self.assertIn("waits: big reconstruction 6d515cee holds up to 21 GiB; 4.1 GiB free", seen[0])
        printed = "".join(c.args[0] for c in err.write.call_args_list)
        self.assertEqual(printed.count("heavy: waiting:"), 1)  # one line, not one per poll
        self.assertEqual(heavy.waiting(), [])  # the wait file is removed
        self.assertEqual(heavy.holders("android-emulator"), [])  # a waiting job keeps no slot

    def test_admitted_when_the_hold_ends(self):
        hold = heavy.take_slot("default", {**HOLD, "pid": os.getpid()})
        started = []
        ticks = [0]
        real_sleep = time.sleep

        def sleep(s):
            ticks[0] += 1
            if ticks[0] == 3:
                hold.release()
            real_sleep(s)

        def popen(args, **kw):
            started.append(args)
            return mock.Mock(wait=mock.Mock(return_value=0), poll=mock.Mock(return_value=0), pid=1)

        with heavy_sleep(sleep), mock.patch.object(heavy.subprocess, "Popen", popen), \
                mock.patch.object(heavy, "_stop_unit"), mock.patch("sys.stderr"):
            rc = heavy.run("android-emulator", ["true"], "5G", "0", None, max_wait=30, force=False)
        self.assertEqual(rc, 0)
        self.assertEqual(len(started), 1)
        self.assertGreaterEqual(ticks[0], 3)


class GradleTests(unittest.TestCase):
    """gradle_cmd(): Gradle runs without a daemon and Kotlin compiles in process, unless the user chose."""
    FLAGS = ["--no-daemon", "-Pkotlin.compiler.execution.strategy=in-process"]

    def test_gradlew_gets_the_flags(self):
        for exe in ("./gradlew", "/opt/gradle/bin/gradle", "gradlew.bat"):
            self.assertEqual(heavy.gradle_cmd([exe, ":app:testDebugUnitTest"], {}),
                             [exe, ":app:testDebugUnitTest", *self.FLAGS])

    def test_other_commands_unchanged(self):
        for cmd in (["ffmpeg", "-i", "gradlew"], ["python3", "build.py"], ["sh", "-c", "make all"],
                    ["sh", "-c", "cd app && ./gradlew test"], []):
            self.assertEqual(heavy.gradle_cmd(cmd, {}), cmd)

    def test_sh_c_simple_gradle_string(self):
        self.assertEqual(heavy.gradle_cmd(["bash", "-c", "./gradlew test --info"], {}),
                         ["bash", "-c", "./gradlew test --info " + " ".join(self.FLAGS)])

    def test_explicit_choice_in_argv_kept(self):
        self.assertEqual(heavy.gradle_cmd(["./gradlew", "--daemon", "build"], {}),
                         ["./gradlew", "--daemon", "build", self.FLAGS[1]])
        cmd = ["./gradlew", "build", "-Pkotlin.compiler.execution.strategy=daemon"]
        self.assertEqual(heavy.gradle_cmd(cmd, {}), [*cmd, "--no-daemon"])
        cmd = ["./gradlew", "--no-daemon", "-Pkotlin.compiler.execution.strategy=out-of-process"]
        self.assertEqual(heavy.gradle_cmd(cmd, {}), cmd)

    def test_explicit_choice_in_env_kept(self):
        env = {"GRADLE_OPTS": "-Xmx2g -Dorg.gradle.daemon=true",
               "ORG_GRADLE_PROJECT_kotlin.compiler.execution.strategy": "daemon"}
        self.assertEqual(heavy.gradle_cmd(["./gradlew", "build"], env), ["./gradlew", "build"])

    def test_run_passes_the_flags_to_the_scope(self):
        started = []

        def popen(args, **kw):
            started.append(args)
            return mock.Mock(wait=mock.Mock(return_value=0), poll=mock.Mock(return_value=0), pid=1)

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(heavy, "DIR", Path(tmp)), mock.patch.object(heavy, "LOG", Path(tmp) / "j.jsonl"), \
                mock.patch.object(config, "DATA_DIR", Path(tmp)), mock.patch.object(heavy, "sweep", return_value=[]), \
                mock.patch.object(heavy, "room", return_value=None), \
                mock.patch.object(heavy.subprocess, "Popen", popen), mock.patch.object(heavy, "_stop_unit"), \
                mock.patch.dict(os.environ, {"GRADLE_OPTS": ""}):
            rc = heavy.run("default", ["./gradlew", "assemble"], "1G", "0", None, max_wait=5, force=True)
        self.assertEqual(rc, 0)
        self.assertEqual(started[0][-4:], ["./gradlew", "assemble", *self.FLAGS])


class ExitCodeTests(unittest.TestCase):
    def test_signal_kill_is_128_plus_n(self):  # #1879
        self.assertEqual(heavy.exit_code(0), 0)
        self.assertEqual(heavy.exit_code(3), 3)
        self.assertEqual(heavy.exit_code(-signal.SIGKILL), 137)
        self.assertEqual(heavy.exit_code(-signal.SIGTERM), 143)


@unittest.skipUnless(HAS_SYSTEMD, "needs a systemd user session")
class RunTests(unittest.TestCase):
    def heavy(self, *args):
        return isolated_heavy(self, *args)

    def test_memory_limit_stops_the_job_not_the_machine(self):
        p = self.heavy("--mem", "100M", "--swap", "0", "--", sys.executable, "-c",
                       "x = bytearray(400 * 1024 * 1024); print('survived')")
        out, _ = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 128 + signal.SIGKILL)  # the OOM kill, as a shell reports it (#1879)
        self.assertNotIn("survived", out)

    def test_exit_code_of_the_job_comes_through(self):
        """#1879: heavy exits with the job's exit code; a signal kill gives 128 + N (not 256 - N)."""
        p = self.heavy("--mem", "100M", "--", "sh", "-c", "exit 3")
        p.communicate(timeout=60)
        self.assertEqual(p.returncode, 3)
        p = self.heavy("--mem", "100M", "--", "sh", "-c", 'kill -KILL "$$"')
        p.communicate(timeout=60)
        self.assertEqual(p.returncode, 137)

    @unittest.skipUnless(HAS_SYSTEMD and heavy_mod.no_expand(), "systemd-run without --expand-environment (systemd < 254)")
    def test_dollar_in_the_command_stays(self):
        """#1879: systemd-run expanded ${A} (unset in its environment: empty) and $$ in the job's arguments."""
        p = self.heavy("--mem", "100M", "--", "sh", "-c", "A=5; exit ${A}")
        p.communicate(timeout=60)
        self.assertEqual(p.returncode, 5)

    def test_log_has_inputs_and_totals(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "in.bin"
            f.write_bytes(b"y" * 5000)
            log = Path(d) / "jobs.jsonl"
            with mock.patch.object(heavy, "LOG", log), mock.patch.object(heavy, "DIR", Path(d)), \
                    mock.patch.object(heavy, "POLL", 0.2), mock.patch.object(heavy, "gate", return_value=None), \
                    mock.patch.object(heavy, "sweep", return_value=[]):  # never touch the machine's real jobs
                rc = heavy.run("test-heavy", [sys.executable, "-c", "import time; time.sleep(1)", str(f)], "100M",
                               "0", None, max_wait=10, force=True, name="t")
            rec = json.loads(log.read_text().splitlines()[-1])
        self.assertEqual(rc, 0)
        self.assertEqual(rec["inputs"][0]["path"], str(f))
        self.assertEqual(rec["inputs"][0]["bytes"], 5000)
        for k in ("wall_s", "cpu_s", "peak_mib", "read_mib", "written_mib"):  # the old keys stay
            self.assertIn(k, rec)

    def test_a_paused_job_thaws_saves_its_state_and_runs_again(self):
        """#2757: a real frozen scope (own sleep job, own data folder, no GPU): the GPU scheduler stops it as it does
        for a waiter; the job gets its SIGTERM, saves, and heavy runs it again with no back-off."""
        from harness import heavy_gov, heavy_gpu
        with tempfile.TemporaryDirectory() as d:
            saved = Path(d) / "saved"
            child = ("import sys, time; from pathlib import Path; from harness import config, heavy, heavy_gov, heavy_gpu\n"
                     "config.DATA_DIR = Path(sys.argv[1]); heavy.DIR = config.DATA_DIR / 'heavy'\n"
                     "heavy.LOG = heavy.DIR / 'jobs.jsonl'; heavy.sweep = lambda: []; heavy.gate = lambda: None\n"
                     "heavy.room = lambda *a, **k: None; heavy.GPU_CLASSES = ('test-heavy',)\n"
                     "heavy.gpu_free_gib = lambda: 20.0; heavy.gpu_procs = lambda *a: []; heavy.gpu_util = lambda: None\n"
                     "heavy_gpu.start_monitor = lambda: None; config.HEAVY_PROFILE = 'compute-bound'\n"
                     "heavy_gov.admit = lambda info, *a, **k: None\n"
                     "heavy_gov._refresh = lambda st, p, now, *a: {**st, 'numbers': {'t': now}}\n"
                     "saved = Path(sys.argv[1]) / 'saved'\n"
                     "heavy_gov.decide = lambda unit, st, *a: (None, '') if saved.exists() or unit in st.get('paused', {})"
                     " else ('pause', 'test')\n"
                     "sys.exit(heavy.main(sys.argv[2:]))")
            job = f"[ -e {saved} ] && exit 0; trap 'echo saved > {saved}; exit 143' TERM; sleep 300 & wait"
            env = {k: v for k, v in os.environ.items() if not k.startswith("HEAVY_")}
            env.update(HARNESS_NO_DOTENV="1", PYTHONPATH=str(ROOT))
            p = subprocess.Popen([sys.executable, "-c", child, d, "--class", "test-heavy", "--mem", "100M", "--resumable",
                                  "--", "sh", "-c", job], stderr=subprocess.PIPE, text=True, env=env, cwd=ROOT)
            self.addCleanup(lambda: p.poll() is None and p.kill())
            unit, end = wait_for_scope(self, p), time.monotonic() + 60
            with mock.patch.object(heavy, "DIR", Path(d) / "heavy"):
                while not (unit in heavy_gpu._gov_paused() and any(
                        "frozen 1" in (cg / "cgroup.events").read_text() for cg in heavy_gov._scope_dirs(unit))):
                    self.assertLess(time.monotonic(), end, "the job did not freeze")
                    time.sleep(0.1)
                self.assertFalse(saved.exists())
                heavy_gpu.requeue(unit, p.pid, "a test job waited", heavy_gpu.PAUSED_PREEMPT)
                _, err = p.communicate(timeout=90)
                self.assertEqual(heavy_gov.load().get("paused"), {})
            self.assertEqual((p.returncode, saved.read_text()), (0, "saved\n"), err)
            rec = json.loads((Path(d) / "heavy" / "jobs.jsonl").read_text().splitlines()[-1])
        self.assertEqual((rec["preempts"], rec["paused_stops"], rec["preempt_why"]), (1, 1, "a test job waited"))
        self.assertNotIn("backoff", rec.get("waits") or {})
        self.assertNotIn("queue_since", rec)
        self.assertIn("(scenario 18): a test job waited", err)
        self.assertIn("no back-off", err)

    def test_job_stops_with_its_caller(self):
        p = self.heavy("--mem", "100M", "--max-wait", "0", "--", "sh", "-c", "sleep 300 & sleep 300; wait")
        unit = wait_for_scope(self, p) + ".scope"
        p.send_signal(signal.SIGTERM)
        p.wait(timeout=60)
        state = subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True, text=True).stdout
        self.assertNotEqual(state.strip(), "active")


class PriorityTests(unittest.TestCase):
    """placeframe #786: prod jobs first; other jobs do not start while a prod job waits, and yield to it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        for p in (mock.patch.object(heavy, "DIR", self.data / "heavy"),
                  mock.patch.object(heavy, "LOG", self.data / "heavy" / "jobs.jsonl"),
                  mock.patch.object(config, "DATA_DIR", self.data),
                  mock.patch.object(config, "HEAVY_SLOTS", "gpu=1,default=2"),
                  mock.patch.object(heavy, "POLL", 0.05), mock.patch.object(heavy, "sweep", return_value=[]),
                  mock.patch.object(heavy, "gpu_free_gib", return_value=20.0),
                  mock.patch.object(heavy, "gpu_procs", return_value=[]),  # never the live GPU
                  mock.patch.object(heavy, "gpu_util", return_value=None),
                  mock.patch.dict(os.environ, {"HEAVY_YIELD_S": "0.1", "HEAVY_YIELD_BACKOFF_S": "0",
                                               "HEAVY_YIELD_STEADY_S": "0"})):  # back-off: YieldBackoffTests
            p.start()
            self.addCleanup(p.stop)
        self.other = subprocess.Popen(["sleep", "300"])
        self.addCleanup(self.other.wait)
        self.addCleanup(self.other.kill)

    def prod_waits(self, blocked="slot", age=10.0):
        # another live pid (a sleep child) so waiting() keeps the file and ahead() does not skip it as our own
        heavy._say_wait({"pid": self.other.pid, "who": "worker", "name": "phone build", "prio": "prod",
                         "blocked": blocked, "waits_since": time.time() - age if blocked == "slot" else None,
                         "since": time.time() - age}, "gpu", "all 1 gpu slots are in use")

    def prod_done(self):
        heavy._say_wait({"pid": self.other.pid}, "gpu", None)

    def test_prio_from_env_and_default(self):
        self.assertEqual(heavy.prio_name(None), "normal")
        with mock.patch.dict(os.environ, {"HEAVY_PRIO": "prod"}):
            self.assertEqual(heavy.prio_name(None), "prod")
        self.assertEqual(heavy.prio_name("bogus"), "normal")

    def test_lower_prio_waits_behind_a_waiting_prod_job(self):
        self.prod_waits()
        self.assertIn("prod job waits", heavy.ahead("gpu", "normal", pid=os.getpid()))
        self.assertIn("prod job waits", heavy.ahead("gpu", "low", pid=os.getpid()))
        self.assertIsNone(heavy.ahead("gpu", "prod", pid=os.getpid()))
        self.assertIsNone(heavy.ahead("default", "low", pid=os.getpid()))  # another class

    def test_a_first_source_waiter_goes_before_other_prod_jobs(self):
        # placeframe work item 2515 (user 12-29): a waiting phone job (HEAVY_FIRST=1) starts before a 360 prod job
        heavy._say_wait({"pid": self.other.pid, "who": "worker", "name": "phone ingest", "prio": "prod",
                         "first": True, "since": time.time()}, "gpu", "all 1 gpu slots are in use")
        self.assertIn("prod first-source job waits", heavy.ahead("gpu", "prod", pid=os.getpid(), first=False))
        self.assertIsNone(heavy.ahead("gpu", "prod", pid=os.getpid(), first=True))  # another phone job: no order
        with mock.patch.dict(os.environ, {"HEAVY_FIRST": "1"}):
            self.assertIsNone(heavy.ahead("gpu", "prod", pid=os.getpid()))
        self.assertIsNone(heavy.yield_to("gpu", "prod", pid=os.getpid()))  # a running prod job never yields
        self.prod_done()
        self.prod_waits()  # a prod waiter with no mark does not hold back a first-source job
        self.assertIsNone(heavy.ahead("gpu", "prod", pid=os.getpid(), first=True))

    def test_the_first_mark_goes_into_the_wait_info(self):
        with mock.patch.dict(os.environ, {"HEAVY_FIRST": "1"}):
            self.assertTrue(heavy.Lease("gpu", "x", prio="prod").info().get("first"))
        with mock.patch.dict(os.environ, {"HEAVY_FIRST": ""}):
            self.assertNotIn("first", heavy.Lease("gpu", "x", prio="prod").info())

    def test_only_the_newest_non_prod_holder_yields(self):
        with mock.patch.object(config, "HEAVY_SLOTS", "gpu=2"):
            old = heavy.take_slot("gpu", {"pid": 11, "prio": "normal", "since": time.time() - 100})
            new = heavy.take_slot("gpu", {"pid": 12, "prio": "normal", "since": time.time() - 10})
            self.addCleanup(old.release)
            self.addCleanup(new.release)
            self.prod_waits(age=10.0)
            self.assertIsNone(heavy.yield_to("gpu", "normal", pid=11))
            self.assertIsNotNone(heavy.yield_to("gpu", "normal", pid=12))

    def test_yield_only_to_prod_waiting_long_enough_for_a_slot(self):
        self.prod_waits(age=0.0)
        self.assertIsNone(heavy.yield_to("gpu", "normal"))  # not long enough yet
        self.prod_waits(age=10.0)
        self.assertEqual(heavy.yield_to("gpu", "normal")["name"], "phone build")
        self.assertIsNone(heavy.yield_to("gpu", "prod"))  # prod never yields
        self.prod_waits(blocked=None, age=10.0)  # waits for the health gate, not for this job's slot
        self.assertIsNone(heavy.yield_to("gpu", "low"))
        self.prod_waits(blocked="gpu-mem", age=10.0)  # GPU memory: stopping this job may not help; no yield
        self.assertIsNone(heavy.yield_to("gpu", "low"))
        with mock.patch.dict(os.environ, {"HEAVY_YIELD_S": "0"}):
            self.prod_waits(age=10.0)
            self.assertIsNone(heavy.yield_to("gpu", "low"))

    def test_gpu_room(self):
        with mock.patch.object(heavy, "gpu_free_gib", return_value=5.0):
            self.assertIsNone(heavy.gpu_room("gpu", 3.0))  # 3 + 1 margin <= 5
            self.assertIn("GPU memory: 5.0 GiB free", heavy.gpu_room("gpu", 4.5))
            self.assertIsNone(heavy.gpu_room("default", 40.0))  # not a GPU class
        with mock.patch.object(heavy, "gpu_free_gib", return_value=None):
            self.assertIsNone(heavy.gpu_room("gpu", 40.0))  # no nvidia-smi: not blocked

    def test_short_gpu_lane(self):
        """placeframe #1035: person masks (gpu-short) start while long gpu jobs hold every gpu slot; 1 slot by default;
        the GPU memory rule applies to the lane as to gpu."""
        self.assertEqual(heavy.slots()["gpu-short"], 1)  # HEAVY_SLOTS of this test does not name it
        with mock.patch.object(config, "HEAVY_SLOTS", "gpu=1,gpu-short=2"):
            self.assertEqual(heavy.slots()["gpu-short"], 2)
        long_job = heavy.take_slot("gpu", {"pid": 11, "prio": "low", "name": "research build"})
        self.addCleanup(long_job.release)
        self.assertIsNone(heavy.take_slot("gpu", {"pid": 12, "prio": "normal"}))  # the gpu class is full
        mask = heavy.take_slot("gpu-short", {"pid": 13, "prio": "normal", "name": "person masks x"})
        self.assertIsNotNone(mask)
        self.addCleanup(mask.release)
        self.assertIsNone(heavy.take_slot("gpu-short", {"pid": 14, "prio": "normal"}))  # 1 slot
        with mock.patch.object(heavy, "gpu_free_gib", return_value=3.5):
            self.assertIn("GPU memory: 3.5 GiB free", heavy.gpu_room("gpu-short", 3.0))  # 3 + 1 margin > 3.5

    def test_running_job_yields_and_runs_again(self):
        started, polls = [], [0]

        class Proc:
            pid = 1

            def __init__(self):
                self.rc = None

            def wait(self, timeout=None):
                if self.rc is not None:
                    return self.rc
                if len(started) == 1:  # the first run: a prod job comes and waits
                    polls[0] += 1
                    if polls[0] == 2:
                        self_test.prod_waits(age=10.0)
                    raise subprocess.TimeoutExpired("x", timeout)
                self.rc = 0  # the second run ends
                return 0

            def poll(self):
                return self.rc

            @property
            def returncode(self):
                return self.rc

        self_test = self

        def popen(args, **kw):
            started.append(args)
            proc = Proc()
            procs.append(proc)
            return proc

        procs = []
        stops = []

        def stop_unit(unit):
            stops.append(unit)
            if len(started) == 1:  # the yield stops the job
                procs[0].rc = -15
            return True

        sleeps = [0]
        real_sleep = time.sleep

        def sleep(sec):  # the low job waits again behind the prod job; the prod job ends after a few polls
            sleeps[0] += 1
            if len(started) == 1 and sleeps[0] >= 3:
                self.prod_done()
            real_sleep(min(sec, 0.01))

        with mock.patch.object(heavy.subprocess, "Popen", popen), mock.patch.object(heavy, "_stop_unit", stop_unit), \
                heavy_sleep(sleep), mock.patch.object(heavy, "_unit_gone"), \
                mock.patch.object(heavy, "_usage", return_value={}), mock.patch.object(heavy, "_ctr_usage"), \
                mock.patch("sys.stderr") as err:
            rc = heavy.run("gpu", ["true"], "1G", "0", None, max_wait=30, force=False, prio="low")
        self.assertEqual(rc, 0)
        self.assertEqual(len(started), 2)  # ran again after the yield
        self.assertGreaterEqual(sleeps[0], 3)  # ... only after the prod job stopped waiting
        rec = json.loads((self.data / "heavy" / "jobs.jsonl").read_text().splitlines()[-1])
        self.assertEqual((rec["yielded"], rec["prio"]), (1, "low"))
        self.assertIn("yielding the gpu slot", "".join(c.args[0] for c in err.write.call_args_list))


class RamFractionTests(unittest.TestCase):
    """placeframe #786/#485 (user 12-08): all work together under 90 % of the RAM."""
    G = 1024 ** 3

    def room(self, need, used, jobs=(), holds=(), total=30):
        return heavy._room_fraction(0.9, "default", f"{need}G", int(need * self.G), list(jobs), list(holds),
                                    avail=int((total - used) * self.G), total=int(total * self.G))

    def test_admits_when_job_plus_use_fits_under_90_percent(self):
        # the 09:09 case: a 13G job, 13.7 GiB used, nothing reserved beyond: 26.7 <= 27 -> admitted
        self.assertIsNone(self.room(13, 13.7))
        self.assertIn("RAM rule", self.room(13, 14.5))

    def test_reservations_count_when_above_use(self):
        jobs = [{"unit": "heavy-x-1", "limit": int(12 * self.G), "used": int(2 * self.G)}]
        holds = [{"reason": "big build", "peak": int(4 * self.G), "used": 0}]
        self.assertIn("RAM rule", self.room(13, 8, jobs, holds))  # 13 + max(8, 16) = 29 > 27
        self.assertIsNone(self.room(10, 8, jobs, holds))  # 10 + 16 = 26 <= 27
        nolimit = [{"unit": "heavy-x-2", "limit": None, "used": int(5 * self.G)}]
        self.assertIsNone(self.room(13, 10, nolimit))  # a job with no limit counts its use

    def test_fraction_from_env_number_and_toml(self):
        with mock.patch.dict(os.environ, {"HEAVY_RAM_MAX_FRACTION": "0.8"}):
            self.assertEqual(heavy.ram_max_fraction(), 0.8)
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "c.toml"
            f.write_text("[home]\nram_max_fraction = 0.90\n")
            with mock.patch.dict(os.environ, {"HEAVY_RAM_MAX_FRACTION": f"{f}:home.ram_max_fraction"}):
                self.assertEqual(heavy.ram_max_fraction(), 0.9)
            with mock.patch.dict(os.environ, {"HEAVY_RAM_MAX_FRACTION": f"{f}:home.missing"}):
                self.assertIsNone(heavy.ram_max_fraction())  # a broken setting: the margin rule
        with mock.patch.dict(os.environ, {"HEAVY_RAM_MAX_FRACTION": ""}):
            self.assertIsNone(heavy.ram_max_fraction())

    def test_room_uses_the_rule_when_set(self):
        with mock.patch.dict(os.environ, {"HEAVY_RAM_MAX_FRACTION": "0.9"}), \
                mock.patch.object(heavy, "swap_rate", return_value=0.0), \
                mock.patch.object(heavy, "holders", return_value=[]), \
                mock.patch.object(heavy, "mem_total", return_value=30 * self.G):
            self.assertIsNone(heavy.room("default", "13G", held=[], avail=int(16.3 * self.G)))
            self.assertIn("RAM rule", heavy.room("default", "13G", held=[], avail=int(15 * self.G)))
            self.assertIsNone(heavy.room("default", "2G", held=[], avail=1))  # small jobs: not checked


class PagingTests(unittest.TestCase):
    """placeframe #807: a big job waits while the machine pages (swap in + out at or above HEAVY_SWAP_MBS_MAX)."""
    G = 1024 ** 3

    def test_paging_room(self):
        with mock.patch.dict(os.environ, {"HEAVY_SWAP_MBS_MAX": "32"}):
            self.assertIsNone(heavy.paging_room("8G", rate=5.0, avail=10 * self.G))
            self.assertIn("the machine pages", heavy.paging_room("8G", rate=190.0, avail=10 * self.G))
        with mock.patch.dict(os.environ, {"HEAVY_SWAP_MBS_MAX": "0"}):
            self.assertIsNone(heavy.paging_room("8G", rate=190.0, avail=10 * self.G))  # 0: off

    def test_paging_with_much_free_ram_does_not_block(self):
        # #1975, 12-21 01:30: swap-in of old pages + compaction reclaim at 63-95 MB/s, 22 of 30 GiB available,
        # 3 GPU jobs of 7-9G waited 2.5 h and the GPU sat idle
        env = {"HEAVY_SWAP_MBS_MAX": "32", "HEAVY_SWAP_HEADROOM_GIB": "8", "HEAVY_SWAP_WAIT_MAX_S": "1800"}
        with mock.patch.dict(os.environ, env):
            self.assertIsNone(heavy.paging_room("9G", rate=95.0, avail=22 * self.G))  # 13 GiB left
            self.assertIsNone(heavy.paging_room("7G", rate=95.0, avail=15 * self.G))  # 8 GiB left: at the line
            why = heavy.paging_room("9G", rate=95.0, avail=16 * self.G)  # 7 GiB left: waits
            self.assertIn("HEAVY_SWAP_HEADROOM_GIB", why)
            self.assertIn("0 of 30 min", why)
        with mock.patch.dict(os.environ, {**env, "HEAVY_SWAP_HEADROOM_GIB": "0"}):
            self.assertIsNotNone(heavy.paging_room("9G", rate=95.0, avail=22 * self.G))  # 0: headroom off

    def test_paging_wait_is_time_limited(self):
        env = {"HEAVY_SWAP_MBS_MAX": "32", "HEAVY_SWAP_HEADROOM_GIB": "8", "HEAVY_SWAP_WAIT_MAX_S": "1800"}
        with mock.patch.dict(os.environ, env):
            self.assertIsNotNone(heavy.paging_room("9G", rate=190.0, avail=10 * self.G, paging_s=1799))
            self.assertIsNone(heavy.paging_room("9G", rate=190.0, avail=10 * self.G, paging_s=1800))
        with mock.patch.dict(os.environ, {**env, "HEAVY_SWAP_WAIT_MAX_S": "0"}):
            self.assertIsNotNone(heavy.paging_room("9G", rate=190.0, avail=10 * self.G, paging_s=10 ** 6))

    def test_room_passes_paging_time_but_keeps_the_ram_rule(self):
        env = {"HEAVY_RAM_MAX_FRACTION": "0.9", "HEAVY_SWAP_MBS_MAX": "32", "HEAVY_SWAP_HEADROOM_GIB": "8",
               "HEAVY_SWAP_WAIT_MAX_S": "1800"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(heavy, "holders", return_value=[]), \
                mock.patch.object(heavy, "mem_total", return_value=30 * self.G), \
                mock.patch.object(heavy, "swap_rate", return_value=190.0):
            self.assertIn("the machine pages", heavy.room("default", "6G", held=[], avail=10 * self.G))
            self.assertIsNone(heavy.room("default", "6G", held=[], avail=10 * self.G, paging_s=1900))
            # after the paging wait, the RAM rule still applies: 18 + max(26, 0) > 27
            self.assertIn("RAM rule", heavy.room("default", "18G", held=[], avail=4 * self.G, paging_s=1900))

    def test_room_waits_while_paging_with_the_ram_rule(self):
        # the 12-08 02:14 case: 10 GiB available (the services' 16 GiB in swap not counted), swap-out 190 MB/s
        with mock.patch.dict(os.environ, {"HEAVY_RAM_MAX_FRACTION": "0.9", "HEAVY_SWAP_MBS_MAX": "32"}), \
                mock.patch.object(heavy, "holders", return_value=[]), \
                mock.patch.object(heavy, "mem_total", return_value=30 * self.G):
            with mock.patch.object(heavy, "swap_rate", return_value=190.0):
                self.assertIn("the machine pages", heavy.room("default", "6G", held=[], avail=int(10 * self.G)))
                self.assertIsNone(heavy.room("default", "2G", held=[], avail=int(20 * self.G)))  # small: not checked
            with mock.patch.object(heavy, "swap_rate", return_value=3.0):
                self.assertIsNone(heavy.room("default", "6G", held=[], avail=int(20 * self.G)))
        with mock.patch.dict(os.environ, {"HEAVY_RAM_MAX_FRACTION": ""}), \
                mock.patch.object(heavy, "holders", return_value=[]), \
                mock.patch.object(heavy, "swap_rate", return_value=190.0):
            self.assertIsNone(heavy.room("default", "6G", held=[], avail=int(20 * self.G)))  # margin rule: unchanged

    def test_swap_rate_from_vmstat(self):
        pages = iter([1000, 1000 + 25600])  # 25,600 pages of 4 KiB in 1 s: about 105 MB/s
        with mock.patch.object(heavy, "_swap_pages", side_effect=lambda: next(pages)), \
                mock.patch.object(heavy, "_swap_last", None), \
                mock.patch.object(heavy.os, "sysconf", return_value=4096), \
                mock.patch.object(heavy.time, "sleep"), \
                mock.patch.object(heavy.time, "monotonic", side_effect=[100.0, 101.0]):
            self.assertAlmostEqual(heavy.swap_rate(), 104.8576, places=3)
        self.assertIsNotNone(heavy._swap_pages())  # this machine has /proc/vmstat


class MeasuredRamTests(unittest.TestCase):
    """#2102 (user 12-24): admit big jobs by measured free RAM + learned peaks, not by the sum of declared --mem."""
    G = 1024 ** 3

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.peaks = {}
        heavy._ram_last.clear()
        heavy._ram_wait_since.clear()
        for p in (mock.patch.object(heavy, "CGROUP_ROOT", self.root / "cg"),
                  mock.patch.object(heavy, "_containers", lambda: {}),
                  mock.patch.object(heavy, "ram_dir", return_value=self.root / "ram"),
                  mock.patch.object(heavy, "swap_rate", return_value=0.0),
                  mock.patch.object(heavy, "mem_total", return_value=int(30.4 * self.G)),
                  mock.patch("harness.heavy_gpu.peaks", lambda: self.peaks),
                  mock.patch.dict(os.environ, {"HEAVY_RAM_MAX_FRACTION": "0.9"})):
            p.start()
            self.addCleanup(p.stop)

    def read(self, avail, swap_used=0.4, psi=0.5):  # fake /proc/meminfo + /proc/pressure/memory
        return {"MemAvailable": int(avail * self.G), "SwapTotal": 32 * self.G,
                "SwapFree": int(32 * self.G * (1 - swap_used)), "psi_full": psi}

    def job(self, unit, mem, sig, anon_gib=0.0, pid=1):
        cg = self.root / "cg/user.slice/user-1000.slice/user@1000.service/app.slice" / f"{unit}.scope"
        cg.mkdir(parents=True)
        (cg / "memory.stat").write_text(f"anon {int(anon_gib * self.G)}\nfile 999999999\n")
        (cg / "memory.current").write_text(str(int((anon_gib + 1) * self.G)))
        return {"pid": pid, "unit": unit, "who": "a", "name": "", "mem": mem, "sig": sig, "slot": "gpu.0"}

    def room(self, mode, mem, held, avail, sig="gpu:vlm", **kw):
        with mock.patch.dict(os.environ, {"HEAVY_RAM_ADMIT": mode}):
            return heavy.room("gpu", mem, held, avail=int(avail * self.G), info={"pid": 99, "sig": sig, "name": "vlm"},
                              readings=self.read(avail, **kw))

    def test_expected_peak(self):
        c = {**heavy.ram_cfg(), "factor": 1.2, "nohist_cap": 0.0}
        self.peaks["gpu:a"] = {"ram_all": [1024, 5120, 2048]}  # MiB: the max of the runs counts
        self.assertEqual(heavy.ram_expect("gpu:a", "13G", c)[0], int(6 * self.G))
        self.assertEqual(heavy.ram_expect("gpu:a", "4G", c), (4 * self.G, "learned peak 5.0 GiB x 1.2, at most --mem 4G"))
        self.assertEqual(heavy.ram_expect("gpu:new", "13G", c), (13 * self.G, "no history: --mem 13G"))
        self.assertEqual(heavy.ram_expect("gpu:new", "infinity", c)[0], heavy.parse_mem(config.HEAVY_MEM))
        self.assertEqual(heavy.ram_expect("gpu:new", "13G", {**c, "nohist_cap": 8})[0], 8 * self.G)

    def test_the_1906_case_old_rule_waits_new_rule_admits(self):
        # #1906 shadow day: 15 of 30.4 GiB used, but the declared --mem of running jobs filled the 90 % cap
        self.peaks.update({"gpu:vlm": {"ram_all": [1200]}, "gpu:ocr": {"ram_all": [1700]}, "gpu:seg": {"ram_all": [1130]}})
        held = [self.job("heavy-gpu-1", "13G", "gpu:ocr", 1.6, pid=1), self.job("heavy-gpu-2", "13G", "gpu:seg", 1.1, pid=2)]
        self.assertIn("RAM rule", self.room("off", "13G", held, avail=15.4))  # 13 + max(15, 26) > 27.4
        self.assertIsNone(self.room("on", "13G", held, avail=15.4))  # 1.44 <= 15.4 - 4 - 0.6

    def test_floor_and_jobs_that_have_not_reached_their_peak(self):
        self.peaks.update({"gpu:vlm": {"ram_all": [4096]}, "gpu:big": {"ram_all": [8192]}})
        new = [self.job("heavy-gpu-1", "16G", "gpu:big", anon_gib=0.5)]  # started, 0.5 of its 9.6 GiB yet
        why = self.room("on", "13G", new, avail=18)  # 4.8 <= 18 - 4 - 9.1 = 4.9: fits
        self.assertIsNone(why)
        why = self.room("on", "13G", new, avail=17.5)  # 4.8 > 17.5 - 4 - 9.1 = 4.4
        self.assertIn("RAM (measured, #2102): this job needs 4.8 GiB (learned peak 4.0 GiB x 1.2)", why)
        self.assertIn("4 floor (HEAVY_RAM_FLOOR_GIB) - 9.1 for running jobs to reach their peaks (heavy-gpu-1 9.1)", why)
        self.assertEqual(heavy.wait_reason(why, None), "ram")
        with mock.patch.dict(os.environ, {"HEAVY_RAM_FLOOR_GIB": "6"}):
            self.assertIsNotNone(self.room("on", "13G", new, avail=18))
        no_hist = [self.job("heavy-gpu-2", "13G", "gpu:unknown", anon_gib=1.0, pid=2)]
        with mock.patch.dict(os.environ, {"HEAVY_RAM_NOHIST_FALLBACK_GIB": "0"}):  # before #2141: its full --mem
            self.assertIsNotNone(self.room("on", "13G", no_hist, avail=20))  # 4.8 > 20 - 4 - 12
            self.assertIsNone(self.room("on", "13G", no_hist, avail=21))
        self.assertIsNone(self.room("on", "13G", no_hist, avail=10))  # #2141: max(1 + 1, 2) - 1 = 1 pending

    def test_running_job_without_history_keeps_its_use_plus_a_margin(self):  # #2141
        c = heavy.ram_cfg()
        self.assertEqual(heavy.ram_expect("gpu:new", "13G", c, used=int(0.2 * self.G))[0], 2 * self.G)  # fallback
        self.assertEqual(heavy.ram_expect("gpu:new", "13G", c, used=5 * self.G)[0], 6 * self.G)  # used + 1
        self.assertEqual(heavy.ram_expect("gpu:new", "13G", c, used=12.5 * self.G)[0], 13 * self.G)  # at most --mem
        self.assertEqual(heavy.ram_expect("gpu:new", "13G", c)[0], 13 * self.G)  # a new job: its --mem
        self.peaks["gpu:new"] = {"ram_all": [8192]}  # history wins over the use now
        self.assertEqual(heavy.ram_expect("gpu:new", "13G", c, used=self.G)[0], int(9.6 * self.G))

    def test_script_history_for_an_argument_variant(self):  # #2141: devs1.sh ft 3 vs devs1.sh c_G4 7
        from harness import heavy_gpu
        a = heavy_gpu.coarse_signature("gpu", "bash /home/u/x/devs1.sh ft 3")
        self.assertEqual(a, heavy_gpu.coarse_signature("gpu", "bash /home/u/x/devs1.sh c_G4 7"))
        self.assertEqual(a, "gpu:~/home/u/x/devs#.sh")
        self.assertEqual(heavy_gpu.coarse_signature("ml-cpu", "/v/.venv/bin/python -m eval.real_eval --game x"),
                         "ml-cpu:~-m eval.real_eval")
        self.assertEqual(heavy_gpu.coarse_signature("io", "/usr/bin/ionice -c3 /v/bin/python3 -u ops/s.py --x 1"),
                         "io:~ops/s.py")
        self.assertIsNone(heavy_gpu.coarse_signature("gpu", ""))
        self.peaks[a] = {"ram_all": [2048]}
        c = heavy.ram_cfg()
        b, src = heavy.ram_expect("gpu:devs1 c_g#", "3900M", c, coarse=a)
        self.assertEqual((b, src), (int(2.4 * self.G), "learned peak of the script 2.0 GiB x 1.2"))
        self.peaks["gpu:devs1 c_g#"] = {"ram_all": [1024]}  # the exact signature wins
        self.assertEqual(heavy.ram_expect("gpu:devs1 c_g#", "3900M", c, coarse=a)[0], int(1.2 * self.G))

    def test_declared_holds_and_holds_without_peak_still_count(self):
        self.peaks["gpu:vlm"] = {"ram_all": [2048]}
        self.assertIn("for holds", self.room("on", "8G", [HOLD], avail=25))  # 2.4 > 25 - 4 - 21
        self.assertIsNone(self.room("on", "8G", [HOLD], avail=28))
        big = {"pid": 7, "who": "x", "name": "hold: big build"}
        self.assertIn("no declared peak", self.room("on", "8G", [big], avail=28))

    def test_pressure_and_swap_stop_admission(self):
        self.peaks["gpu:vlm"] = {"ram_all": [1024]}
        why = self.room("on", "8G", [], avail=20, psi=12.0)
        self.assertIn("memory pressure full 12% >= 10% (HEAVY_RAM_PSI_FULL_MAX)", why)
        why = self.room("on", "8G", [], avail=20, swap_used=0.85)
        self.assertIn("swap 85% used", why)
        self.assertEqual(heavy.wait_reason(why, None), "paging")
        self.assertIsNone(self.room("on", "8G", [], avail=20, swap_used=0.7, psi=6.0))  # tonight's levels
        with mock.patch.dict(os.environ, {"HEAVY_RAM_PSI_FULL_MAX": "0"}):
            self.assertIsNone(self.room("on", "8G", [], avail=20, psi=50.0))  # 0: off

    def test_paging_still_applies_in_mode_on(self):
        self.peaks["gpu:vlm"] = {"ram_all": [1024]}
        with mock.patch.object(heavy, "swap_rate", return_value=190.0), \
                mock.patch.dict(os.environ, {"HEAVY_SWAP_MBS_MAX": "32", "HEAVY_SWAP_HEADROOM_GIB": "8"}):
            self.assertIn("the machine pages", self.room("on", "8G", [], avail=10))

    def test_small_jobs_are_checked_in_mode_on_only(self):  # #2141
        self.assertIsNone(self.room("off", "2G", [], avail=1))
        self.assertIsNone(self.room("shadow", "2G", [], avail=1))  # the old rule decides
        self.assertIn("this job needs 2.0 GiB", self.room("on", "2G", [], avail=1))
        self.assertIsNone(self.room("on", "400M", [], avail=1))  # below HEAVY_RAM_MIN_GIB: always
        self.assertIsNone(self.room("on", "2G", [], avail=7))

    def test_the_10_54_incident_small_jobs_next_to_a_build_hold(self):  # #2141, 12-25 10:54 PST
        hold = {"pid": 5, "who": "pf", "name": "hold: reconstruct 1e94e1a0 (up to 12 GiB)", "peak_gib": 12}
        self.peaks["gpu:vlm"] = {"ram_all": [2400]}  # a devs1.sh eval: 2.8 GiB expected
        why = self.room("on", "3900M", [hold], avail=14)  # 2.8 > 14 - 4 - 12
        self.assertIn("- 12.0 for holds", why)
        self.assertIsNone(self.room("on", "3900M", [hold], avail=19))
        with mock.patch.dict(os.environ, {"HEAVY_RAM_ADMIT": "on"}):  # prod: MemAvailable - floor only
            self.assertIsNone(heavy.room("gpu", "3900M", [hold], avail=int(14 * self.G), prio="prod",
                                         info={"pid": 98, "sig": "gpu:vlm"}, readings=self.read(14)))

    def test_wait_limit(self):  # #2141, #2221: after HEAVY_RAM_WAIT_MAX_MIN the running jobs still count
        self.peaks.update({"gpu:vlm": {"ram_all": [2048]}, "gpu:big": {"ram_all": [8192]}})
        held = [self.job("heavy-gpu-1", "16G", "gpu:big", anon_gib=0.5)]  # 9.1 pending
        self.assertIsNotNone(self.room("on", "8G", held, avail=12))  # 2.4 > 12 - 4 - 9.1
        with mock.patch.object(heavy.time, "time", return_value=time.time() + 31 * 60):
            self.assertIsNotNone(self.room("on", "8G", held, avail=12))  # still 2.4 > 12 - 4 - 9.1
            self.assertIsNone(self.room("on", "8G", held, avail=16))  # 2.4 <= 16 - 4 - 9.1 (no hold: as the room)
        heavy._ram_wait_since.clear()
        with mock.patch.dict(os.environ, {"HEAVY_RAM_WAIT_MAX_MIN": "0"}):
            self.assertIsNotNone(self.room("on", "8G", held, avail=15))
            with mock.patch.object(heavy.time, "time", return_value=time.time() + 31 * 60):
                self.assertIsNotNone(self.room("on", "8G", held, avail=15))  # 0: no limit

    def test_wait_limit_counts_running_jobs_the_04_17_case(self):  # #2221, 12-26 04:17 PST
        # Two "signage vlm" GPU jobs (3.4 GiB each) waited > 2 h. Running jobs still needed 5-11 GiB to reach their
        # peaks; MemAvailable was 10 GiB. The #2141 wait limit counted only floor and holds and admitted them; a
        # memory CRITICAL followed at 04:28. Now they wait.
        self.peaks.update({"gpu:vlm": {"ram_all": [2867]}, "gpu:big": {"ram_all": [5120]}})
        held = [self.job("heavy-gpu-1", "8G", "gpu:big", anon_gib=0.75)]  # 6.0 - 0.75 = 5.25 pending
        with mock.patch.object(heavy.time, "time", return_value=time.time() + 140 * 60):
            self.assertIsNotNone(self.room("on", "6G", held, avail=10))  # 3.36 > 10 - 4 - 5.25
        heavy._ram_wait_since.clear()
        with mock.patch.object(heavy.time, "time", return_value=time.time() + 140 * 60):
            self.assertIsNone(self.room("on", "6G", [], avail=10))  # no running jobs: 3.36 <= 10 - 4

    def test_wait_limit_counts_a_hold_at_most_hold_wait_gib(self):  # #2221
        hold = {"pid": 5, "who": "pf", "name": "hold: big reconstruction 1233b68d (up to 13 GiB)", "peak_gib": 13}
        self.peaks["gpu:vlm"] = {"ram_all": [2400]}  # 2.8 GiB expected
        why = self.room("on", "3900M", [hold], avail=12)  # before the limit: 2.8 > 12 - 4 - 13
        self.assertIn("- 13.0 for holds", why)
        with mock.patch.object(heavy.time, "time", return_value=time.time() + 31 * 60):
            self.assertIsNone(self.room("on", "3900M", [hold], avail=9))  # 2.8 <= 9 - 4 - 2 (HEAVY_RAM_HOLD_WAIT_GIB)
            self.assertIsNotNone(self.room("on", "3900M", [hold], avail=8.5))  # 2.8 > 8.5 - 4 - 2
            with mock.patch.dict(os.environ, {"HEAVY_RAM_HOLD_WAIT_GIB": "0"}):
                self.assertIsNone(self.room("on", "3900M", [hold], avail=8.5))  # 2.8 <= 8.5 - 4
            with mock.patch.dict(os.environ, {"HEAVY_RAM_HOLD_WAIT_GIB": "20"}):
                self.assertIsNotNone(self.room("on", "3900M", [hold], avail=15))  # the full 13 GiB: 15 - 4 - 13
        lines = [json.loads(x) for f in (self.root / "ram").glob("decisions-*.jsonl") for x in f.read_text().splitlines()]
        self.assertIn(2.0, [x.get("for_holds_wait") for x in lines if x["branch"] == "wait-limit"])

    def test_prod_skips_the_reserves(self):  # #2141: small jobs can not starve a prod job
        self.peaks.update({"gpu:vlm": {"ram_all": [2048]}, "gpu:big": {"ram_all": [8192]}})
        held = [self.job("heavy-gpu-1", "16G", "gpu:big", anon_gib=0.5)]
        with mock.patch.dict(os.environ, {"HEAVY_RAM_ADMIT": "on"}):
            r = lambda prio, avail: heavy.room("gpu", "8G", held, avail=int(avail * self.G), prio=prio,  # noqa: E731
                                               info={"pid": 97, "sig": "gpu:vlm"}, readings=self.read(avail))
            self.assertIsNotNone(r("normal", 12))
            self.assertIsNone(r("prod", 12))
            self.assertIn("this prod job needs 2.4 GiB", r("prod", 6))

    def test_shadow_returns_the_old_verdict_and_logs_changes(self):
        self.peaks.update({"gpu:vlm": {"ram_all": [1200]}, "gpu:ocr": {"ram_all": [1700]}})
        held = [self.job("heavy-gpu-1", "13G", "gpu:ocr", 1.6), self.job("heavy-gpu-2", "13G", "gpu:ocr", 1.6, pid=2)]
        for _ in range(3):  # one line per change, not per poll
            self.assertIn("RAM rule", self.room("shadow", "13G", held, avail=15.4))
        self.assertIsNone(self.room("shadow", "13G", [], avail=28))  # the jobs ended, both admit: a new line
        lines = [json.loads(x) for f in (self.root / "ram").glob("decisions-*.jsonl") for x in f.read_text().splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertEqual((lines[0]["mode"], lines[0]["pid"], lines[0]["new"]), ("shadow", 99, None))
        self.assertIn("RAM rule", lines[0]["old"])
        self.assertEqual((lines[0]["need"], lines[0]["avail"], lines[0]["floor"]), (1.41, 15.4, 4.0))
        self.assertIsNone(lines[1]["old"])

    def test_a_broken_reading_falls_back_to_the_old_rule(self):
        with mock.patch.object(heavy, "ram_jobs", side_effect=ValueError("bad")), mock.patch("sys.stderr"):
            self.assertIn("RAM rule", self.room("on", "13G", [], avail=10))

    def test_mode_from_override_env_and_config(self):
        self.assertEqual(heavy.ram_mode(), "off")  # setUpModule: config "off"
        with mock.patch.object(config, "HEAVY_RAM_ADMIT", "shadow"):
            self.assertEqual(heavy.ram_mode(), "shadow")
            with mock.patch.dict(os.environ, {"HEAVY_RAM_ADMIT": "on"}):
                self.assertEqual(heavy.ram_mode(), "on")
                f = self.root / "overrides.json"
                f.write_text(json.dumps({"settings": {"HEAVY_RAM_ADMIT": "off"}}))
                with mock.patch.object(heavy, "override_file", return_value=f):
                    self.assertEqual(heavy.ram_mode(), "off")
            with mock.patch.dict(os.environ, {"HEAVY_RAM_ADMIT": "nonsense"}):
                self.assertEqual(heavy.ram_mode(), "off")

    def test_readings_of_this_machine(self):
        r = heavy.ram_readings()
        self.assertGreater(r["MemAvailable"], 0)
        self.assertIn("SwapTotal", r)


class RamFitTests(unittest.TestCase):
    """#2672 (user 12-30): a job starts only if its expected peak fits in physical RAM; swap is not room; no time
    limit lets a job that does not fit start; a job that can never fit fails at once."""
    G = 1024 ** 3

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.peaks = {}
        heavy._ram_last.clear()
        for p in (mock.patch.object(heavy, "CGROUP_ROOT", self.root / "cg"),
                  mock.patch.object(heavy, "_containers", lambda: {}),
                  mock.patch.object(heavy, "ram_dir", return_value=self.root / "ram"),
                  mock.patch.object(heavy, "swap_rate", return_value=0.0),
                  mock.patch.object(heavy, "mem_total", return_value=int(30.4 * self.G)),
                  mock.patch("harness.heavy_gpu.peaks", lambda: self.peaks),
                  mock.patch.dict(os.environ, {"HEAVY_RAM_ADMIT": "fit", "HEAVY_RAM_RESERVE_GIB": "3"})):
            p.start()
            self.addCleanup(p.stop)

    def read(self, resident, swap_used=0.0, psi=0.5, cache=4.0):  # fake /proc/meminfo: 30.4 GiB, `cache` GiB of files
        total = int(30.4 * self.G)
        free = total - int(resident * self.G) - int(cache * self.G)
        return {"MemTotal": total, "MemFree": free, "Active(file)": int(cache * self.G) // 2,
                "Inactive(file)": int(cache * self.G) - int(cache * self.G) // 2, "KReclaimable": 0, "SwapCached": 0,
                "MemAvailable": free + int(cache * self.G), "SwapTotal": 32 * self.G,
                "SwapFree": int(32 * self.G - swap_used * self.G), "psi_full": psi}

    def job(self, unit, mem, sig, anon_gib=0.0, pid=1):
        cg = self.root / "cg/user.slice/user-1000.slice/user@1000.service/app.slice" / f"{unit}.scope"
        cg.mkdir(parents=True)
        (cg / "memory.stat").write_text(f"anon {int(anon_gib * self.G)}\nfile 999999999\n")
        (cg / "memory.current").write_text(str(int((anon_gib + 1) * self.G)))
        return {"pid": pid, "unit": unit, "who": "a", "name": "", "mem": mem, "sig": sig, "slot": "gpu.0"}

    def room(self, mem, held, resident, sig="gpu:vlm", prio=None, name="vlm", **kw):
        return heavy.room("gpu", mem, held, prio=prio, info={"pid": 99, "sig": sig, "name": name},
                          readings=self.read(resident, **kw))

    def test_default_mode_is_fit_and_swap_default_is_0(self):
        self.assertIn('HEAVY_RAM_ADMIT: str = "fit"', (ROOT / "harness" / "config.py").read_text())  # setUpModule: off
        self.assertTrue(heavy.ram_admits("fit"))
        self.assertEqual(config.HEAVY_SWAP, os.environ.get("HEAVY_SWAP", "0"))
        seen = {}
        with mock.patch.object(heavy, "run", lambda *a, **k: seen.update(swap=a[3]) or 0):
            heavy.main(["--class", "default", "--", "true"])
            self.assertEqual(seen["swap"], config.HEAVY_SWAP)
            heavy.main(["--class", "default", "--swap", "1G", "--", "true"])  # the override flag stays
            self.assertEqual(seen["swap"], "1G")

    def test_resident_ignores_file_cache_and_swap(self):
        r = self.read(14.0, swap_used=19.0, cache=7.0)
        self.assertAlmostEqual(heavy.ram_resident(r) / self.G, 14.0, places=2)
        self.assertEqual(heavy.ram_resident({"MemTotal": 10, "MemAvailable": 4}), 6)  # no file LRU lines
        self.assertIsNone(heavy.ram_resident({}))

    def test_fits_in_ram_less_reserve_resident_and_running_jobs(self):
        self.peaks.update({"gpu:vlm": {"ram_all": [4096]}, "gpu:big": {"ram_all": [8192]}})  # 4.8 and 9.6 GiB
        held = [self.job("heavy-gpu-1", "16G", "gpu:big", anon_gib=0.6)]  # 9.0 GiB still to come
        self.assertIsNone(self.room("13G", held, resident=13.5))  # 4.8 <= 30.4 - 3 - 13.5 - 9.0 = 4.9
        why = self.room("13G", held, resident=13.7, swap_used=19)  # 4.7 left; 19 GiB swap is not room
        self.assertIn("RAM (fit, #2672): this job needs 4.8 GiB (learned peak 4.0 GiB x 1.2); room 4.7 GiB", why)
        self.assertIn("3 reserve (HEAVY_RAM_RESERVE_GIB) - 13.7 resident now - 9.0 for running jobs", why)
        self.assertIn("(heavy-gpu-1 9.0)", why)
        self.assertEqual(heavy.wait_reason(why, None), "ram")
        with mock.patch.dict(os.environ, {"HEAVY_RAM_RESERVE_GIB": "2"}):
            self.assertIsNone(self.room("13G", held, resident=13.7))

    def test_running_job_without_history_keeps_its_mem(self):
        self.peaks["gpu:vlm"] = {"ram_all": [2048]}  # 2.4 GiB
        held = [self.job("heavy-gpu-1", "12G", "gpu:new", anon_gib=1.0)]  # no history: 12 - 1 = 11 GiB kept
        self.assertIn("11.0 for running jobs", self.room("8G", held, resident=15))  # 2.4 > 30.4 - 3 - 15 - 11
        with mock.patch.dict(os.environ, {"HEAVY_RAM_FIT_NOHIST": "used"}):  # the #2141 estimate: max(1 + 1, 2) - 1
            self.assertIsNone(self.room("8G", held, resident=15))

    def test_no_time_limit_lets_a_job_start(self):
        self.peaks.update({"gpu:vlm": {"ram_all": [2048]}, "gpu:big": {"ram_all": [8192]}})
        held = [self.job("heavy-gpu-1", "16G", "gpu:big", anon_gib=0.5)]
        hold = {"pid": 5, "who": "pf", "name": "hold: reconstruct 1e94e1a0 (up to 12 GiB)", "peak_gib": 12}
        self.assertIsNotNone(self.room("8G", held + [hold], resident=8))
        with mock.patch.object(heavy.time, "time", return_value=time.time() + 6 * 3600):
            why = self.room("8G", held + [hold], resident=8)  # 6 h later: still waits (no HEAVY_RAM_WAIT_MAX_MIN)
        self.assertIn("- 12.0 for holds; it waits until the job fits in RAM", why)

    def test_hold_counts_its_peak_less_its_anon(self):
        self.peaks["gpu:vlm"] = {"ram_all": [2048]}
        cg = self.root / "cg/system.slice/docker-abc.scope"
        cg.mkdir(parents=True)
        (cg / "memory.stat").write_text(f"anon {10 * self.G}\nfile {5 * self.G}\n")
        hold = {"pid": 5, "who": "pf", "name": "hold: reconstruct x (up to 12 GiB)", "peak_gib": 12,
                "cgroup": "system.slice/docker-abc.scope"}
        self.assertIsNone(self.room("8G", [hold], resident=20))  # 2.4 <= 30.4 - 3 - 20 - 2
        self.assertIn("- 2.0 for holds", self.room("8G", [hold], resident=23.5))

    def test_never_fits_fails_at_once(self):
        why = self.room("40G", [], resident=2, sig="gpu:huge")
        self.assertTrue(why.startswith(heavy.RAM_NEVER), why)
        self.assertIn("needs 40.0 GiB (no history: --mem 40G) > 27.4 GiB", why)
        self.assertIn("Colab", why)
        self.peaks["gpu:huge"] = {"ram_all": [4096]}  # a learned peak that fits: it is a normal job
        self.assertIsNone(self.room("40G", [], resident=2, sig="gpu:huge"))
        why = self.room("40G", [], resident=2, sig="gpu:hold", name="hold: big demo")  # a hold waits, never fails
        self.assertFalse(why.startswith(heavy.RAM_NEVER), why)
        info = {"pid": os.getpid(), "unit": "heavy-default-1", "who": "t", "name": "t", "cmd": "x", "mem": "40G",
                "sig": "gpu:huge2"}
        with mock.patch.object(heavy, "gate", return_value=None), mock.patch.object(heavy, "ram_readings",
                                                                                   return_value=self.read(2)), \
                mock.patch.object(heavy, "holders", return_value=[]), mock.patch("sys.stderr"):
            with self.assertRaises(heavy.RamNeverFits):
                heavy._wait_slot("default", info, "40G", 3600, False, "normal", None)
            with mock.patch.object(heavy, "sweep", return_value=[]), \
                    mock.patch.object(heavy.subprocess, "Popen", side_effect=AssertionError("started")):
                self.assertEqual(heavy.run("default", ["x"], "40G", "0", None, 3600, False), heavy.NOFIT_RC)

    def test_prod_needs_only_physical_room(self):
        self.peaks.update({"gpu:vlm": {"ram_all": [2048]}, "gpu:big": {"ram_all": [8192]}})
        held = [self.job("heavy-gpu-1", "16G", "gpu:big", anon_gib=0.5)]
        self.assertIsNotNone(self.room("8G", held, resident=18))  # normal: 2.4 > 30.4 - 3 - 18 - 9.1
        self.assertIsNone(self.room("8G", held, resident=18, prio="prod"))  # 2.4 <= 30.4 - 3 - 18
        why = self.room("8G", held, resident=26, prio="prod")
        self.assertIn("this prod job needs 2.4 GiB", why)

    def test_small_jobs_and_pressure(self):
        self.assertIsNone(self.room("400M", [], resident=29))  # below HEAVY_RAM_MIN_GIB: always
        self.assertIn("this job needs 2.0 GiB", self.room("2G", [], resident=26))  # small jobs are checked too
        self.assertIsNone(self.room("2G", [], resident=20))
        why = self.room("2G", [], resident=5, swap_used=27)
        self.assertIn("swap 84% used", why)
        self.assertEqual(heavy.wait_reason(why, None), "paging")
        self.assertIn("memory pressure full 12%", self.room("2G", [], resident=5, psi=12.0))

    def test_old_modes_stay(self):
        self.peaks["gpu:vlm"] = {"ram_all": [2048]}
        with mock.patch.dict(os.environ, {"HEAVY_RAM_ADMIT": "off"}):
            self.assertIsNone(self.room("2G", [], resident=29))  # the margin rule: a small job is not checked
        with mock.patch.dict(os.environ, {"HEAVY_RAM_ADMIT": "shadow"}):
            self.assertIsNone(self.room("2G", [], resident=29))

    def test_status_line(self):
        with mock.patch.object(heavy, "ram_readings", return_value=self.read(14, swap_used=15)), \
                mock.patch.object(heavy, "holders", return_value=[]):
            line = heavy.ram_fit_status()
        self.assertIn("room for a new job 13.4 GiB = 30.4 MemTotal - 3 reserve - 14.0 resident", line)
        self.assertIn("15.0 GiB in swap (not room)", line)


class UnifiedRamTests(unittest.TestCase):
    """#2736: with unified memory (gx10, GB10) the GPU memory of a job is RAM; the numbers are those of Gemma there."""
    G, SIG = 1024 ** 3, "rs-gemma:gemma"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.total = "[N/A]\n"  # memory.total of the fake nvidia-smi
        self.apps = ""  # its compute apps
        self.fail: BaseException | int | None = None  # an exception or an exit code
        self.calls: list = []
        for p in (mock.patch.object(heavy, "DIR", self.root / "heavy"), mock.patch.object(heavy, "_unified", None),
                  mock.patch.object(heavy, "CGROUP_ROOT", self.root / "cg"),
                  mock.patch.object(heavy.subprocess, "run", self.smi),
                  mock.patch.dict(os.environ, {"HEAVY_RAM_ADMIT": "fit"})):
            p.start()
            self.addCleanup(p.stop)

    def smi(self, cmd, **kw):
        self.assertEqual(cmd[0], "nvidia-smi")
        self.assertLessEqual(kw["timeout"], 5)
        self.calls.append(cmd[1])
        if isinstance(self.fail, BaseException):
            raise self.fail
        return subprocess.CompletedProcess(cmd, self.fail or 0, self.total if "memory.total" in cmd[1] else self.apps, "")

    def scope(self, unit, anon_gib):
        cg = self.root / "cg/user.slice/user-1000.slice/user@1000.service/app.slice" / f"{unit}.scope"
        cg.mkdir(parents=True, exist_ok=True)
        (cg / "memory.stat").write_text(f"anon {int(anon_gib * self.G)}\n")

    def procs(self, *p):  # (unit, GiB)
        return mock.patch.object(heavy, "gpu_procs", lambda timeout=20: [{"pid": 1, "unit": u, "gib": g} for u, g in p])

    def gemma(self):
        self.scope("heavy-rs-gemma-1", 5.1)
        return [{"pid": 1, "unit": "heavy-rs-gemma-1", "name": "gemma", "mem": "28G", "sig": self.SIG,
                 "slot": "rs-gemma.0"}]

    def jobs(self, pk):
        c = {**heavy.ram_cfg(), "nohist_fallback": 0.0}
        return heavy.ram_jobs(self.gemma(), c, {}, pk)[0]

    def test_detection_is_one_call_per_boot(self):
        self.assertTrue(heavy.unified_ram())
        self.assertTrue(heavy.unified_ram())
        heavy._unified = None  # another heavy process
        self.assertTrue(heavy.unified_ram())
        self.assertEqual(len(self.calls), 1)

    def test_discrete_gpu_keeps_the_old_numbers(self):
        self.total = "24576\n"
        with mock.patch.object(heavy, "gpu_procs", side_effect=AssertionError("not needed")):
            j = self.jobs({self.SIG: {"ram_all": [5324], "ram_uma": [28000]}})
            peak = heavy.UnifiedPeak()
            peak.sample("heavy-rs-gemma-1", 5 * self.G, {})
        self.assertAlmostEqual(j["used"] / self.G, 5.1, places=2)
        self.assertAlmostEqual(j["expect"] / self.G, 5324 / 1024 * 1.2, places=2)
        self.assertIsNone(peak.mib(True))
        self.assertEqual(len(self.calls), 1)

    def test_failed_nvidia_smi_is_not_unified_and_not_saved(self):
        for fail, total in ((FileNotFoundError(), ""), (subprocess.TimeoutExpired("nvidia-smi", 5), ""), (9, "[N/A]\n"),
                            (None, ""), (None, "[Unknown Error]\n"), (None, "[GPU is lost]\n")):
            with self.subTest(fail=fail, total=total):
                heavy._unified, self.fail, self.total = None, fail, total
                self.assertFalse(heavy.unified_ram())
                n = len(self.calls)
                self.assertFalse(heavy.unified_ram())  # no second call now
                self.assertEqual(len(self.calls), n)
                self.assertFalse((heavy.DIR / "cache" / "unified_ram.json").exists())
        heavy._unified, self.fail, self.total = (False, 0.0), None, "[N/A]\n"  # the retry time is over
        self.assertTrue(heavy.unified_ram())

    def test_running_job_has_no_pending_ram_for_its_gpu_memory(self):
        with self.procs(("heavy-rs-gemma-1", 20.0), ("heavy-rs-gemma-1", 3.0), (None, 40.0), ("heavy-gpu-2", 9.0)):
            j = self.jobs({})
        self.assertAlmostEqual(j["used"] / self.G, 28.1, places=2)
        self.assertEqual(j["pending"], 0)

    def test_failed_reading_later_keeps_the_job_large(self):
        self.assertTrue(heavy.unified_ram())
        self.fail = subprocess.TimeoutExpired("nvidia-smi", 5)
        j = self.jobs({})
        self.assertAlmostEqual(j["pending"] / self.G, 28 - 5.1, places=2)  # others wait; no crash

    def test_container_and_unknown_memory(self):
        cid, unit = "a" * 64, "heavy-gpu-7"
        real = Path.read_text

        def read(p, *a, **k):
            return f"0::/system.slice/docker-{cid}.scope\n" if str(p) == "/proc/4242/cgroup" else real(p, *a, **k)

        self.apps = "4242, 2048\n"
        with mock.patch.object(Path, "read_text", read), mock.patch.object(heavy.shutil, "which", return_value="x"), \
                mock.patch.object(heavy, "_docker_ps", return_value=f"{cid} box {unit}\n"):
            self.assertEqual(heavy.gpu_ram(), {unit: 2 * self.G})
            self.apps = "4242, [N/A]\n"
            self.assertIsNone(heavy.gpu_ram())

    def test_old_low_peak_does_not_count(self):
        pk, c = {self.SIG: {"ram_all": [5240, 5324]}}, heavy.ram_cfg()
        self.assertEqual(heavy.ram_expect(self.SIG, "28G", c, pk)[0], 28 * self.G)  # the full --mem
        pk[self.SIG]["ram_uma"] = [10240]
        self.assertEqual(heavy.ram_expect(self.SIG, "28G", c, pk)[0], 12 * self.G)
        # --mem does not limit GPU memory: never less than the measured peak
        self.assertEqual(heavy.ram_expect(self.SIG, "6G", c, pk)[0], 10 * self.G)

    def test_admission_beside_a_large_job(self):
        g = self.G
        r = {"MemTotal": 121 * g, "MemFree": 26 * g, "Active(file)": 0, "Inactive(file)": 0, "psi_full": 0.0}
        pk = {self.SIG: {"ram_all": [5324]}}
        info = {"pid": 9, "sig": self.SIG, "name": "gemma"}
        self.assertIsNotNone(heavy.ram_fit("rs-gemma", "28G", [], [], {}, info, r, pk, "prod")[0])
        heavy._unified = (False, float("inf"))  # the old numbers let it start
        self.assertIsNone(heavy.ram_fit("rs-gemma", "28G", [], [], {}, info, r, pk, "prod")[0])

    def test_peak_is_the_sum_at_one_time(self):
        p = heavy.UnifiedPeak()
        for anon, gpu in ((20, 1), (5, 23), (5, 22)):  # the weights move from anon to the GPU
            with self.procs(("u", gpu)):
                p.sample("u", anon * self.G, {})
        with mock.patch.object(heavy, "gpu_procs", return_value=None):
            p.sample("u", 90 * self.G, {})
            self.assertEqual(p.mib(False), 28 * 1024)
            bad = heavy.UnifiedPeak()
            bad.sample("u", 5 * self.G, {})
            self.assertIsNone(bad.mib(False))  # no GPU numbers: learn nothing
        self.assertEqual(heavy.UnifiedPeak().mib(True), 1)

    def test_run_saves_the_peak_with_the_gpu_memory(self):
        from harness import heavy_gpu
        cmd, name = ["sh", "-c", "x"], "gemma"
        wait = mock.Mock(side_effect=[subprocess.TimeoutExpired("x", 1), 0])
        with mock.patch.object(heavy, "LOG", self.root / "j.jsonl"), \
                mock.patch.object(config, "DATA_DIR", self.root), mock.patch.object(heavy, "sweep", return_value=[]), \
                mock.patch.object(heavy, "room", return_value=None), mock.patch.object(heavy, "_stop_unit"), \
                mock.patch.object(heavy, "no_expand", return_value=[]), mock.patch.object(heavy, "_ctr_usage"), \
                mock.patch.object(heavy, "yield_to", return_value=None), \
                mock.patch.object(heavy, "_usage", return_value={"anon": 5 * self.G}), \
                mock.patch.object(heavy, "gpu_ram", return_value={f"heavy-default-{os.getpid()}": 23 * self.G}), \
                mock.patch.object(heavy.subprocess, "Popen", lambda *a, **k: mock.Mock(
                    wait=wait, poll=mock.Mock(return_value=0), pid=1)):
            self.assertEqual(heavy.run("default", cmd, "28G", "0", None, max_wait=5, force=True, name=name), 0)
        rec = heavy_gpu.peaks()[heavy_gpu.signature("default", name, " ".join(cmd))]
        self.assertEqual((rec["ram_all"], rec["ram_uma"]), ([5 * 1024], [28 * 1024]))
        self.assertEqual(json.loads((self.root / "j.jsonl").read_text())["ram_uma_peak_mib"], 28 * 1024)


class LearnedRamTests(unittest.TestCase):
    def test_learned_peaks_from_the_peaks_file(self):
        from harness import heavy_gpu
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)):
            heavy_gpu.learn("gpu:x", ram_mib=10, ram_all_mib=3000)  # the job's memory is in its container
            heavy_gpu.learn("gpu:x", ram_mib=10, ram_all_mib=2000)
            self.assertEqual(heavy.learned_ram("gpu:x"), 3000 * 1024 ** 2)
            heavy_gpu.learn("gpu:old", ram_mib=10)  # only the scope's peak (before #2102): no history
            self.assertIsNone(heavy.learned_ram("gpu:old"))
            self.assertIsNone(heavy.learned_ram("gpu:none"))

    def test_a_job_shorter_than_its_first_sample_learns_1_mib(self):  # #2221: the "test 1879" probes
        from harness import heavy_gpu
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)), \
                mock.patch.object(heavy, "LOG", Path(d) / "j.jsonl"), mock.patch.object(config, "DATA_DIR", Path(d)), \
                mock.patch.object(heavy, "sweep", return_value=[]), mock.patch.object(heavy, "room", return_value=None), \
                mock.patch.object(heavy, "_usage", return_value={}), mock.patch.object(heavy, "_stop_unit"), \
                mock.patch.object(heavy.subprocess, "Popen", lambda *a, **k: mock.Mock(
                    wait=mock.Mock(return_value=3), poll=mock.Mock(return_value=3), pid=1)):
            rc = heavy.run("default", ["sh", "-c", "exit 3"], "1G", "0", None, max_wait=5, force=True,
                           name="test 1879")
            self.assertEqual(rc, 3)
            sig = heavy_gpu.signature("default", "test 1879", "sh -c exit 3")
            self.assertEqual(heavy.learned_ram(sig), 1024 ** 2)
            c = heavy.ram_cfg()
            self.assertLess(heavy.ram_expect(sig, "1G", c)[0], c["min"] * 1024 ** 3)  # starts at once next time


class MeasuredRamLockTests(unittest.TestCase):
    """#2102: in mode on the measured rule is checked again under the admission lock, just before the slot take."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        for p in (mock.patch.object(heavy, "DIR", self.data / "heavy"),
                  mock.patch.object(heavy, "ram_dir", return_value=self.data / "heavy" / "ram"),
                  mock.patch.object(config, "HEAVY_SLOTS", "default=1"),
                  mock.patch.object(heavy, "POLL", 0.05), mock.patch.object(heavy, "gate", return_value=None),
                  mock.patch.dict(os.environ, {"HEAVY_RAM_ADMIT": "on"})):
            p.start()
            self.addCleanup(p.stop)

    def test_recheck_under_the_lock_stops_the_take(self):
        calls = []

        def room(cls, mem, *a, paging=True, **kw):
            calls.append(paging)
            return None if paging else "RAM (measured, #2102): this job needs 5.0 GiB; room 1.0 GiB"

        info = {"pid": os.getpid(), "unit": "heavy-default-1", "who": "t", "name": "t", "cmd": "true", "mem": "8G"}
        with mock.patch.object(heavy, "room", room), mock.patch("sys.stderr"):
            slot = heavy._wait_slot("default", info, "8G", 0.2, False, "normal", None)
        self.assertIsNone(slot)  # gave up: the re-check said no each time
        self.assertIn(False, calls)  # the re-check (no paging check) ran
        self.assertEqual(heavy.holders("default"), [])  # no slot taken
        with mock.patch.object(heavy, "room", return_value=None), mock.patch("sys.stderr"):
            slot = heavy._wait_slot("default", info, "8G", 5, False, "normal", None)
        self.assertIsNotNone(slot)
        slot.release()

    def test_no_lock_outside_mode_on(self):
        with mock.patch.dict(os.environ, {"HEAVY_RAM_ADMIT": "shadow"}), \
                mock.patch.object(heavy, "ram_admit_lock", side_effect=AssertionError("lock")), \
                mock.patch.object(heavy, "room", return_value=None), mock.patch("sys.stderr"):
            info = {"pid": os.getpid(), "unit": "heavy-default-1", "who": "t", "name": "t", "cmd": "true", "mem": "1G"}
            slot = heavy._wait_slot("default", info, "1G", 5, False, "normal", None)
        self.assertIsNotNone(slot)
        slot.release()


class GpuBuildReserveTests(unittest.TestCase):
    """placeframe #897: a low research gpu job held 10.5 GiB while a production build (no hold, in the reconstructor
    container) started; the build failed CUDA out of memory. GPU memory is kept for the builds; low jobs yield it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        for p in (mock.patch.object(heavy, "DIR", self.data / "heavy"),
                  mock.patch.object(heavy, "LOG", self.data / "heavy" / "jobs.jsonl"),
                  mock.patch.object(config, "DATA_DIR", self.data),
                  mock.patch.object(config, "HEAVY_SLOTS", "gpu=3,default=2"),
                  mock.patch.object(heavy, "POLL", 0.05), mock.patch.object(heavy, "sweep", return_value=[]),
                  mock.patch.dict(os.environ, {"HEAVY_YIELD_S": "0.1", "HEAVY_GPU_BUILD_RESERVE_GIB": "5",
                                               "HEAVY_YIELD_BACKOFF_S": "0", "HEAVY_YIELD_STEADY_S": "0",
                                               "HEAVY_GPU_PROD_CONTAINERS": "placeframe-reconstructor-cuda-1",
                                               "HEAVY_GPU_MEM_GIB": "4.5", "HEAVY_GPU_MARGIN_GIB": "1"}),
                  mock.patch.object(heavy, "gpu_free_gib", return_value=None),  # never the live GPU
                  mock.patch.object(heavy, "gpu_util", return_value=None)):
            p.start()
            self.addCleanup(p.stop)
        self.other = subprocess.Popen(["sleep", "300"])
        self.addCleanup(self.other.wait)
        self.addCleanup(self.other.kill)

    @staticmethod
    def proc(gib, unit=None, container=None, cgroup=""):
        return {"pid": 1, "gib": gib, "cgroup": cgroup, "unit": unit, "container": container, "name": "python3"}

    def test_reserve_from_number_and_central_toml(self):
        self.assertEqual(heavy.gpu_build_reserve_gib(), 5.0)
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "c.toml"
            f.write_text("[home]\nheavy_gpu_build_reserve_gib = 5.5\n")
            with mock.patch.dict(os.environ, {"HEAVY_GPU_BUILD_RESERVE_GIB": f"{f}:home.heavy_gpu_build_reserve_gib"}):
                self.assertEqual(heavy.gpu_build_reserve_gib(), 5.5)
        with mock.patch.dict(os.environ, {"HEAVY_GPU_BUILD_RESERVE_GIB": ""}):
            self.assertEqual(heavy.gpu_build_reserve_gib(), 0.0)  # off by default
            self.assertEqual(heavy.build_gpu_kept([], [])[0], 0.0)

    def test_kept_is_the_need_less_what_the_builds_use(self):
        self.assertEqual(heavy.build_gpu_kept([], [])[0], 5.0)  # no build runs: the whole reserve stays free
        procs = [self.proc(1.2, container="placeframe-reconstructor-cuda-1"), self.proc(4.3, container="pf-edge-gpu")]
        self.assertAlmostEqual(heavy.build_gpu_kept(procs, [])[0], 3.8)
        hold = {"slot": "gpu.0", "pid": 7, "name": "hold: big reconstruction x (up to 20 GiB)", "gpu_gib": 9.0,
                "cgroup": "/system.slice/docker-abc.scope"}
        procs.append(self.proc(2.0, cgroup="/system.slice/docker-abc.scope"))
        self.assertAlmostEqual(heavy.build_gpu_kept(procs, [hold])[0], 9.0 - 3.2)  # the hold declares more
        marker_only = {**hold, "slot": "hold.0"}  # a CPU stage: only the marker slot, no gpu slot
        self.assertAlmostEqual(heavy.build_gpu_kept(procs, [marker_only])[0], 3.8)

    def test_non_prod_jobs_leave_the_kept_memory_free_at_start(self):
        with mock.patch.object(heavy, "gpu_free_gib", return_value=8.0), \
                mock.patch.object(heavy, "gpu_procs", return_value=[]), mock.patch.object(heavy, "holders", return_value=[]):
            self.assertIn("kept for production builds", heavy.gpu_room("gpu", 4.5, "low"))  # 5.5 + 5 > 8
            self.assertIn("kept for production builds", heavy.gpu_room("gpu", 4.5, "normal"))
            self.assertIsNone(heavy.gpu_room("gpu", 4.5, "prod"))  # 5.5 <= 8
            self.assertIsNone(heavy.gpu_room("gpu", 2.0, "low"))  # 3 + 5 <= 8

    def running(self, pid, prio, age, unit):
        s = heavy.take_slot("gpu", {"pid": pid, "unit": unit, "prio": prio, "since": time.time() - age, "who": "x"})
        self.addCleanup(s.release)

    def test_the_lowest_newest_job_using_gpu_memory_yields(self):
        self.running(11, "low", 100, "heavy-gpu-11")
        self.running(12, "low", 10, "heavy-gpu-12")  # newest low, but uses no GPU memory
        self.running(13, "normal", 5, "heavy-gpu-13")
        procs = [self.proc(10.5, unit="heavy-gpu-11"), self.proc(3.0, unit="heavy-gpu-13")]
        with mock.patch.object(heavy, "gpu_procs", return_value=procs):
            with mock.patch.object(heavy, "gpu_free_gib", return_value=6.0):  # 6 >= 5 kept: nobody yields
                self.assertIsNone(heavy.gpu_yield("gpu", "low", 11))
            with mock.patch.object(heavy, "gpu_free_gib", return_value=0.3):  # the 12-08 case
                why = heavy.gpu_yield("gpu", "low", 11)
                self.assertIn("5.0 GiB kept for production builds", why)
                self.assertIn("this job uses 10.5 GiB", why)
                self.assertIsNone(heavy.gpu_yield("gpu", "low", 12))  # uses nothing: stopping it frees nothing
                self.assertIsNone(heavy.gpu_yield("gpu", "normal", 13))  # the low job goes first
                self.assertIsNone(heavy.gpu_yield("gpu", "prod", 14))  # prod never yields
                self.assertIsNone(heavy.gpu_yield("default", "low", 11))  # not a GPU class
        procs = [self.proc(3.0, unit="heavy-gpu-13")]  # the low job is gone: the normal one is next
        with mock.patch.object(heavy, "gpu_procs", return_value=procs), \
                mock.patch.object(heavy, "gpu_free_gib", return_value=0.3):
            self.assertIsNotNone(heavy.gpu_yield("gpu", "normal", 13))

    def test_prod_job_waiting_for_gpu_memory_makes_a_low_job_yield(self):
        self.running(11, "low", 100, "heavy-gpu-11")
        procs = [self.proc(10.5, unit="heavy-gpu-11")]
        with mock.patch.dict(os.environ, {"HEAVY_GPU_BUILD_RESERVE_GIB": "0"}), \
                mock.patch.object(heavy, "gpu_procs", return_value=procs), \
                mock.patch.object(heavy, "gpu_free_gib", return_value=6.0):
            self.assertIsNone(heavy.gpu_yield("gpu", "low", 11))  # no build reserve, no waiter
            heavy._say_wait({"pid": self.other.pid, "who": "w", "name": "prod gpu", "prio": "prod", "gpu_mem": 8.0,
                             "blocked": "gpu-mem", "since": time.time() - 10}, "gpu", "GPU memory")
            self.assertIn("prod job w (prod gpu) waits for 9.0 GiB", heavy.gpu_yield("gpu", "low", 11))

    def test_gpu_procs_maps_processes_to_heavy_jobs_and_containers(self):
        me = os.getpid()
        smi = subprocess.CompletedProcess([], 0, f"{me}, 2048\n", "")
        with mock.patch.object(heavy.subprocess, "run", return_value=smi), \
                mock.patch.object(heavy.shutil, "which", return_value=None):
            procs = heavy.gpu_procs()
        self.assertEqual((procs[0]["pid"], procs[0]["gib"]), (me, 2.0))
        cg = "/user.slice/user-1000.slice/user@1000.service/app.slice/heavy-gpu-123.scope"
        cid = "a" * 64
        runs = [subprocess.CompletedProcess([], 0, f"{me}, 1024\n{me}, 512\n", ""),
                subprocess.CompletedProcess([], 0, f"{cid} placeframe-reconstructor-cuda-1 \n", "")]
        reads = iter([f"0::{cg}\n", f"0::/system.slice/docker-{cid}.scope\n"])
        real_read = Path.read_text

        def read_text(path, *a, **k):
            return next(reads) if str(path).endswith("/cgroup") else real_read(path, *a, **k)

        with mock.patch.object(heavy.subprocess, "run", side_effect=runs), \
                mock.patch.object(heavy.shutil, "which", return_value="/usr/bin/docker"), \
                mock.patch.object(Path, "read_text", read_text):
            procs = heavy.gpu_procs()
        self.assertEqual(procs[0]["unit"], "heavy-gpu-123")
        self.assertEqual(procs[1]["container"], "placeframe-reconstructor-cuda-1")
        with mock.patch.object(heavy.subprocess, "run", side_effect=OSError):
            self.assertIsNone(heavy.gpu_procs())  # no nvidia-smi

    def test_running_low_job_yields_gpu_memory_and_runs_again(self):
        started, yields = [], iter(["GPU memory: 0.3 GiB free < 5.0 GiB needed"])

        class Proc:
            pid = 1
            rc = None

            def wait(self, timeout=None):
                if self.rc is None and len(started) == 1:
                    raise subprocess.TimeoutExpired("x", timeout)
                self.rc = 0 if self.rc is None else self.rc
                return self.rc

            def poll(self):
                return self.rc

            @property
            def returncode(self):
                return self.rc

        procs = []

        def popen(args, **kw):
            started.append(args)
            procs.append(Proc())
            return procs[-1]

        def stop_unit(unit):
            if len(started) == 1:
                procs[0].rc = -15
            return True

        with mock.patch.object(heavy.subprocess, "Popen", popen), mock.patch.object(heavy, "_stop_unit", stop_unit), \
                mock.patch.object(heavy, "gpu_yield", side_effect=lambda *a: next(yields, None)), \
                mock.patch.object(heavy, "gpu_room", return_value=None), mock.patch.object(heavy, "_unit_gone"), \
                mock.patch.object(heavy, "_usage", return_value={}), mock.patch.object(heavy, "_ctr_usage"), \
                mock.patch("sys.stderr") as err:
            rc = heavy.run("gpu", ["true"], "1G", "0", None, max_wait=30, force=False, prio="low", gpu_mem=6.0)
        self.assertEqual((rc, len(started)), (0, 2))
        rec = json.loads((self.data / "heavy" / "jobs.jsonl").read_text().splitlines()[-1])
        self.assertEqual((rec["yielded"], rec["gpu_mem"]), (1, 6.0))
        self.assertIn("yielding GPU memory", "".join(c.args[0] for c in err.write.call_args_list))

    def test_preempted_resumable_job_goes_back_into_the_queue_at_once(self):
        """#2357: the GPU scheduler stopped this --resumable job for a prod job (scenario 17): no back-off, the
        preemption counts in "preempts" (not "requeues": no head-of-queue reservation for it)."""
        started, marks = [], iter([{"scenario": 17, "why": "prod job waited"}])

        class Proc:
            pid = 1

            def __init__(self):
                self.rc = -15 if not started else 0

            def wait(self, timeout=None):
                return self.rc

            def poll(self):
                return self.rc

        def popen(args, **kw):
            p = Proc()
            started.append(args)
            return p

        with mock.patch.object(heavy.subprocess, "Popen", popen), mock.patch.object(heavy, "_stop_unit",
                                                                                    return_value=True), \
                mock.patch("harness.heavy_gpu.take_requeue_mark", side_effect=lambda pid: next(marks, None)), \
                mock.patch.object(heavy, "_backoff_wait") as backoff, \
                mock.patch.object(heavy, "gpu_room", return_value=None), mock.patch.object(heavy, "_unit_gone"), \
                mock.patch.object(heavy, "_usage", return_value={}), mock.patch.object(heavy, "_ctr_usage"), \
                mock.patch("sys.stderr") as err:
            rc = heavy.run("gpu", ["true"], "1G", "0", None, max_wait=30, force=False, prio="low", gpu_mem=6.0,
                           resumable=True)
        self.assertEqual((rc, len(started)), (0, 2))
        backoff.assert_not_called()
        rec = json.loads((self.data / "heavy" / "jobs.jsonl").read_text().splitlines()[-1])
        self.assertEqual((rec.get("preempts"), rec.get("requeues")), (1, None))
        self.assertIn("no back-off", "".join(c.args[0] for c in err.write.call_args_list))

    def test_the_time_that_a_job_waits_for_gpu_memory(self):
        """#2757: gpu_wait_s in the wait file counts only the waits for GPU memory; a RAM wait between does not reset it."""
        said, clock = [], [1000.0]
        rams, gpus = iter([None, None, "RAM (fit): x", "RAM (fit): x", None, None]), iter(["GPU memory: x"] * 3 + [None])

        def tick(*a):
            clock[0] += 10

        with mock.patch.object(heavy, "time", mock.Mock(wraps=time, time=lambda: clock[0])), \
                mock.patch.object(heavy, "_wait_tick", tick), mock.patch.object(heavy, "gate", return_value=None), \
                mock.patch.object(heavy, "room", side_effect=lambda *a, **k: next(rams, None)), \
                mock.patch.object(heavy, "gpu_room", side_effect=lambda *a, **k: next(gpus, None)), \
                mock.patch.object(heavy, "_say_wait", lambda info, cls, why: said.append((info.get("reason"),
                                                                                         info.get("gpu_wait_s", 0)))), \
                mock.patch("harness.heavy_gov.admit", return_value=None), mock.patch("sys.stderr"):
            slot = heavy._wait_slot("gpu", {"pid": os.getpid(), "prio": "low"}, "1G", 900, False, "low", 6.0)
        slot.release()
        self.assertEqual(said[:-1], [("gpu-mem", 0), ("gpu-mem", 10), ("ram", 20), ("ram", 20), ("gpu-mem", 20)])

    def test_status_lists_gpu_memory_by_owner(self):
        self.running(11, "low", 100, "heavy-gpu-11")
        procs = [self.proc(10.5, unit="heavy-gpu-11"), self.proc(3.7, container="placeframe-localizer-cuda-1"),
                 self.proc(1.2, container="placeframe-reconstructor-cuda-1"), {**self.proc(0.5), "pid": 99}]
        smi = subprocess.CompletedProcess([], 0, "24576, 16384, 8192\n", "")
        with mock.patch.object(heavy, "gpu_procs", return_value=procs), \
                mock.patch.object(heavy.subprocess, "run", return_value=smi):
            text = "\n".join(heavy.gpu_status())
        self.assertIn("gpu memory: 16.0 of 24.0 GiB used, 8.0 GiB free; kept for production builds: 3.8 GiB", text)
        self.assertIn("10.5 GiB heavy-gpu-11 [low] x", text)
        self.assertIn("1.2 GiB container placeframe-reconstructor-cuda-1 [production builds]", text)
        self.assertIn("pid 99 python3 (outside heavy)", text)


class StopTests(unittest.TestCase):
    """heavy stop (#1071): only the job's own scope, containers or waiting heavy process; never the harness."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        for p in (mock.patch.object(heavy, "DIR", self.data / "heavy"),
                  mock.patch.object(config, "DATA_DIR", self.data),
                  mock.patch.object(config, "HEAVY_SLOTS", "gpu=2,default=4"),
                  mock.patch.object(heavy, "gpu_free_gib", return_value=None)):
            p.start()
            self.addCleanup(p.stop)
        self.stopped, self.killed = [], []
        for p in (mock.patch.object(heavy, "_stop_unit", side_effect=lambda u: self.stopped.append(u) or True),
                  mock.patch.object(heavy.os, "kill", side_effect=lambda pid, sig: self.killed.append((pid, sig))),
                  mock.patch.object(heavy, "_is_heavy", return_value=True)):
            p.start()
            self.addCleanup(p.stop)

    def hold_slot(self, cls, **info):
        s = heavy.take_slot(cls, {"who": "agent", "since": time.time(), **info})
        self.assertIsNotNone(s)
        self.addCleanup(s.release)

    def setup_jobs(self):
        self.hold_slot("gpu", pid=111, unit="heavy-gpu-111", name="research build", prio="low",
                       cmd="python build_job.py", cwd="/w", rerun="heavy --class gpu --prio low -- python build_job.py")
        self.hold_slot("gpu", pid=222, unit="heavy-gpu-222", name="prod masks", prio="prod", cmd="masks")
        self.hold_slot("default", pid=333, unit="heavy-default-333", name="export", prio="normal", cmd="export.py")
        self.hold_slot("default", pid=444, unit="heavy-default-444", name="hold: no local emulator", cmd="sleep inf")
        self.hold_slot("default", pid=555, unit="pf-build-hold-af00", name="hold: big reconstruction af00")
        self.hold_slot("default", pid=666, unit="discord-agent.service", name="sneaky", cmd="x")
        waiter = os.getppid()  # waiting() keeps only files of live pids
        heavy._say_wait({"pid": waiter, "unit": f"heavy-gpu-{waiter}", "who": "agent", "name": "waits",
                         "prio": "normal", "since": time.time()}, "gpu", "a slot")
        return waiter

    def run_stop(self, *argv):
        with mock.patch("sys.stdout", new_callable=__import__("io").StringIO) as out, \
                mock.patch("sys.stderr", new_callable=__import__("io").StringIO) as err:
            rc = heavy.main(["stop", *argv])
        return rc, out.getvalue(), err.getvalue()

    def test_all_nonprod_skips_prod_and_holds_and_never_the_harness(self):
        waiter = self.setup_jobs()
        rc, out, _ = self.run_stop("--all-nonprod", "--why", "demo")
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(self.stopped), ["heavy-default-333", "heavy-gpu-111"])
        self.assertEqual(self.killed, [(waiter, signal.SIGTERM)])  # the waiting job: its heavy process only
        self.assertIn("[prod]: name it", out)
        self.assertIn("a hold, not a job", out)
        self.assertIn("not a heavy job: discord-agent.service", out)
        self.assertIn("rerun: cd /w && heavy --class gpu --prio low -- python build_job.py", out)
        self.assertIn("rerun: unknown (started before heavy recorded it); the command was: export.py", out)
        recs = [json.loads(ln) for ln in (heavy.DIR / "stops.jsonl").read_text().splitlines()]
        self.assertEqual({r["why"] for r in recs}, {"demo"})
        self.assertEqual(len(recs), 3)
        self.assertIn("(demo)", heavy.status())
        mark = heavy._take_stop_mark(111)  # the running job's heavy logs that it was stopped
        self.assertEqual(mark["why"], "demo")
        self.assertIsNone(heavy._take_stop_mark(111))

    def test_class_and_names(self):
        self.setup_jobs()
        self.run_stop("--class", "gpu", "--dry-run")
        self.assertEqual((self.stopped, self.killed), ([], []))  # dry run
        rc, out, _ = self.run_stop("--class", "gpu")
        self.assertEqual(sorted(self.stopped), ["heavy-gpu-111"])
        self.stopped.clear()
        rc, out, _ = self.run_stop("heavy-gpu-222.scope", "333", "no local emulator")  # named: prod, hold too
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(self.stopped), ["heavy-default-333", "heavy-default-444", "heavy-gpu-222"])
        self.stopped.clear()
        rc, out, _ = self.run_stop("big reconstruction", "sneaky")  # not heavy's own scopes: refused
        self.assertEqual(self.stopped, [])
        self.assertIn("not a heavy job: pf-build-hold-af00", out)
        rc, _, err = self.run_stop("nosuchjob")
        self.assertEqual(rc, 1)
        self.assertIn("no running or waiting job matches", err)
        self.assertEqual(self.run_stop()[0], 2)

    def test_waiting_pid_must_be_the_jobs_heavy(self):
        j = {"state": "waiting", "pid": 4242, "unit": "heavy-gpu-1", "class": "gpu"}
        self.assertIn("not stopped", heavy.stop_job(j, "a", ""))
        self.assertEqual(self.killed, [])

    def test_run_records_the_rerun_command(self):
        seen = {}

        def fake_wait(cls, info, *a, **kw):
            seen.update(info)
            return None
        with mock.patch.object(heavy, "_wait_slot", side_effect=fake_wait), \
                mock.patch.object(heavy, "sweep", return_value=[]):
            heavy.run("gpu", ["python", "a b.py"], "8G", "0", None, 1, False, name="n", prio="low", gpu_mem=3.0)
        self.assertEqual(seen["rerun"], "heavy --class gpu --mem 8G --name n --prio low --gpu-mem 3 -- python 'a b.py'")
        with mock.patch.object(heavy, "_wait_slot", side_effect=fake_wait), \
                mock.patch.object(heavy, "sweep", return_value=[]):  # #2672: a --swap other than the default 0 stays
            heavy.run("gpu", ["python", "a b.py"], "8G", "1G", None, 1, False, name="n", prio="low", gpu_mem=3.0)
        self.assertIn("--mem 8G --swap 1G --name n", seen["rerun"])
        self.assertEqual(seen["cwd"], os.getcwd())


@unittest.skipUnless(HAS_SYSTEMD, "needs a systemd user manager")
class RealStopTests(unittest.TestCase):
    def test_stop_frees_the_jobs_scope_and_heavy_exits(self):
        """A real test job of its own (class test-heavy): heavy stop ends its scope; heavy exits."""
        p = isolated_heavy(self, "--mem", "100M", "--max-wait", "0", "--", "sh", "-c", "sleep 300 & sleep 300; wait")
        unit = wait_for_scope(self, p)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)):
            done = heavy.stop_job({"state": "running", "unit": unit, "pid": p.pid, "class": "test-heavy"}, "t", "")
        self.assertIn("stopped", done)
        p.communicate(timeout=60)
        self.assertNotEqual(p.returncode, 0)
        state = subprocess.run(["systemctl", "--user", "is-active", f"{unit}.scope"], capture_output=True, text=True)
        self.assertNotEqual(state.stdout.strip(), "active")


class Fix1181Tests(unittest.TestCase):
    """placeframe #1181: on 12-08 gpu jobs waited 23,824 s with the GPU idle. Behind HEAVY_ADMISSION_1181_FROM."""
    G = 1024 ** 3

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        for p in (mock.patch.object(heavy, "DIR", self.data / "heavy"),
                  mock.patch.object(heavy, "LOG", self.data / "heavy" / "jobs.jsonl"),
                  mock.patch.object(config, "DATA_DIR", self.data),
                  mock.patch.object(config, "HEAVY_SLOTS", "gpu=1,default=2"),
                  mock.patch.object(heavy, "POLL", 0.02), mock.patch.object(heavy, "sweep", return_value=[]),
                  mock.patch.object(heavy, "gpu_free_gib", return_value=20.0),
                  mock.patch.dict(os.environ, {"HEAVY_ADMISSION_1181_FROM": "0", "HEAVY_GPU_IDLE_SLOTS": "1",
                                               "HEAVY_GPU_IDLE_S": "0", "HEAVY_YIELD_S": "0.01"})):
            p.start()
            self.addCleanup(p.stop)

    def test_flag_is_a_start_time(self):
        self.assertTrue(heavy.fix_1181())
        with mock.patch.dict(os.environ, {"HEAVY_ADMISSION_1181_FROM": str(time.time() + 3600)}):
            self.assertFalse(heavy.fix_1181())  # before the start time (the 12-09 demo): off
            self.assertTrue(heavy.fix_1181(now=time.time() + 7200))
        with mock.patch.dict(os.environ, {"HEAVY_ADMISSION_1181_FROM": ""}):
            self.assertFalse(heavy.fix_1181())  # unset: off
        f = self.data / "c.toml"
        f.write_text("[home]\nheavy_admission_1181_from = 1796854500\n")  # 12-09 14:15 PST
        with mock.patch.dict(os.environ, {"HEAVY_ADMISSION_1181_FROM": f"{f}:home.heavy_admission_1181_from"}):
            self.assertFalse(heavy.fix_1181(now=1796854499))
            self.assertTrue(heavy.fix_1181(now=1796854500))

    def test_holds_of_one_container_count_once(self):
        a = {"reason": "big reconstruction e3d69129", "cgroup": "/docker-7e35", "peak": 9 * self.G, "used": 0}
        b = {"reason": "big reconstruction 47683ac6", "cgroup": "/docker-7e35", "peak": 12 * self.G, "used": 0}
        c = {"reason": "other container", "cgroup": "/docker-c972", "peak": 4 * self.G, "used": 0}
        d = {"reason": "big demo mode", "cgroup": "", "peak": None, "used": 0}
        out = heavy.one_per_cgroup([a, b, c, d])
        self.assertEqual(sorted(h["reason"] for h in out),
                         ["big demo mode", "big reconstruction 47683ac6", "other container"])
        e = {**a, "peak": None}
        self.assertEqual(heavy.one_per_cgroup([b, e]), [e])  # no declared peak: the strictest wins

    def test_ram_rule_with_two_holds_of_one_container(self):
        """12-08 02:46-04:28: holds e3d69129 (9 GiB) and 47683ac6 (12 GiB) on one container; newmap A5 (13G) waited."""
        held = [{"slot": "hold.0", "pid": 1, "name": "hold: big reconstruction e3d69129 (6018 images, up to 9 GiB)",
                 "cgroup": "/system.slice/docker-7e35.scope"},
                {"slot": "hold.1", "pid": 2, "name": "hold: big reconstruction 47683ac6 (9294 images, up to 12 GiB)",
                 "cgroup": "/system.slice/docker-7e35.scope"}]
        with mock.patch.dict(os.environ, {"HEAVY_RAM_MAX_FRACTION": "0.9"}), \
                mock.patch.object(heavy, "swap_rate", return_value=0.0), \
                mock.patch.object(heavy, "mem_total", return_value=int(30.4 * self.G)):
            self.assertIsNone(heavy.room("gpu", "13G", held=held, avail=int(18 * self.G)))  # 13 + 12 <= 27.4
            with mock.patch.dict(os.environ, {"HEAVY_ADMISSION_1181_FROM": str(time.time() + 3600)}):
                self.assertIn("RAM rule", heavy.room("gpu", "13G", held=held, avail=int(18 * self.G)))  # 13 + 21

    def test_idle_gpu_slot_when_the_slots_are_full_and_the_gpu_idles(self):
        other = heavy.take_slot("gpu", {"pid": 11, "prio": "low", "name": "newmap A5 (research, low)"})
        self.addCleanup(other.release)
        info = {"pid": os.getpid(), "who": "t", "name": "floorplan-x-segment", "prio": "normal"}
        with mock.patch.object(heavy, "gpu_util", return_value=0.0):
            waits = {}
            slot = heavy._wait_slot("gpu", info, "3.5G", 5.0, False, "normal", None, waits)
            self.assertIsNotNone(slot)
            self.addCleanup(slot.release)
            self.assertEqual(slot.path.name, "gpu.1.lock")  # after the 1 normal slot
            self.assertTrue([h for h in heavy.holders("gpu") if h.get("idle_slot")])
            self.assertIn("idle-GPU slot", heavy.status())
            # 1 idle slot: the next job waits
            self.assertIsNone(heavy._wait_slot("gpu", {**info, "pid": 99}, "3.5G", 0.1, False, "normal", None))
        slot.release()
        with mock.patch.object(heavy, "gpu_util", return_value=60.0):  # the GPU works: no idle slot
            self.assertIsNone(heavy._wait_slot("gpu", info, "3.5G", 0.1, False, "normal", None))
        with mock.patch.object(heavy, "gpu_util", return_value=0.0), \
                mock.patch.dict(os.environ, {"HEAVY_GPU_IDLE_S": "30"}):  # not idle long enough yet
            self.assertIsNone(heavy._wait_slot("gpu", info, "3.5G", 0.1, False, "normal", None))
        with mock.patch.object(heavy, "gpu_util", return_value=0.0), \
                mock.patch.dict(os.environ, {"HEAVY_ADMISSION_1181_FROM": str(time.time() + 3600)}):  # off
            self.assertIsNone(heavy._wait_slot("gpu", info, "3.5G", 0.1, False, "normal", None))
        with mock.patch.object(heavy, "gpu_util", return_value=0.0), \
                mock.patch.object(heavy, "gpu_free_gib", return_value=3.0):  # GPU memory does not fit: no slot
            self.assertIsNone(heavy._wait_slot("gpu", info, "3.5G", 0.1, False, "normal", None))
        with mock.patch.object(heavy, "gpu_util", return_value=0.0):  # not a GPU class: no idle slot
            d1 = heavy.take_slot("default", {"pid": 1}); d2 = heavy.take_slot("default", {"pid": 2})
            self.addCleanup(d1.release); self.addCleanup(d2.release)
            self.assertIsNone(heavy._wait_slot("default", info, "1G", 0.1, False, "normal", None))

    def test_idle_by_mean_utilization(self):
        # placeframe #1872: 12-18 the GPU idled in gaps of seconds between bursts; 60 s without a break was rare
        with mock.patch.dict(os.environ, {"HEAVY_GPU_IDLE_S": "60"}):
            bursty = [(t, 40.0 if t % 20 == 0 else 0.0) for t in range(1000, 1060, 5)]  # mean 13 %
            self.assertFalse(heavy.gpu_quiet(bursty, 1000, 1060))  # unset: <= 5 % all the time
            self.assertTrue(heavy.gpu_quiet([(t, 0.0) for t in range(1000, 1060, 5)], 1000, 1060))
            with mock.patch.dict(os.environ, {"HEAVY_GPU_IDLE_MEAN_PCT": "20"}):
                self.assertTrue(heavy.gpu_quiet(bursty, 1000, 1060))
                self.assertFalse(heavy.gpu_quiet(bursty, 1010, 1060))  # watched for 50 s only
                self.assertFalse(heavy.gpu_quiet([(t, 30.0) for t in range(1000, 1060, 5)], 1000, 1060))
            f = self.data / "c.toml"
            f.write_text("[home]\nheavy_gpu_idle_mean_pct = 20\n")
            with mock.patch.dict(os.environ, {"HEAVY_GPU_IDLE_MEAN_PCT": f"{f}:home.heavy_gpu_idle_mean_pct"}):
                self.assertEqual(heavy.gpu_idle_mean_pct(), 20.0)

    def test_idle_slot_with_a_bursty_gpu(self):
        other = heavy.take_slot("gpu", {"pid": 11, "prio": "low", "name": "frame pass"})
        self.addCleanup(other.release)
        info = {"pid": os.getpid(), "who": "t", "name": "signage ocr views", "prio": "low"}
        polls = iter([0.0, 30.0] * 100)
        with mock.patch.object(heavy, "gpu_util", side_effect=lambda: next(polls)), \
                mock.patch.object(heavy, "gpu_pending_gib", return_value=(0.0, "")), \
                mock.patch.dict(os.environ, {"HEAVY_GPU_IDLE_S": "0.1"}):
            self.assertIsNone(heavy._wait_slot("gpu", info, "3.5G", 0.3, False, "low", 2.0))  # never 0.1 s idle
            with mock.patch.dict(os.environ, {"HEAVY_GPU_IDLE_MEAN_PCT": "20"}):  # mean 15 %
                slot = heavy._wait_slot("gpu", info, "3.5G", 2.0, False, "low", 2.0)
                self.assertIsNotNone(slot)
                self.addCleanup(slot.release)
                self.assertEqual(slot.path.name, "gpu.1.lock")

    def test_idle_slot_keeps_the_declared_gpu_memory_of_running_jobs(self):
        held = [{"slot": "gpu.0", "pid": 11, "unit": "heavy-gpu-11", "name": "floorplan vlm", "gpu_mem": 7.8},
                {"slot": "gpu.1", "pid": 12, "unit": "heavy-gpu-12", "name": "frame pass"},
                {"slot": "gpu-short.0", "pid": 13, "unit": "heavy-gpu-short-13", "name": "person masks", "gpu_mem": 3},
                {"slot": "gpu.2", "pid": 14, "unit": "heavy-gpu-14", "name": "hold: big build", "gpu_mem": 9},
                {"slot": "default.0", "pid": 15, "unit": "heavy-default-15", "name": "cpu job", "gpu_mem": 9}]
        procs = [{"pid": 1, "gib": 2.0, "unit": "heavy-gpu-11"}, {"pid": 2, "gib": 5.0, "unit": "heavy-gpu-12"},
                 {"pid": 3, "gib": 3.7, "unit": None, "container": "pf-edge-gpu"}]
        total, why = heavy.gpu_pending_gib(procs, held)
        self.assertAlmostEqual(total, 5.8 + 3.0)  # vlm 7.8 - 2.0; frame pass uses more than 4.5; masks 3 - 0
        self.assertIn("floorplan vlm 5.8 GiB", why)
        self.assertEqual(heavy.gpu_pending_gib(procs, [held[3], held[4]]), (0.0, ""))  # holds, other classes
        self.assertIsNone(heavy.gpu_room("gpu", 2.0, "low", extra=8.8))  # 20 free >= 3 + 8.8
        self.assertIn("declared by running jobs", heavy.gpu_room("gpu", 2.0, "low", extra=18.0))
        other = heavy.take_slot("gpu", {"pid": 11, "prio": "low", "name": "floorplan vlm"})
        self.addCleanup(other.release)
        info = {"pid": os.getpid(), "who": "t", "name": "signage ocr views", "prio": "low"}
        with mock.patch.object(heavy, "gpu_util", return_value=0.0), \
                mock.patch.object(heavy, "gpu_pending_gib", return_value=(18.0, "floorplan vlm 18.0 GiB")):
            slot = heavy._wait_slot("gpu", info, "3.5G", 0.5, False, "low", 2.0)  # mean rule unset: as before
            self.assertIsNotNone(slot)
            slot.release()
        with mock.patch.object(heavy, "gpu_util", return_value=0.0), \
                mock.patch.object(heavy, "gpu_pending_gib", return_value=(18.0, "floorplan vlm 18.0 GiB")), \
                mock.patch.dict(os.environ, {"HEAVY_GPU_IDLE_MEAN_PCT": "20"}):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertIsNone(heavy._wait_slot("gpu", info, "3.5G", 0.1, False, "low", 2.0))  # 20 < 3 + 18
            self.assertIn("declared and do not use yet", err.getvalue())
        with mock.patch.object(heavy, "gpu_util", return_value=0.0), \
                mock.patch.object(heavy, "gpu_pending_gib", return_value=(10.0, "floorplan vlm 10.0 GiB")), \
                mock.patch.dict(os.environ, {"HEAVY_GPU_IDLE_MEAN_PCT": "20"}):
            slot = heavy._wait_slot("gpu", info, "3.5G", 0.5, False, "low", 2.0)  # 20 >= 3 + 10
            self.assertIsNotNone(slot)
            slot.release()

    def test_an_idle_slot_job_does_not_yield(self):
        normal = heavy.take_slot("gpu", {"pid": 11, "prio": "normal", "since": time.time() - 100})
        idle = heavy.take_idle_slot("gpu", {"pid": 12, "prio": "normal", "since": time.time() - 10})
        self.addCleanup(normal.release)
        self.addCleanup(idle.release)
        other = subprocess.Popen(["sleep", "300"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        heavy._say_wait({"pid": other.pid, "who": "hold", "name": "hold: big reconstruction x", "prio": "prod",
                         "blocked": "slot", "waits_since": time.time() - 10, "since": time.time() - 10}, "gpu", "w")
        time.sleep(0.02)
        self.assertIsNone(heavy.yield_to("gpu", "normal", pid=12))  # the idle-slot job: its slot does not help
        self.assertIsNotNone(heavy.yield_to("gpu", "normal", pid=11))

    def test_wait_reasons(self):
        self.assertEqual(heavy.wait_reason("system health: memory warn (x)", None), "health")
        self.assertEqual(heavy.wait_reason("RAM rule: this job needs 6G + ...", None), "ram")
        self.assertEqual(heavy.wait_reason("big demo mode holds the machine (no declared peak); big", None), "hold")
        self.assertEqual(heavy.wait_reason("a prod job waits for the gpu class first: x (y)", None), "prio")
        self.assertEqual(heavy.wait_reason("the machine pages: swap in + out 40 MB/s", None), "paging")
        self.assertEqual(heavy.wait_reason("GPU memory: 3 GiB free", "gpu-mem"), "gpu-mem")
        self.assertEqual(heavy.wait_reason("all 2 gpu slots are in use", "slot"), "slot")

    def test_the_log_line_has_the_wait_reasons(self):
        held = heavy.take_slot("gpu", {"pid": 11, "prio": "normal"})
        with mock.patch.object(heavy, "gpu_util", return_value=0.0), \
                mock.patch.dict(os.environ, {"HEAVY_GPU_IDLE_SLOTS": "0"}):
            waits = {}
            self.assertIsNone(heavy._wait_slot("gpu", {"pid": os.getpid(), "prio": "normal"}, "1G", 0.15, False,
                                               "normal", None, waits))
        held.release()
        self.assertGreater(waits["waits"]["slot"], 0.1)
        self.assertGreater(waits["waits_gpu_idle"]["slot"], 0.1)
        self.assertEqual(set(waits["waits"]), {"slot"})



class FakeClock:
    """A clock for heavy's own time calls: sleep moves it on at once (no real sleep)."""

    def __init__(self):
        self.now, self.slept = 1_000_000.0, 0.0

    def time(self):
        return self.now

    def sleep(self, sec):
        self.now += sec
        self.slept += sec

    def patch(self):
        return mock.patch.object(heavy, "time", mock.Mock(wraps=time, time=self.time, monotonic=self.time,
                                                          sleep=self.sleep))


class OverrideTests(unittest.TestCase):
    # placeframe #1872: a revert of a HEAVY_* setting must reach agents that inherited the harness's .env at its start

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.file = self.data / "heavy" / "overrides.json"
        self.file.parent.mkdir()
        p = mock.patch.object(heavy, "override_file", return_value=self.file)
        p.start()
        self.addCleanup(p.stop)
        w = mock.patch.object(heavy, "_override_warned", False)
        w.start()
        self.addCleanup(w.stop)
        toml = self.data / "c.toml"
        toml.write_text("[home]\nheavy_gpu_idle_mean_pct = 20\nother = 7\n")
        e = mock.patch.dict(os.environ, {"HEAVY_GPU_IDLE_MEAN_PCT": f"{toml}:home.heavy_gpu_idle_mean_pct",
                                         "HEAVY_GPU_IDLE_SLOTS": "1"})
        e.start()
        self.addCleanup(e.stop)
        self.toml = toml

    def write(self, settings: dict) -> None:
        self.file.write_text(json.dumps({"settings": settings, "reason": "test", "at": "2026-12-21T10:00:00Z"}))

    def test_no_file_uses_the_environment(self):
        self.assertEqual(heavy.gpu_idle_mean_pct(), 20.0)
        self.assertEqual(heavy.gpu_idle_slots(), 1)

    def test_off_wins_over_the_environment(self):
        for off in ("off", "OFF", None, ""):
            self.write({"HEAVY_GPU_IDLE_MEAN_PCT": off})
            self.assertIsNone(heavy.gpu_idle_mean_pct(), off)
            self.assertEqual(heavy.gpu_idle_slots(), 1)  # other keys keep the environment

    def test_a_number_or_a_toml_key(self):
        self.write({"HEAVY_GPU_IDLE_MEAN_PCT": 10, "HEAVY_GPU_IDLE_SLOTS": "0"})
        self.assertEqual(heavy.gpu_idle_mean_pct(), 10.0)
        self.assertEqual(heavy.gpu_idle_slots(), 0)
        self.write({"HEAVY_GPU_IDLE_MEAN_PCT": f"{self.toml}:home.other"})
        self.assertEqual(heavy.gpu_idle_mean_pct(), 7.0)
        with mock.patch.dict(os.environ, {"HEAVY_GPU_IDLE_MEAN_PCT": ""}):
            self.assertEqual(heavy.gpu_idle_mean_pct(), 7.0)  # also when the environment does not set it

    def test_read_at_each_call(self):
        self.write({"HEAVY_GPU_IDLE_MEAN_PCT": "off"})
        self.assertIsNone(heavy.gpu_idle_mean_pct())
        self.file.unlink()
        self.assertEqual(heavy.gpu_idle_mean_pct(), 20.0)

    def test_bad_json_is_no_override_and_one_warning(self):
        for bad in ("{not json", "[1, 2]", json.dumps({"settings": [1]})):
            self.file.write_text(bad)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(heavy.gpu_idle_mean_pct(), 20.0)
                self.assertEqual(heavy.gpu_idle_mean_pct(), 20.0)
            self.assertEqual(err.getvalue().count("bad override file"), 1 if bad == "{not json" else 0)

    def test_a_process_with_the_old_inherited_environment(self):
        # a child with HEAVY_GPU_IDLE_MEAN_PCT in its environment (as an agent of the harness) and the file saying off
        self.write({"HEAVY_GPU_IDLE_MEAN_PCT": "off"})
        code = ("import sys; from pathlib import Path; from harness import config, heavy; "
                "heavy.DIR = Path(sys.argv[1]); print(heavy.gpu_idle_mean_pct(), heavy.gpu_idle_slots())")
        env = {**os.environ, "HARNESS_NO_DOTENV": "1", "PYTHONPATH": str(ROOT)}
        out = subprocess.run([sys.executable, "-c", code, str(self.file.parent)], capture_output=True, text=True,
                             env=env, cwd=ROOT, timeout=60)
        self.assertEqual(out.stdout.split(), ["None", "1"], out.stderr)
        self.file.unlink()
        out = subprocess.run([sys.executable, "-c", code, str(self.file.parent)], capture_output=True, text=True,
                             env=env, cwd=ROOT, timeout=60)
        self.assertEqual(out.stdout.split(), ["20.0", "1"], out.stderr)


class YieldBackoffTests(unittest.TestCase):
    """#1842 (placeframe #1835): a low GPU job yielded 3 times in 8 min; heavy reran it 2 s after each yield and each
    rerun reloaded 8.3 GiB from the HDD. Now a back-off before the rerun, and the GPU memory must fit steadily."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.clock = FakeClock()
        for p in (mock.patch.object(heavy, "DIR", self.data / "heavy"),
                  mock.patch.object(heavy, "LOG", self.data / "heavy" / "jobs.jsonl"),
                  mock.patch.object(config, "DATA_DIR", self.data),
                  mock.patch.object(config, "HEAVY_SLOTS", "gpu=1,default=2"),
                  mock.patch.object(heavy, "sweep", return_value=[]),
                  mock.patch.object(heavy, "gate", return_value=None),
                  mock.patch.object(heavy, "gpu_free_gib", return_value=None),  # never the live GPU
                  mock.patch.object(heavy, "gpu_procs", return_value=None),
                  mock.patch.object(heavy, "gpu_util", return_value=None),
                  mock.patch.object(heavy, "yield_to", return_value=None),
                  self.clock.patch()):
            p.start()
            self.addCleanup(p.stop)

    def test_backoff_doubles_up_to_the_max_and_is_env_configurable(self):
        self.assertEqual([heavy.yield_backoff_s(k) for k in range(0, 7)], [0, 60, 120, 240, 480, 900, 900])
        self.assertEqual((heavy.yield_reset_s(), heavy.yield_steady_s()), (1800, 60))
        with mock.patch.dict(os.environ, {"HEAVY_YIELD_BACKOFF_S": "10", "HEAVY_YIELD_BACKOFF_MAX_S": "25",
                                          "HEAVY_YIELD_RESET_S": "100", "HEAVY_YIELD_STEADY_S": "5"}):
            self.assertEqual([heavy.yield_backoff_s(k) for k in (1, 2, 3)], [10, 20, 25])
            self.assertEqual((heavy.yield_reset_s(), heavy.yield_steady_s()), (100, 5))
        with mock.patch.dict(os.environ, {"HEAVY_YIELD_BACKOFF_S": "0"}):
            self.assertEqual(heavy.yield_backoff_s(3), 0)  # off
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "c.toml"
            f.write_text("[home]\nyield_backoff_s = 30\n")
            with mock.patch.dict(os.environ, {"HEAVY_YIELD_BACKOFF_S": f"{f}:home.yield_backoff_s"}):
                self.assertEqual(heavy.yield_backoff_s(2), 60)

    def run_job(self, run_s: list[float]):
        """heavy.run of a low gpu job; run i lasts run_s[i] s, then yields GPU memory (the last run ends with 0).
        Returns (start times of the runs, stderr text, log record)."""
        starts, procs = [], []
        clock = self.clock

        class Proc:
            pid = 1
            rc = None

            def __init__(self):
                self.end = clock.now + run_s[len(starts) - 1]

            def wait(self, timeout=None):
                if self.rc is None and len(starts) < len(run_s):
                    clock.now += timeout
                    raise subprocess.TimeoutExpired("x", timeout)
                self.rc = 0 if self.rc is None else self.rc
                return self.rc

            def poll(self):
                return self.rc

            @property
            def returncode(self):
                return self.rc

        def popen(args, **kw):
            starts.append(clock.now)
            procs.append(Proc())
            return procs[-1]

        def stop_unit(unit):
            if procs and procs[-1].rc is None and len(starts) < len(run_s):
                procs[-1].rc = -15
            return True

        def gpu_yield(*a):
            return "GPU memory: 0.3 GiB free < 5.0 GiB needed" if clock.now >= procs[-1].end else None

        with mock.patch.object(heavy.subprocess, "Popen", popen), mock.patch.object(heavy, "_stop_unit", stop_unit), \
                mock.patch.object(heavy, "gpu_yield", gpu_yield), mock.patch.object(heavy, "_unit_gone"), \
                mock.patch.object(heavy, "_usage", return_value={}), mock.patch.object(heavy, "_ctr_usage"), \
                mock.patch("sys.stderr") as err:
            rc = heavy.run("gpu", ["true"], "1G", "0", None, max_wait=3600, force=False, prio="low", gpu_mem=6.0)
        self.assertEqual(rc, 0)
        rec = json.loads((self.data / "heavy" / "jobs.jsonl").read_text().splitlines()[-1])
        return starts, "".join(c.args[0] for c in err.write.call_args_list), rec

    def test_rerun_waits_back_off_then_steady_gpu_memory(self):
        with mock.patch.object(heavy, "gpu_room", return_value=None):
            starts, out, rec = self.run_job([100, 100, 100, 0])
        # after run i (100 s): back-off 60, 120, 240 s, then 60 s of GPU memory that fits (5 s polls)
        gaps = [round(b - a - 100) for a, b in zip(starts, starts[1:])]
        for gap, backoff in zip(gaps, (60, 120, 240)):
            self.assertGreaterEqual(gap, backoff + 60)
            self.assertLess(gap, backoff + 60 + 2 * heavy.POLL)
        for k, n in ((1, 60), (2, 120), (3, 240)):
            self.assertIn(f"back-off: waits {n} s after yield {k}", out)
        self.assertIn("a rerun after a yield waits until it fits for 60 s", out)
        self.assertEqual(rec["yielded"], 3)
        self.assertEqual(round(rec["waits"]["backoff"]), 420)
        self.assertEqual(len(list((self.data / "heavy" / "wait").glob("*.json"))), 0)  # no wait file left

    def test_poll_loop_applies_the_build_cpu_limit(self):
        """#2189: the job's poll loop sets the CPUQuota of its scope next to a big build hold."""
        with mock.patch.object(heavy, "gpu_room", return_value=None), \
                mock.patch.object(heavy, "build_cpu_step", return_value=4.0) as step:
            self.run_job([100, 0])  # one run of 100 s (5 s polls), then a short one
        self.assertTrue(step.called)
        unit, prio, cpus, cores = step.call_args_list[0].args
        self.assertEqual((prio, cpus, cores), ("low", None, None))
        self.assertEqual(step.call_args_list[-1].args[3], 4.0)  # the next check knows the value set

    def test_a_long_run_resets_the_back_off(self):
        with mock.patch.dict(os.environ, {"HEAVY_YIELD_STEADY_S": "0"}), \
                mock.patch.object(heavy, "gpu_room", return_value=None):
            starts, out, rec = self.run_job([100, 2000, 100, 0])
        self.assertEqual(out.count("waits 60 s after yield 1"), 2)  # run 2 lasted >= 1800 s: yield 1 again
        self.assertIn("waits 120 s after yield 2", out)
        self.assertNotIn("after yield 3", out)
        self.assertEqual(rec["yielded"], 3)

    def test_steady_gpu_memory_restarts_after_a_break(self):
        fits = iter([True] * 6 + [False] + [True] * 100)  # fits 25 s, a break, then fits
        room = lambda *a: None if next(fits) else "GPU memory: 1.0 GiB free"
        info = {"pid": os.getpid(), "unit": "heavy-gpu-1", "who": "t", "name": "vlm", "prio": "low"}
        t0 = self.clock.now
        with mock.patch.object(heavy, "gpu_room", room), mock.patch("sys.stderr"):
            slot = heavy._wait_slot("gpu", info, "1G", 3600, False, "low", 6.0, {}, steady_s=60)
        self.assertIsNotNone(slot)
        slot.release()
        self.assertGreaterEqual(self.clock.now - t0, 30 + 60)  # the 60 s count starts again after the break
        with mock.patch.object(heavy, "gpu_room", return_value=None):  # steady_s 0 (a first run): no extra wait
            t0 = self.clock.now
            heavy._wait_slot("gpu", info, "1G", 3600, False, "low", 6.0, {}).release()
            self.assertEqual(self.clock.now, t0)

    def test_status_shows_the_back_off(self):
        info = {"pid": os.getpid(), "unit": "heavy-gpu-1", "who": "pf", "name": "signage vlm signs views",
                "prio": "low", "mem": "12G", "since": self.clock.now}
        seen = []
        real = self.clock.sleep

        def sleep(sec):
            if not seen:
                seen.append(heavy.status())
            real(sec)

        with mock.patch.object(heavy.time, "sleep", sleep), mock.patch("sys.stderr") as err, \
                mock.patch.object(heavy, "recent_stops", return_value=[]):
            heavy._backoff_wait("gpu", info, 2)
        self.assertIn("waiting: pf (gpu, low, 12G, 0 min) signage vlm signs views: waits: back-off: waits 120 s after "
                      "yield 2 before the rerun (#1842); 120 s left", seen[0])
        self.assertIn("heavy: back-off: waits 120 s after yield 2", "".join(c.args[0] for c in err.write.call_args_list))
        self.assertEqual(heavy.waiting(), [])


class StopTimeoutTests(unittest.TestCase):
    """#1889: a GPU yield crashed heavy when `systemctl --user stop <unit>.scope` took over 60 s (TimeoutExpired in
    _stop_unit); the job failed instead of running again. Fake systemctl, fake clock: no real systemctl or sleep."""

    def setUp(self):
        YieldBackoffTests.setUp(self)
        self.calls, self.procs, self.kill_works = [], [], True
        for p in (mock.patch.object(heavy.subprocess, "run", self.fake_run),
                  mock.patch.object(heavy.shutil, "which", return_value=None)):  # no docker
            p.start()
            self.addCleanup(p.stop)

    def fake_run(self, args, **kw):
        self.calls.append(args[:3])
        if args[:3] == ["systemctl", "--user", "stop"]:
            self.clock.now += kw["timeout"]
            raise subprocess.TimeoutExpired(args, kw["timeout"])
        if args[:3] == ["systemctl", "--user", "kill"]:
            if self.kill_works and self.procs:
                self.procs[-1].rc = -9
            return mock.Mock(stdout="", returncode=0)
        if args[:3] == ["systemctl", "--user", "is-active"]:
            live = self.procs and self.procs[-1].rc is None
            return mock.Mock(stdout="deactivating\n" if live else "inactive\n", returncode=0 if live else 3)
        raise AssertionError(f"unexpected command {args}")

    def popen(self, args, **kw):
        clock, test = self.clock, self

        class Proc:
            pid, rc, last = 4242, None, len(self.procs) >= 1  # the second run ends by itself

            def wait(self, timeout=None):
                if self.rc is None and self.last:
                    self.rc = 0
                if self.rc is not None:
                    return self.rc
                clock.now += timeout
                raise subprocess.TimeoutExpired("x", timeout)

            def poll(self):
                return self.rc

            def kill(self):
                if test.kill_works:
                    self.rc = -9

            @property
            def returncode(self):
                return self.rc

        self.procs.append(Proc())
        return self.procs[-1]

    def run_job(self):
        gpu_yield = lambda *a: "GPU memory: 0.3 GiB free < 5.0 GiB needed" if len(self.procs) == 1 else None
        with mock.patch.object(heavy.subprocess, "Popen", self.popen), mock.patch.object(heavy, "gpu_yield", gpu_yield), \
                mock.patch.object(heavy, "gpu_room", return_value=None), mock.patch.object(heavy, "_unit_gone"), \
                mock.patch.object(heavy, "_usage", return_value={}), mock.patch.object(heavy, "_ctr_usage"), \
                mock.patch("sys.stderr") as err:
            rc = heavy.run("gpu", ["true"], "1G", "0", None, max_wait=3600, force=False, prio="low", gpu_mem=6.0)
        rec = json.loads((self.data / "heavy" / "jobs.jsonl").read_text().splitlines()[-1])
        return rc, "".join(c.args[0] for c in err.write.call_args_list), rec

    def test_stop_timeout_kills_the_scope_and_returns_true(self):
        self.procs.append(mock.Mock(rc=None))
        with mock.patch("sys.stderr") as err:
            self.assertTrue(heavy._stop_unit("heavy-gpu-1"))
        out = "".join(c.args[0] for c in err.write.call_args_list)
        self.assertEqual([c[2] for c in self.calls], ["stop", "kill", "is-active"])
        self.assertIn("systemctl --user stop heavy-gpu-1.scope: timed out after 60 s; sends SIGKILL", out)
        self.assertIn("heavy-gpu-1.scope stopped after the SIGKILL", out)

    def test_scope_that_stays_live_gives_false_without_a_traceback(self):
        self.kill_works = False
        self.procs.append(mock.Mock(rc=None))
        t0 = self.clock.now
        with mock.patch("sys.stderr") as err:
            self.assertFalse(heavy._stop_unit("heavy-gpu-1"))
        self.assertEqual(self.clock.now - t0, heavy.STOP_TIMEOUT_S + heavy.KILL_WAIT_S)  # fake time only
        self.assertIn("still live 60 s after the SIGKILL", "".join(c.args[0] for c in err.write.call_args_list))

    def test_docker_timeout_does_not_raise(self):
        self.procs.append(mock.Mock(rc=-9))
        runs = [mock.Mock(stdout="")]  # systemctl stop: ok

        def run(args, **kw):
            if args[0] == "docker":
                raise subprocess.TimeoutExpired(args, kw["timeout"])
            return runs.pop()

        with mock.patch.object(heavy.subprocess, "run", run), mock.patch.object(heavy.shutil, "which", return_value="/x"), \
                mock.patch("sys.stderr") as err:
            self.assertTrue(heavy._stop_unit("heavy-gpu-1"))
        self.assertIn("docker stop of the containers labelled heavy.unit=heavy-gpu-1: timed out",
                      "".join(c.args[0] for c in err.write.call_args_list))

    def test_yield_with_a_slow_stop_backs_off_and_runs_again(self):
        rc, out, rec = self.run_job()
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.procs), 2)
        self.assertIn("yielding GPU memory", out)
        self.assertIn("sends SIGKILL to the scope (#1889)", out)
        self.assertIn("back-off: waits 60 s after yield 1", out)
        self.assertEqual(rec["yielded"], 1)
        self.assertNotIn("stuck", rec)

    def test_yield_with_a_scope_that_does_not_stop_ends_with_stuck_rc(self):
        self.kill_works = False
        rc, out, rec = self.run_job()
        self.assertEqual(rc, heavy.STUCK_RC)
        self.assertEqual(len(self.procs), 1)  # no rerun while the old run still lives
        self.assertIn("did not stop", out)
        self.assertIn("the job does not run again; exit 71", out)
        self.assertNotIn("Traceback", out)
        self.assertTrue(rec["stuck"])
        self.assertIsNone(rec["rc"])

    def test_heavy_stop_reports_a_scope_that_does_not_stop(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "DIR", Path(d)), \
                mock.patch.object(heavy, "_stop_unit", return_value=False), \
                mock.patch.object(heavy, "_is_heavy", return_value=False):
            done = heavy.stop_job({"state": "running", "unit": "heavy-gpu-4242", "pid": 4242, "class": "gpu"}, "t", "")
        self.assertEqual(done, "not stopped: heavy-gpu-4242.scope is still live after SIGKILL (#1889)")



class BuildCpuTests(unittest.TestCase):
    """#2189 (placeframe #2183): while a "big reconstruction" hold is active, non-prod scopes share a joint CPU budget."""

    HOLD = {"pid": 1, "name": "hold: big reconstruction 6d515cee (15252 images, up to 21 GiB)", "slot": "gpu.0"}

    def job(self, n, prio="normal"):
        return {"pid": 100 + n, "unit": f"heavy-default-{100 + n}", "name": f"j{n}", "mem": "2G", "prio": prio}

    def test_share_of_the_joint_budget_only_during_a_big_build_hold(self):
        jobs = [self.job(1), self.job(2), self.job(3, "prod"), self.job(4, "low")]
        self.assertEqual(heavy.build_cpu_cores(), 8.0)
        self.assertIsNone(heavy.build_cpu_quota(jobs, "normal", None))  # no hold: no limit
        self.assertEqual(heavy.build_cpu_quota(jobs, "normal", 4), 4)  # no hold: its --cpus
        held = [self.HOLD, *jobs]
        self.assertAlmostEqual(heavy.build_cpu_quota(held, "normal", None), 8 / 3)  # prod and the hold do not count
        self.assertEqual(heavy.build_cpu_quota(held, "normal", 2), 2)  # never more than its own --cpus
        self.assertIsNone(heavy.build_cpu_quota(held, "prod", None))  # prod keeps its limit
        self.assertIsNone(heavy.build_cpu_quota(held, "user-test", None))
        other = [{**self.HOLD, "name": "hold: big demo mode (#1119)"}, *jobs]
        self.assertIsNone(heavy.build_cpu_quota(other, "normal", None))  # another hold: no limit
        expired = [{**self.HOLD, "until": time.time() - 10}, *jobs]
        self.assertIsNone(heavy.build_cpu_quota(expired, "normal", None))
        with mock.patch.dict(os.environ, {"HEAVY_BUILD_CPU_CORES": "0"}):
            self.assertIsNone(heavy.build_cpu_quota(held, "normal", None))  # off
        with mock.patch.dict(os.environ, {"HEAVY_BUILD_CPU_CORES": "12"}):
            self.assertEqual(heavy.build_cpu_quota(held, "normal", None), 4)

    def test_step_sets_the_quota_on_change_and_restores_it_after_the_hold(self):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        jobs = [self.job(1), self.job(2)]
        unit = jobs[0]["unit"]
        with mock.patch.object(heavy.subprocess, "run", side_effect=fake_run), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            cores = heavy.build_cpu_step(unit, "normal", None, None, held=jobs)
            self.assertIsNone(cores)
            self.assertEqual(calls, [])  # no hold: no systemctl call
            cores = heavy.build_cpu_step(unit, "normal", None, cores, held=[self.HOLD, *jobs])
            self.assertEqual(cores, 4)
            cores = heavy.build_cpu_step(unit, "normal", None, cores, held=[self.HOLD, *jobs])  # no change: no call
            cores = heavy.build_cpu_step(unit, "normal", None, cores, held=[self.HOLD, jobs[0]])  # the other ended
            self.assertEqual(cores, 8)
            cores = heavy.build_cpu_step(unit, "normal", None, cores, held=jobs)  # the hold ended
            self.assertIsNone(cores)
            heavy.build_cpu_step(unit, "prod", None, None, held=[self.HOLD, *jobs])  # prod: never touched
        self.assertEqual([c[-1] for c in calls], ["CPUQuota=400%", "CPUQuota=800%", "CPUQuota="])
        self.assertEqual(calls[0][:5], ["systemctl", "--user", "set-property", "--runtime", f"{unit}.scope"])
        self.assertIn("at most 4 cores", err.getvalue())
        self.assertIn("own CPU limit again (none", err.getvalue())

    def test_step_restores_the_own_cpus_limit_and_keeps_the_old_value_on_a_failure(self):
        jobs = [self.job(1), self.job(2), self.job(3)]
        unit = jobs[0]["unit"]
        ok = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(heavy.subprocess, "run", return_value=ok) as run, \
                contextlib.redirect_stderr(io.StringIO()):
            cores = heavy.build_cpu_step(unit, "low", 6, 6, held=[self.HOLD, *jobs])
            self.assertAlmostEqual(cores, 8 / 3)
            self.assertEqual(heavy.build_cpu_step(unit, "low", 6, cores, held=jobs), 6)
            self.assertEqual(run.call_args_list[-1].args[0][-1], "CPUQuota=600%")
        bad = subprocess.CompletedProcess([], 1, "", "Unit not loaded")
        with mock.patch.object(heavy.subprocess, "run", return_value=bad), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(heavy.build_cpu_step(unit, "low", 6, 6, held=[self.HOLD, *jobs]), 6)
        self.assertIn("Unit not loaded", err.getvalue())


class UserBusEnvTests(unittest.TestCase):
    """#2341: cron callers have no user bus env; heavy sets defaults and keeps values that are set."""

    def test_defaults_when_unset(self):
        env = heavy.user_bus_env({"HOME": "/h"})
        self.assertEqual(env["XDG_RUNTIME_DIR"], f"/run/user/{os.getuid()}")
        self.assertEqual(env["DBUS_SESSION_BUS_ADDRESS"], f"unix:path=/run/user/{os.getuid()}/bus")

    def test_empty_counts_as_unset(self):
        env = heavy.user_bus_env({"XDG_RUNTIME_DIR": "", "DBUS_SESSION_BUS_ADDRESS": ""})
        self.assertEqual(env["XDG_RUNTIME_DIR"], f"/run/user/{os.getuid()}")

    def test_set_values_stay(self):
        env = heavy.user_bus_env({"XDG_RUNTIME_DIR": "/x", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/y"})
        self.assertEqual(env, {"XDG_RUNTIME_DIR": "/x", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/y"})

    def test_bus_follows_set_runtime_dir(self):
        env = heavy.user_bus_env({"XDG_RUNTIME_DIR": "/x"})
        self.assertEqual(env["DBUS_SESSION_BUS_ADDRESS"], "unix:path=/x/bus")

    def test_main_sets_os_environ(self):
        with mock.patch.dict(os.environ, clear=False):
            os.environ.pop("XDG_RUNTIME_DIR", None)
            os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)
            with mock.patch.object(heavy, "status", return_value="ok"), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(heavy.main(["status"]), 0)
            self.assertEqual(os.environ["XDG_RUNTIME_DIR"], f"/run/user/{os.getuid()}")
            self.assertIn("DBUS_SESSION_BUS_ADDRESS", os.environ)

    def test_cron_like_subprocess(self):
        """A real `env -i` child: heavy's main gives the env to its children (systemd-run is mocked out)."""
        code = ("import os, sys; sys.path.insert(0, sys.argv[1]); from harness import heavy; "
                "heavy.status = lambda: 'ok'; heavy.main(['status']); "
                "print(os.environ['XDG_RUNTIME_DIR'], os.environ['DBUS_SESSION_BUS_ADDRESS'])")
        out = subprocess.run(["env", "-i", "PATH=/usr/bin:/bin", sys.executable, "-c", code, str(ROOT)],
                             capture_output=True, text=True, timeout=60)
        uid = os.getuid()
        self.assertIn(f"/run/user/{uid} unix:path=/run/user/{uid}/bus", out.stdout, out.stderr)


class LeaseTests(unittest.TestCase):
    """#2359: the public in-process slot API heavy.Lease."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for p in (mock.patch.object(heavy, "DIR", Path(self.tmp.name)),
                  mock.patch.object(heavy, "slots", lambda: {"default": 3, "hdd-io": 1})):
            p.start()
            self.addCleanup(p.stop)
        self.t = 0.0

    def clock(self):
        return self.t

    def sleep(self, s):
        self.t += s

    def lease(self, **kw):
        return heavy.Lease("hdd-io", "copy x", clock=self.clock, sleep=self.sleep, **kw)

    def test_take_and_give_back(self):
        with self.lease(prio="prod", kind="reredact") as a:
            self.assertTrue(a.got)
            (h,) = heavy.holders("hdd-io")
            self.assertEqual((h["prio"], h["kind"], h["unit"], h["name"]), ("prod", "reredact", "", "copy x"))
            a.release()
            a.release()  # idempotent
            self.assertEqual(heavy.holders("hdd-io"), [])
        self.assertEqual(heavy.holders("hdd-io"), [])

    def test_busy_slot_waits_until_the_limit_then_gives_up(self):
        seen = []
        with self.lease() as a:
            b = self.lease(max_wait_s=12, poll_s=5, on_wait=seen.append)
            self.assertFalse(b.take())
            self.assertEqual((b.got, b.waited, b.said), (False, 12.0, True))
            self.assertIn("the hdd-io slot is in use: copy x", b.why)
            self.assertEqual(len(seen), 1)
            self.assertEqual(heavy.waiting(), [])  # the wait file is gone after take()
            self.assertTrue(a.got)

    def test_zero_wait_is_one_try_without_a_wait_file(self):
        with self.lease():
            b = self.lease(max_wait_s=0, on_wait=mock.Mock())
            self.assertFalse(b.take())
            b.on_wait.assert_not_called()

    def test_a_higher_priority_waiter_goes_first(self):
        heavy._say_wait({"pid": os.getppid(), "prio": "prod", "name": "redo", "who": "x"}, "hdd-io", "waits")
        self.addCleanup(heavy._say_wait, {"pid": os.getppid()}, "hdd-io", None)
        b = self.lease(prio="normal", max_wait_s=0)
        self.assertFalse(b.take())
        self.assertIn("a prod job waits for the hdd-io class first", b.why)
        self.assertTrue(self.lease(prio="prod").take())

    def test_the_wait_file_tells_lower_jobs_to_wait(self):
        files = []

        def sleep(s):
            files.extend(heavy.waiting())
            self.t += s

        with self.lease():
            b = heavy.Lease("hdd-io", "redo", prio="prod", max_wait_s=5, poll_s=5, blocked="hdd-slot",
                            clock=self.clock, sleep=sleep)
            b.take()
        self.assertEqual((files[0]["prio"], files[0]["blocked"], files[0]["class"]), ("prod", "hdd-slot", "hdd-io"))

    def test_unknown_prio_is_refused(self):
        with self.assertRaises(ValueError):
            heavy.Lease("hdd-io", "x", prio="urgent")


class WaitPollTests(unittest.TestCase):
    """#2488: a waiting job checks every POLL s for WAIT_SLOW_AFTER_S, then every WAIT_POLL_SLOW_X * POLL s (prod:
    always POLL); a released slot of its class wakes it at once; settings do not parse the toml file at each poll."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        for p in (mock.patch.object(heavy, "DIR", self.data / "heavy"),
                  mock.patch.object(config, "HEAVY_SLOTS", "default=1"),
                  mock.patch.object(heavy, "gate", return_value=None),
                  mock.patch.object(heavy, "fix_1181", return_value=False)):
            p.start()
            self.addCleanup(p.stop)

    def checks(self, prio: str, max_wait: float) -> list[float]:
        """The (fake) times of the room checks of a job that waits for RAM for max_wait s."""
        now = [1000.0]
        seen = []

        def sleep(d):
            now[0] += d

        def room(*a, **kw):
            seen.append(now[0])
            return "RAM rule: this job needs 10G"

        fake = mock.Mock(wraps=time, sleep=sleep, time=lambda: now[0], monotonic=lambda: now[0])
        info = {"pid": os.getpid(), "unit": "heavy-default-1", "who": "t", "name": "t", "cmd": "true", "mem": "10G"}
        with mock.patch.object(heavy, "time", fake), mock.patch.object(heavy, "room", room), mock.patch("sys.stderr"):
            self.assertIsNone(heavy._wait_slot("default", info, "10G", max_wait, False, prio, None))
        return seen

    def test_waiting_job_does_not_poll_faster_than_the_interval(self):
        seen = self.checks("low", 600.0)
        gaps = [(t - seen[0], b - t) for t, b in zip(seen, seen[1:])]
        for waited, gap in gaps:
            want = heavy.POLL if waited < heavy.WAIT_SLOW_AFTER_S else heavy.POLL * heavy.WAIT_POLL_SLOW_X
            if seen[0] + waited + gap < seen[-1]:  # the last gap ends at max_wait
                self.assertGreaterEqual(gap, want - 1e-6, (waited, gap))
        self.assertLessEqual(len(seen), 120 / heavy.POLL + 480 / (heavy.POLL * heavy.WAIT_POLL_SLOW_X) + 2)
        self.assertGreaterEqual(seen[-1] - seen[0], 600.0)  # it still gives up at max_wait, not before

    def test_prod_job_keeps_the_short_interval(self):
        seen = self.checks("prod", 300.0)
        self.assertTrue(all(abs((b - a) - heavy.POLL) < 1e-6 for a, b in zip(seen, seen[1:-1])))
        self.assertEqual(heavy.wait_poll_s("prod", 1e6), heavy.POLL)
        self.assertEqual(heavy.wait_poll_s("low", 1e6), heavy.POLL * heavy.WAIT_POLL_SLOW_X)
        self.assertEqual(heavy.wait_poll_s("normal", 10), heavy.POLL)

    def test_released_slot_wakes_the_waiters_of_its_class(self):
        slept = []
        s = heavy.Slot("default", 0)
        self.assertTrue(s.try_take({"pid": 1}))

        def sleep(d):
            slept.append(d)
            if len(slept) == 2:
                heavy.wake_waiters("gpu")  # another class: no wake
            if len(slept) == 3:
                s.release()

        with heavy_sleep(sleep):
            heavy._wait_tick("default", 15.0, 600.0)
        self.assertEqual(len(slept), 3)  # it stopped at the release, not after 15 s
        slept.clear()
        with heavy_sleep(sleep):
            heavy._wait_tick("default", 15.0, 2.5)  # never past max_wait
        self.assertAlmostEqual(sum(slept), 2.5)

    def test_toml_setting_is_parsed_once_until_the_file_changes(self):
        f = self.data / "c.toml"
        f.write_text("[home]\nx = 1.5\n")
        import tomllib
        real = tomllib.loads
        with mock.patch.dict(os.environ, {"HEAVY_T2488": f"{f}:home.x"}), \
                mock.patch.object(tomllib, "loads", side_effect=real) as loads:
            self.assertEqual(heavy.setting("HEAVY_T2488"), 1.5)
            self.assertEqual(heavy.setting("HEAVY_T2488"), 1.5)
            self.assertEqual(loads.call_count, 1)
            f.write_text("[home]\nx = 2.25\n")
            self.assertEqual(heavy.setting("HEAVY_T2488"), 2.25)  # a change applies at the next read
            self.assertEqual(loads.call_count, 2)


class RankTests(unittest.TestCase):
    """placeframe work item 2523: one rank scale (heavy.rank, heavy.outranks) for every rule that compares
    priorities. These tests pin the order: phone prod > other prod (= containers, build holds) > normal > low."""

    PHONE_PROD = {"prio": "prod", "first": True}
    PROD = {"prio": "prod"}
    CONTAINER = {"container": True}
    HOLD = {"hold": True}
    NORMAL = {"prio": "normal"}
    NORMAL_FIRST = {"prio": "normal", "first": True}
    LOW = {"prio": "low"}
    TEST_RUN = {"prio": "low"}  # #2527: test runs (app suite, workflow checks) run as --prio low in their own class

    def test_order(self):
        order = [self.PHONE_PROD, self.PROD, self.NORMAL, self.LOW]
        for i, a in enumerate(order):
            for b in order[i + 1:]:
                self.assertTrue(heavy.outranks(a, b), (a, b))
                self.assertFalse(heavy.outranks(b, a), (b, a))
            self.assertFalse(heavy.outranks(a, dict(a)))  # equal ranks: neither goes first

    def test_containers_and_build_holds_rank_as_prod(self):
        for top in (self.CONTAINER, self.HOLD):
            self.assertTrue(heavy.outranks(top, self.LOW))
            self.assertTrue(heavy.outranks(top, self.NORMAL))
            self.assertFalse(heavy.outranks(top, self.PROD))
            self.assertFalse(heavy.outranks(self.PROD, top))
            self.assertTrue(heavy.outranks(self.PHONE_PROD, top))
            self.assertTrue(heavy.is_prod(top))
            self.assertTrue(heavy.outranks({**top, "prio": "low"}, self.NORMAL))  # the marker wins over a prio

    def test_first_mark_stays_inside_its_priority(self):
        self.assertTrue(heavy.outranks(self.NORMAL_FIRST, self.NORMAL))
        self.assertTrue(heavy.outranks(self.PROD, self.NORMAL_FIRST))
        self.assertTrue(heavy.outranks(self.NORMAL_FIRST, self.LOW))
        # first=False: the rules that the mark does not change (yields, memory preemption, compute yield)
        self.assertFalse(heavy.outranks(self.PHONE_PROD, self.PROD, first=False))
        self.assertTrue(heavy.outranks(self.PHONE_PROD, self.NORMAL, first=False))

    def test_names_and_defaults(self):
        self.assertEqual(heavy.rank("prod"), heavy.rank(self.PROD))
        self.assertEqual(heavy.rank(None), heavy.rank("normal"))
        self.assertEqual(heavy.rank({}), heavy.rank("normal"))
        self.assertEqual(heavy.rank("bogus"), heavy.rank("normal"))
        self.assertEqual(heavy.rank("PROD"), heavy.rank("prod"))
        self.assertEqual(heavy.rank("low"), 0)
        self.assertEqual(heavy.rank(self.PHONE_PROD), heavy.RANK_STEP * heavy.PRIOS["prod"] + 1)
        self.assertEqual([heavy.is_prod(p) for p in ("low", "normal", "prod", None)], [False, False, True, False])

    def test_test_runs_rank_below_production_and_user_facing_jobs(self):
        for above in (self.PHONE_PROD, self.PROD, self.CONTAINER, self.HOLD, self.NORMAL):
            self.assertTrue(heavy.outranks(above, self.TEST_RUN), above)

    def test_every_rule_uses_the_one_scale(self):
        from harness import heavy_gpu as G
        for p in heavy.PRIOS:
            self.assertEqual(G.prio_rank(p), heavy.rank(p, first=False))  # compute yield (#2509)
        c = {"requeue_max": 3}
        ws = [{"prio": p, "requeues": 0, "since": float(i)} for i, p in enumerate(["low", "normal", "prod", "low"])]
        self.assertEqual([w["prio"] for w in G.queue(ws, 0.0, c)], ["prod", "normal", "low", "low"])  # GPU queue


if __name__ == "__main__":
    unittest.main()
