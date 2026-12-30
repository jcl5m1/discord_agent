"""Disk IO: IO pressure, the top IO users per cgroup (MB/s, owners) and the busy disks; the disk-stall alert.

    .venv/bin/python -m unittest tests.test_iomon
"""

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from harness import health, iomon, watchdog

CID = "a" * 64
MB = 1_000_000


class IoSamplerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        cg = self.d / "cg"
        self.container = cg / "system.slice" / f"docker-{CID}.scope"
        self.user = cg / "user.slice" / "user-1000.slice" / "user@1000.service"
        for p in (self.container, self.user / "app.slice" / "x.scope", cg / "system.slice" / "empty.service"):
            p.mkdir(parents=True)
        (cg / "io.stat").write_text("252:1 rbytes=1 wbytes=1\n")  # the root: never read
        (cg / "system.slice" / "io.stat").write_text("252:1 rbytes=999999999999 wbytes=0\n")  # a parent: skipped
        (self.container / "cgroup.procs").write_text("4242\n")
        (cg / "system.slice" / "empty.service" / "io.stat").write_text("")
        (self.d / "block" / "sda").mkdir(parents=True)
        (self.d / "block" / "dm-1").mkdir(parents=True)
        (self.d / "block" / "loop0").mkdir(parents=True)
        dev = self.d / "dev"
        dev.mkdir()
        dm = self.d / "devices" / "dm-1"
        (dm / "dm").mkdir(parents=True)
        (dm / "dm" / "name").write_text("hdd12t-data\n")
        (dev / "252:1").symlink_to(dm)
        (self.d / "devices" / "sda").mkdir()
        (dev / "8:0").symlink_to(self.d / "devices" / "sda")
        patches = [mock.patch.object(iomon, "CG_ROOT", cg), mock.patch.object(iomon, "SYS_BLOCK", self.d / "block"),
                   mock.patch.object(iomon, "SYS_DEV", dev), mock.patch.object(iomon, "DISKSTATS", self.d / "diskstats"),
                   mock.patch.object(iomon, "PSI_PATH", self.d / "io"),
                   mock.patch.object(iomon, "_under_dm", return_value={"8:3", "8:0"}),
                   mock.patch.dict(iomon._names, clear=True)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def write(self, minio_read, user_read, busy_ms, sectors):
        (self.container / "io.stat").write_text(f"8:3 rbytes={minio_read} wbytes=0\n"  # under LVM: not counted twice
                                                f"252:1 rbytes={minio_read} wbytes={minio_read // 2450} rios=1\n")
        (self.user / "io.stat").write_text(f"252:1 rbytes={user_read} wbytes=0\n")
        (self.d / "diskstats").write_text(
            f"   8       0 sda 1 0 {sectors} 0 1 0 0 0 0 {busy_ms} 0\n"
            f"   8       3 sda3 1 0 {sectors} 0 1 0 0 0 0 {busy_ms} 0\n"
            f" 252       1 dm-1 1 0 {sectors} 0 1 0 0 0 0 {busy_ms} 0\n"
            f"   7       0 loop0 1 0 5 0 1 0 0 0 0 5 0\n")

    def run_samples(self, steps, io_by_step, cgroup_lines=None):
        """Samples at t=100, 110, ...; steps: write() arguments; io_by_step: {pid: (read, written)} per step.

        Returns (the report, the pid sets that proc_bytes read)."""
        s = iomon.Sampler()
        clock = iter(100.0 + 10 * i for i in range(len(steps)))
        asked, step = [], [0]

        def proc_bytes(pids):
            asked.append(set(pids))
            return {p: v for p, v in io_by_step[step[0]].items() if p in pids}

        with mock.patch.object(iomon, "proc_bytes", side_effect=proc_bytes), \
                mock.patch.object(iomon.time, "monotonic", side_effect=lambda: next(clock)):
            for i, args in enumerate(steps):
                step[0] = i
                self.write(*args)
                for path, text in (cgroup_lines or {}).items():
                    (path / "io.stat").write_text(text(i))
                s.sample()
            with mock.patch("harness.owners.owner", side_effect=lambda pid, ctx, cg=None: f"owner of {pid or cg}"), \
                    mock.patch.object(iomon, "Path", wraps=Path) as P:
                P.side_effect = lambda p, *a: Path(self.d / "cmd") if str(p).endswith("cmdline") else Path(p, *a)
                (self.d / "cmd").write_bytes(b"minio\0server\0/data")
                return s.report(ctx=object()), asked

    def test_top_io_users_with_owners_and_busy_disks(self):
        (self.user / "app.slice" / "x.scope" / "cgroup.procs").write_text("77\n78\n")
        steps = [(0, 0, 0, 0), (2450 * MB, 20 * MB, 9700, 2470 * MB // 512),
                 (4900 * MB, 40 * MB, 19400, 2 * 2470 * MB // 512)]
        io = [{}, {77: (0, 0), 78: (0, 0)}, {77: (20 * MB, 0), 78: (100, 0)}]
        report, asked = self.run_samples(steps, io)
        self.assertEqual(asked, [set(), {4242, 77, 78}, {4242, 77, 78}])  # only the pids of the busy cgroups
        top = report["top_io"]
        self.assertEqual(top[0]["read_mbs"], 245.0)
        self.assertEqual(top[0]["write_mbs"], 0.1)
        self.assertEqual(top[0]["device"], "hdd12t-data")
        self.assertEqual((top[0]["pid"], top[0]["owner"]), (4242, "owner of 4242"))
        self.assertEqual((top[1]["pid"], top[1]["read_mbs"]), (77, 2.0))  # a process of the aggregate user@1000
        self.assertEqual(top[1]["cgroup"], "/user.slice/user-1000.slice/user@1000.service/app.slice/x.scope")
        self.assertEqual(len(top), 2)  # the parent system.slice and process 78 (under 1 MB/s) are not listed
        self.assertEqual([d["device"] for d in report["disks"]], ["sda", "hdd12t-data"])
        self.assertEqual(report["disks"][0]["busy_pct"], 97)
        lines = iomon.fmt_users(top)
        self.assertIn("read 245.0 MB/s, write 0.1 MB/s on hdd12t-data [owner: owner of 4242] pid 4242: minio server /data",
                      lines[0])
        self.assertIn("hdd12t-data 97% busy (read 247.0 MB/s", iomon.fmt_disks(report["disks"]))

    def cron(self, pids):
        cron = self.d / "cg" / "system.slice" / "cron.service"
        cron.mkdir()
        (cron / "cgroup.procs").write_text("".join(f"{p}\n" for p in pids))
        return {cron: lambda i: f"252:1 rbytes={i * 400 * MB} wbytes=0\n"}  # 40 MB/s

    def test_shared_cgroup_names_the_process_that_does_the_io(self):
        # cron.service: sampler.py (14265, first, little IO), watchdog.py (1858104, the IO), and an unreadable pid
        lines = self.cron([14265, 1858104, 99])
        steps = [(0, 0, 0, 0)] * 3
        io = [{}, {14265: (0, 0), 1858104: (0, 0)}, {14265: (1000, 0), 1858104: (300 * MB, 0)}]
        report, _ = self.run_samples(steps, io, lines)
        top = report["top_io"]
        self.assertEqual([(u.get("pid"), u["read_mbs"]) for u in top], [(1858104, 30.0), (None, 10.0)])
        self.assertEqual(top[1]["cgroup"], "/system.slice/cron.service")  # the IO no readable process explains
        self.assertEqual(top[1]["nprocs"], 3)
        self.assertNotIn(14265, [u.get("pid") for u in top])
        self.assertIn("pid 1858104: minio", iomon.fmt_users(top)[0])
        self.assertTrue(iomon.fmt_users(top)[1].endswith(
            "[owner: owner of /system.slice/cron.service] cgroup /system.slice/cron.service, 3 processes"))

    def test_shared_cgroup_with_unreadable_processes_names_no_pid(self):
        lines = self.cron([14265, 1858104])
        report, _ = self.run_samples([(0, 0, 0, 0)] * 3, [{}, {}, {}], lines)
        (u,) = report["top_io"]
        self.assertEqual((u["pid"], u["cmd"], u["nprocs"], u["read_mbs"]), (None, "", 2, 40.0))
        self.assertIn("cgroup /system.slice/cron.service, 2 processes", iomon.fmt_users([u])[0])

    def test_a_cgroup_busy_for_one_sample_only_has_no_pid_rates_yet(self):
        lines = self.cron([14265, 1858104])
        report, asked = self.run_samples([(0, 0, 0, 0)] * 2, [{}, {14265: (0, 0), 1858104: (5 * MB, 0)}], lines)
        self.assertEqual(asked, [set(), {14265, 1858104}])
        self.assertEqual([(u["pid"], u["nprocs"]) for u in report["top_io"]], [(None, 2)])

    def test_unreadable_and_vanished_files_are_quiet(self):
        s = iomon.Sampler()
        s.sample()  # no io.stat of the leaves, no diskstats
        s.sample()
        self.assertEqual(s.rates(), ([], []))
        self.assertEqual(iomon.psi(), (None, None))
        (self.d / "io").write_text("some avg10=95.10 avg60=90 avg300=40 total=1\nfull avg10=88.00 avg60=1 avg300=1 total=1\n")
        self.assertEqual(iomon.psi(), (95.1, 88.0))


class ProcBytesTests(unittest.TestCase):
    """proc_bytes sums the live thread counters: IO of reaped children does not go to the parent (#2134)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.proc = Path(tmp.name)
        patch = mock.patch.object(iomon, "PROC", self.proc)
        patch.start()
        self.addCleanup(patch.stop)

    def io(self, path, rd, wr):
        path.mkdir(parents=True, exist_ok=True)
        (path / "io").write_text(f"rchar: 1\nwchar: 1\nsyscr: 1\nsyscw: 1\nread_bytes: {rd}\n"
                                 f"write_bytes: {wr}\ncancelled_write_bytes: 0\n")

    def parent(self, process_read):
        """pid 500 (the bot): two threads read 1 MB; the process count also holds the reaped children."""
        self.io(self.proc / "500", process_read, 4 * MB)
        self.io(self.proc / "500" / "task" / "500", 1 * MB, 1 * MB)
        self.io(self.proc / "500" / "task" / "501", 0, 2 * MB)

    def test_reaped_child_io_does_not_go_to_the_parent(self):
        self.parent(5 * MB)
        before = iomon.proc_bytes([500])
        self.parent(5 * MB + 870 * MB)  # a claude CLI child read 870 MB and was reaped
        after = iomon.proc_bytes([500])
        self.assertEqual(before, {500: (1 * MB, 3 * MB)})
        self.assertEqual(after, before)
        self.assertEqual(iomon._io_bytes(self.proc / "500" / "io")[0], 875 * MB)  # the process count jumps

    def test_rate_of_the_parent_is_zero_in_the_sampler(self):
        self.parent(5 * MB)
        pr0 = iomon.proc_bytes([500])
        self.parent(875 * MB)
        pr1 = iomon.proc_bytes([500])
        users = iomon._attribute("/bot.service", 87e6, 0, "nvme0n1", {500: "/bot.service", 600: "/bot.service"},
                                 pr0, pr1, 10.0)
        self.assertEqual([u.get("pid") for u in users], [None])  # the IO stays on the cgroup, not on the bot

    def test_fallback_to_process_io_when_task_files_are_unreadable(self):
        self.io(self.proc / "700", 9 * MB, 0)  # no task directory
        self.io(self.proc / "800", 7 * MB, 0)
        (self.proc / "800" / "task" / "800").mkdir(parents=True)  # a task without a readable io file
        self.assertEqual(iomon.proc_bytes([700, 800, 900]), {700: (9 * MB, 0), 800: (7 * MB, 0)})


class DiskStallAlertTests(unittest.TestCase):
    STATE = {"level": "critical", "cause": "io", "reasons": ["disk stall: tasks waited for disk IO 95% of the time"],
             "top_mem": [], "actions": [], "disks": [{"device": "hdd12t-data", "busy_pct": 97, "read_mbs": 245.0,
                                                      "write_mbs": 1.0}],
             "top_io": [{"read_mbs": 245.0, "write_mbs": 0.0, "device": "hdd12t-data", "pid": 4242, "cmd": "minio",
                         "owner": "container placeframe-minio-1"}]}

    def check(self, prev, state):
        with mock.patch.object(health, "read_state", return_value={**state, "ts": time.time()}), \
                mock.patch.object(watchdog, "_post_all") as post, \
                mock.patch.object(watchdog.config, "HEARTBEAT_PATH", Path("/nonexistent")):
            return watchdog._check_health(prev, time.time()), post

    def test_disk_stall_alert_names_the_io_users(self):
        key, post = self.check("ok", self.STATE)
        self.assertEqual(key, "critical:io")
        text = post.call_args.args[1]
        self.assertIn("system health critical (disk stall)", text)
        self.assertIn("hdd12t-data 97% busy", text)
        self.assertIn("read 245.0 MB/s", text)
        self.assertIn("placeframe-minio-1", text)
        self.assertIn("No memory action", text)
        self.assertNotIn("Top memory", text)

    def test_cause_change_alerts_again_but_not_a_repeat(self):
        self.assertFalse(self.check("critical:io", self.STATE)[1].called)
        key, post = self.check("critical:io", {**self.STATE, "cause": "memory", "reasons": ["only 4.0% of RAM available"]})
        self.assertEqual(key, "critical")
        self.assertIn("Top memory", post.call_args.args[1])


class UserSliceLeafTests(unittest.TestCase):
    """#2662: /user.slice has io.stat, its children not; the IO is split per leaf cgroup (memory.stat, /proc io)."""

    def setUp(self):
        base = Path.home() / ".cache"
        base.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=base, prefix="test_iomon_")
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        cg = self.d / "cg"
        self.us = cg / "user.slice"
        app = self.us / "user-1000.slice" / "user@1000.service" / "app.slice"
        self.worker = app / "app-pf\\x2djob\\x2dworker.slice" / "pf-job-worker@3.service"
        self.agent = app / "agent-harness_2-51ac73ad.scope"
        self.session = self.us / "user-1000.slice" / "session-7.scope"
        self.ended = app / "run-u42.service"
        for p in (self.worker, self.agent, self.session, self.ended):
            p.mkdir(parents=True)
        (self.worker / "cgroup.procs").write_text("300\n")
        (self.agent / "cgroup.procs").write_text("400\n401\n")
        (self.session / "cgroup.procs").write_text("500\n")
        dm = self.d / "devices" / "dm-0"
        (dm / "dm").mkdir(parents=True)
        (dm / "dm" / "name").write_text("ubuntu--vg-ubuntu--lv\n")
        (self.d / "dev").mkdir()
        (self.d / "dev" / "252:0").symlink_to(dm)
        (self.d / "block").mkdir()
        (self.d / "meminfo").write_text("MemTotal: 1 kB\nDirty:  61035 kB\nWriteback:  9766 kB\n")
        patches = [mock.patch.object(iomon, "CG_ROOT", cg), mock.patch.object(iomon, "SYS_BLOCK", self.d / "block"),
                   mock.patch.object(iomon, "SYS_DEV", self.d / "dev"),
                   mock.patch.object(iomon, "DISKSTATS", self.d / "diskstats"),
                   mock.patch.object(iomon, "VMSTAT", self.d / "vmstat"),
                   mock.patch.object(iomon, "MEMINFO", self.d / "meminfo"),
                   mock.patch.object(iomon, "PAGE", 4096),
                   mock.patch.object(iomon, "_under_dm", return_value=set()),
                   mock.patch.dict(iomon._names, clear=True)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def mem(path, swpout=0, swpin=0, dirty=0, wb=0):
        (path / "memory.stat").write_text(f"anon 1\nfile_dirty {dirty}\nfile_writeback {wb}\npswpin {swpin}\n"
                                          f"pswpout {swpout}\nworkingset_refault_anon 0\n")

    def step(self, i):
        """Step i at t=100+10i: user.slice writes 72 MB/s; the worker swaps out 50 MB/s; the agent's pid 401
        writes 20 MB/s; the session holds 300 MB dirty; the ended unit's counters stay flat."""
        pages = 500 * MB // 4096
        (self.us / "io.stat").write_text(f"252:0 rbytes={i * 164 * MB} wbytes={i * 720 * MB}\n")
        self.mem(self.worker, swpout=i * pages, swpin=i * pages // 5)
        self.mem(self.agent)
        self.mem(self.session, dirty=300 * MB)
        self.mem(self.ended)
        (self.d / "vmstat").write_text(f"nr_free_pages 1\npswpin {i * pages // 5}\npswpout {i * pages}\n")
        (self.d / "diskstats").write_text(f" 252 0 dm-0 1 0 {i * 164 * MB // 512} 0 1 0 {i * 720 * MB // 512} 0 0 {i * 9000} 0\n")

    def report(self, steps=3):
        s = iomon.Sampler()
        clock = iter(100.0 + 10 * i for i in range(steps))
        io = {400: (0, 0), 401: (0, 0), 300: (0, 0), 500: (0, 0)}
        with mock.patch.object(iomon.time, "monotonic", side_effect=lambda: next(clock)):
            for i in range(steps):
                if i == 2:
                    io = {**io, 401: (0, 200 * MB)}
                with mock.patch.object(iomon, "proc_bytes", side_effect=lambda pids: {p: io[p] for p in pids if p in io}):
                    self.step(i)
                    s.sample()
        names = {"pf-job-worker@3": "unit pf-job-worker@3", "agent-harness": "agent harness-2",
                 "session-7": "a terminal or SSH session"}

        def owner(pid, ctx, cg=None):
            return next((v for k, v in names.items() if k in (cg or "")), "?")

        with mock.patch("harness.owners.owner", side_effect=owner):
            return s.report(ctx=object())

    def test_aggregate_line_names_the_top_leaf_writers(self):
        rep = self.report()
        agg = [u for u in rep["top_io"] if not u.get("pid")]
        self.assertEqual(len(agg), 1)
        self.assertEqual(agg[0]["cgroup"], "/user.slice")
        leaves = agg[0]["leaves"]
        self.assertEqual([lf["owner"] for lf in leaves], ["unit pf-job-worker@3", "agent harness-2",
                                                          "a terminal or SSH session"])
        self.assertEqual((leaves[0]["swap_out_mbs"], leaves[0]["swap_in_mbs"]), (50.0, 10.0))
        self.assertEqual((leaves[1]["write_mbs"], leaves[1]["pid"]), (20.0, 401))
        self.assertEqual(leaves[2]["pending_mb"], 300)
        line = [x for x in iomon.fmt_users(rep["top_io"], 3, 60) if "cgroup /user.slice" in x][0]
        self.assertIn("top leaves", line)
        self.assertIn("unit pf-job-worker@3: swap out 50.0 MB/s, swap in 10.0 MB/s", line)
        self.assertIn("agent harness-2: write 20.0 MB/s (pid 401)", line)
        self.assertIn("a terminal or SSH session (session-7.scope): 300 MB dirty", line)
        self.assertNotIn("run-u42", line)  # no IO: not listed

    def test_kernel_line_shows_writeback_and_swap_share(self):
        rep = self.report()
        self.assertEqual(rep["kernel"], {"dirty_mb": 62, "writeback_mb": 10, "swap_in_mbs": 10.0, "swap_out_mbs": 50.0})
        text = iomon.fmt_kernel(rep["kernel"], rep["disks"])
        self.assertTrue(text.startswith("Kernel: swap out 50.0 MB/s, swap in 10.0 MB/s, Dirty 62 MB, Writeback 10 MB."))
        self.assertIn("Swap is the main part of the disk IO", text)
        self.assertNotIn("main part", iomon.fmt_kernel({**rep["kernel"], "swap_out_mbs": 1.0, "swap_in_mbs": 0.0},
                                                       rep["disks"]))
        self.assertEqual(iomon.fmt_kernel({}), "")

    def test_no_leaf_rates_after_one_sample_and_no_leaves_note(self):
        rep = self.report(steps=2)  # leaves need two busy samples in a row
        (agg,) = [u for u in rep["top_io"] if not u.get("pid")]
        self.assertNotIn("leaves", agg)
        self.assertIn("no leaf cgroup explains it", iomon.fmt_leaves({"leaves": []}))
        self.assertEqual(iomon.fmt_leaves({}), "")

    def test_alert_has_the_kernel_line(self):
        state = {**DiskStallAlertTests.STATE, "kernel_io": {"dirty_mb": 62, "writeback_mb": 0, "swap_out_mbs": 50.0,
                                                            "swap_in_mbs": 0.0}}
        with mock.patch.object(health, "read_state", return_value={**state, "ts": time.time()}), \
                mock.patch.object(watchdog, "_post_all") as post, \
                mock.patch.object(watchdog.config, "HEARTBEAT_PATH", Path("/nonexistent")):
            watchdog._check_health("ok", time.time())
        self.assertIn("Kernel: swap out 50.0 MB/s, swap in 0.0 MB/s, Dirty 62 MB, Writeback 0 MB.", post.call_args.args[1])


if __name__ == "__main__":
    unittest.main()


class IoAdviceTests(unittest.TestCase):
    """The disk-stall advice depends on the IO scheduler of the physical disk (fake sysfs)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        self.blk, self.cg = d / "block", d / "cg"
        for disk, sched in (("sda", "none [mq-deadline]"), ("nvme0n1", "[none] mq-deadline"),
                            ("sdb", "mq-deadline [bfq] none")):
            (self.blk / disk / "queue").mkdir(parents=True)
            (self.blk / disk / "queue" / "scheduler").write_text(sched + "\n")
        (self.blk / "sda" / "sda3").mkdir()
        (self.blk / "nvme0n1" / "nvme0n1p3").mkdir()
        for dm, name, slaves in (("dm-1", "hdd12t-data", ("sda2", "sda3")), ("dm-0", "ubuntu--vg-ubuntu--lv", ("nvme0n1p3",))):
            (self.blk / dm / "dm").mkdir(parents=True)
            (self.blk / dm / "dm" / "name").write_text(name + "\n")
            (self.blk / dm / "slaves").mkdir()
            for s in slaves:
                (self.blk / dm / "slaves" / s).mkdir()
        (self.blk / "sda" / "sda2").mkdir()
        self.ctl = self.cg / "user.slice" / "user-1000.slice" / "user@1000.service"
        self.ctl.mkdir(parents=True)
        (self.ctl / "cgroup.controllers").write_text("cpu memory pids\n")
        for p in (mock.patch.object(iomon, "SYS_BLOCK", self.blk), mock.patch.object(iomon, "CG_ROOT", self.cg),
                  mock.patch.object(iomon.os, "getuid", return_value=1000)):
            p.start()
            self.addCleanup(p.stop)

    def test_lvm_volume_and_partition_map_to_the_physical_disk(self):
        self.assertEqual(iomon.phys_disks("hdd12t-data"), ["sda"])
        self.assertEqual(iomon.phys_disks("dm-0"), ["nvme0n1"])
        self.assertEqual(iomon.phys_disks("sda3"), ["sda"])
        self.assertEqual(iomon.phys_disks("nope"), [])
        self.assertEqual(iomon.scheduler("sda"), "mq-deadline")
        self.assertEqual(iomon.scheduler("nvme0n1"), "none")

    def test_none_and_mq_deadline_get_fixed_limits_not_ionice(self):
        text = iomon.io_advice(["hdd12t-data", "ubuntu--vg-ubuntu--lv"])
        self.assertIn("sda [mq-deadline], nvme0n1 [none]", text)
        self.assertIn("have no effect", text)
        self.assertNotIn("ionice -c3", text)
        self.assertIn("`heavy`", text)
        self.assertIn("--device-read-bps /dev/sda:30mb", text)
        self.assertIn("--device-write-bps /dev/sda:30mb --memory 1g", text)
        self.assertIn("page cache", text)
        self.assertIn("docker update", text)
        self.assertIn("not delegated", text)
        self.assertNotIn("systemd-run", text)

    def test_delegated_io_controller_adds_the_user_unit_limit(self):
        (self.ctl / "cgroup.controllers").write_text("cpu io memory pids\n")
        text = iomon.io_advice(["nvme0n1"])
        self.assertIn('systemd-run --user -p IOReadBandwidthMax="/dev/nvme0n1 30M"', text)
        self.assertNotIn("not delegated", text)

    def test_bfq_disk_keeps_ionice(self):
        text = iomon.io_advice(["sdb"])
        self.assertIn("ionice -c3", text)
        self.assertNotIn("have no effect", text)
        self.assertNotIn("--device-read-bps", text)

    def test_stall_devices_and_orders(self):
        from harness import bot
        state = {"disks": [{"device": "hdd12t-data"}], "top_io": [{"device": "hdd12t-data"}, {"device": "nvme0n1"}]}
        self.assertEqual(iomon.stall_devices(state), ["hdd12t-data", "nvme0n1"])
        orders = bot._IO_ORDERS.format(advice=iomon.io_advice(iomon.stall_devices(state)))
        self.assertNotIn("ionice -c3", orders)
        self.assertIn("/dev/sda:30mb", orders)
