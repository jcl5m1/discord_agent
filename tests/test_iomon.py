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
