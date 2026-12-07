"""System health: memory levels, which process may be stopped, the last-resort action.

    .venv/bin/python -m unittest tests.test_health
"""

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from harness import health


class ClassifyTests(unittest.TestCase):
    def test_levels(self):
        self.assertEqual(health.classify(50, 10, 1, 0)[0], "ok")
        self.assertEqual(health.classify(15, 10, 1, 0)[0], "warn")
        self.assertEqual(health.classify(25, 85, 1, 0)[0], "warn")  # swap nearly full, RAM getting low
        self.assertEqual(health.classify(50, 10, 25, 0)[0], "warn")  # memory pressure
        level, reasons = health.classify(4, 99, 60, 10)
        self.assertEqual(level, "critical")
        self.assertIn("4.0% of RAM", reasons[0])
        self.assertEqual(health.classify(40, 10, 50, 35)[0], "critical")  # tasks fully stalled


BUILD = "container placeframe-reconstructor-cuda-1 (MemoryMax 22G)"


def warn_state(avail=20.0, swap=46.0, level="warn", top=BUILD, others=(("unit pf-image-access (MemoryMax 3G)", 1500),),
               ts=1000.0):
    top_mem = [{"pid": 1, "rss_mib": 18000, "swap_mib": 700, "cmd": "reconstructor", "owner": top}]
    top_mem += [{"pid": 10 + i, "rss_mib": mib, "swap_mib": 0, "cmd": "x", "owner": o} for i, (o, mib) in enumerate(others)]
    return {"ts": ts, "level": level, "avail_pct": avail, "swap_used_pct": swap, "top_mem": top_mem}


class RepeatWarnTests(unittest.TestCase):
    """A repeat WARN turn is held back while one capped owner is the top user and nothing else changes."""

    REPEAT = 3600

    def hold(self, state, now=1600.0):
        return health.repeat_hold(state, health.warn_snapshot(warn_state()), now, self.REPEAT)

    def test_steady_capped_top_user_is_held(self):
        why = self.hold(warn_state(avail=21.0, swap=46.0, ts=1600.0))
        self.assertIn("steady", why)
        self.assertIn(health.owner_group(BUILD), why)
        self.assertIsNotNone(self.hold(warn_state(avail=18.1)))  # a fall under 3 points

    def test_a_new_instance_of_the_same_owner_group_is_held(self):
        # Only the container number changed (pf-off482 -> pf-off445): same group, same level (#576).
        snap = health.warn_snapshot(warn_state(top="container pf-off482 (MemoryMax 22G)"))
        state = warn_state(top="container pf-off445 (MemoryMax 22G)", ts=1600.0)
        self.assertIn("pf-off*", health.repeat_hold(state, snap, 1600.0, self.REPEAT))
        self.assertIsNone(health.repeat_hold(dict(state, level="critical"), snap, 1600.0, self.REPEAT))
        self.assertEqual(health.owner_group("unit pf-mapper-1796589970"), "unit pf-mapper*")
        self.assertEqual(health.owner_group("unit pf-x-12 (MemoryMax 8G), started by agent a"),
                         "unit pf-x* (MemoryMax 8G), started by agent a")
        self.assertEqual(health.owner_group("heavy cpu job of agent a"), "heavy cpu job of agent a")

    def test_first_warn_is_sent(self):
        self.assertIsNone(health.repeat_hold(warn_state(), None, 1600.0, self.REPEAT))

    def test_ram_fall_of_3_points_is_sent(self):
        self.assertIsNone(self.hold(warn_state(avail=17.0)))

    def test_swap_rise_of_5_points_is_sent(self):
        self.assertIsNone(self.hold(warn_state(swap=51.0)))
        self.assertIsNotNone(self.hold(warn_state(swap=50.0)))

    def test_new_top_owner_is_sent(self):
        self.assertIsNone(self.hold(warn_state(top="container placeframe-localizer-cuda-1 (MemoryMax 16G)")))

    def test_uncapped_top_user_is_sent(self):
        snap = health.warn_snapshot(warn_state(top="agent placeframe-compute"))
        self.assertIsNone(health.repeat_hold(warn_state(top="agent placeframe-compute"), snap, 1600.0, self.REPEAT))
        self.assertTrue(health.capped("heavy video-decode job of harness-2@m"))
        self.assertTrue(health.capped("unit pf-x (MemoryMax 8G), started by agent a"))
        self.assertFalse(health.capped("container placeframe-localizer-cuda-1"))

    def test_other_owner_growth_or_new_owner_is_sent(self):
        self.assertIsNone(self.hold(warn_state(others=(("unit pf-image-access (MemoryMax 3G)", 2600),))))
        self.assertIsNone(self.hold(warn_state(others=(("unit pf-image-access (MemoryMax 3G)", 1500),
                                                       ("agent placeframe-compute", 1200)))))
        self.assertIsNotNone(self.hold(warn_state(others=(("unit pf-image-access (MemoryMax 3G)", 1500),
                                                          ("cron", 300)))))  # small: not a change

    def test_critical_is_sent(self):
        self.assertIsNone(self.hold(warn_state(avail=5.0, level="critical")))

    def test_reminder_after_repeat_minutes(self):
        self.assertIsNotNone(self.hold(warn_state(), now=1000.0 + self.REPEAT - 1))
        self.assertIsNone(self.hold(warn_state(), now=1000.0 + self.REPEAT))


@unittest.skipUnless(sys.platform.startswith("linux"), "uses /proc")
class TargetTests(unittest.TestCase):
    def test_protected_and_small_processes_are_skipped(self):
        top = [{"pid": os.getpid(), "rss_mib": 9000, "swap_mib": 0, "cmd": "python me"},
               {"pid": 999999, "rss_mib": 5000, "swap_mib": 0, "cmd": "python -m harness.bot"},
               {"pid": 999998, "rss_mib": 3000, "swap_mib": 100, "cmd": "python big.py"},
               {"pid": 999997, "rss_mib": 2000, "swap_mib": 0, "cmd": "other"}]
        self.assertEqual(health.pick_target(top)["pid"], 999998)
        self.assertIsNone(health.pick_target([{"pid": 999998, "rss_mib": 500, "swap_mib": 0, "cmd": "x"}]))
        self.assertIsNone(health.pick_target(top[:2]))

    def test_container_id(self):
        cid = "a" * 64
        with tempfile.TemporaryDirectory() as d:
            Path(d, "cgroup").write_text(f"0::/system.slice/docker-{cid}.scope\n")
            with mock.patch.object(health, "Path", lambda p: Path(d, "cgroup") if p.endswith("cgroup") else Path(p)):
                self.assertEqual(health.container_of(1), cid)

    def test_stops_our_biggest_process_then_kills_it(self):
        child = subprocess.Popen([sys.executable, "-c",
                                  "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); "
                                  "time.sleep(60)"], stdout=subprocess.PIPE)
        child.stdout.readline()
        self.addCleanup(child.kill)
        events = []
        actor = health.Actor(lambda ev, **kw: events.append((ev, kw)))
        top = [{"pid": child.pid, "rss_mib": 4000, "swap_mib": 0, "cmd": "python leak.py"}]
        with mock.patch.object(health, "KILL_AFTER", 0.2):
            self.assertIn("stop pid", actor.act(top))
            self.assertIsNone(actor.act(top))  # waits for the stop request to work
            time.sleep(0.3)
            self.assertIn("kill pid", actor.act(top))  # it ignored SIGTERM
        self.assertEqual(child.wait(5), -9)
        self.assertEqual([kw["action"] for _, kw in events], ["stop", "kill"])


CID = "c" * 64
CAPPED_FLAT = {"current": 10200, "max": 10240, "max_events": 900, "oom": 0, "psi_full": 35.0}


class IoIncidentTests(unittest.TestCase):
    """12-05: a saturated HDD raised memory PSI full to 32% with 65% of RAM available."""

    def test_disk_stall_is_classified_as_io(self):
        level, reasons = health.classify(65, 5, 60, 32, io_some=95)
        self.assertEqual(level, "critical")
        self.assertEqual(health.cause(65, 95), "io")
        self.assertIn("disk stall", reasons[0])
        self.assertIn("95%", reasons[0])
        self.assertIn("comes from the disk", reasons[0])
        self.assertEqual(health.classify(65, 5, 60, 32)[1][0][:13], "all tasks sta")  # no IO data: memory

    def test_low_ram_or_low_io_is_memory(self):
        self.assertEqual(health.cause(4, 95), "memory")  # real memory critical, even with the disk busy
        self.assertEqual(health.cause(30, 95), "memory")  # under 2 x HEALTH_WARN_PCT
        self.assertEqual(health.cause(65, 30), "memory")
        self.assertNotIn("disk stall", health.classify(4, 90, 60, 40, io_some=95)[1][0])

    def test_no_action_while_the_cause_is_io(self):
        events = []
        actor = health.Actor(lambda ev, **kw: events.append((ev, kw)), alert=mock.Mock())
        top = [{"pid": 4242, "rss_mib": 9000, "swap_mib": 0, "cmd": "localizer",
                "owner": "container placeframe-localizer-cuda-1 (MemoryMax 10G)"}]
        with mock.patch.object(health.subprocess, "run") as run, mock.patch.object(health.os, "kill") as kill, \
                mock.patch.object(health.threading, "Thread") as thread:
            self.assertIn("disk stall", actor.act(top, cause="io"))
            self.assertIsNone(actor.act(top, cause="io"))  # noted once
            run.assert_not_called()
            kill.assert_not_called()
            thread.assert_not_called()
        self.assertEqual(events[0][1]["cause"], "io")

    def test_real_low_memory_still_acts(self):
        actor = health.Actor(alert=mock.Mock())
        top = [{"pid": 4242, "rss_mib": 9000, "swap_mib": 0, "cmd": "python leak.py", "owner": "agent a"}]
        with mock.patch.object(health, "protected", return_value=False), \
                mock.patch.object(health, "_uid", return_value=os.getuid()), \
                mock.patch.object(health.os, "kill") as kill:
            self.assertIn("stop pid 4242", actor.act(top, cause=health.cause(4, 95)))
        kill.assert_called_once()


class ContainerTests(unittest.TestCase):
    TOP = [{"pid": 4242, "rss_mib": 9000, "swap_mib": 0, "cmd": "localizer",
            "owner": "container placeframe-localizer-cuda-1 (MemoryMax 10G)"}]

    def setUp(self):
        for name in ("VERIFY_S", "START_VERIFY_S"):
            p = mock.patch.object(health, name, 0)
            p.start()
            self.addCleanup(p.stop)
        self.events, self.alert = [], mock.Mock()
        self.actor = health.Actor(lambda ev, **kw: self.events.append((ev, kw)), alert=self.alert, sleep=lambda s: None)

    def patches(self, mem):
        ps = [mock.patch.object(health, "container_of", return_value=CID),
              mock.patch.object(health, "container_memory", side_effect=lambda cid: dict(mem)),
              mock.patch.object(health, "protected", return_value=False),
              mock.patch.object(health, "_uid", return_value=0),
              mock.patch.object(health.shutil, "which", return_value="/usr/bin/docker")]
        for p in ps:
            p.start()
            self.addCleanup(p.stop)

    def test_flat_capped_container_is_skipped(self):
        self.patches(CAPPED_FLAT)
        for t in (1000.0, 1060.0, 1120.0):
            self.actor.observe(self.TOP, t)
        with mock.patch.object(health.threading, "Thread") as thread, \
                mock.patch.object(health.time, "time", return_value=1130.0):
            line = self.actor.act(self.TOP)
            self.assertIsNone(self.actor.act(self.TOP))  # the skip is noted at most each 5 min
        thread.assert_not_called()
        self.assertIn("no target", line)
        self.assertIn("capped container", line)
        self.assertIn("not a runaway", line)

    def test_growing_container_is_restarted_in_a_thread(self):
        mem = dict(CAPPED_FLAT, current=6000)
        self.patches(mem)
        self.actor.observe(self.TOP, 1000.0)
        mem["current"] = 9000
        with mock.patch.object(health.threading, "Thread") as thread, \
                mock.patch.object(health.time, "time", return_value=1060.0):
            line = self.actor.act(self.TOP)
        self.assertIn("restart container", line)
        self.assertIn("verified in the background", line)
        kwargs = thread.call_args.kwargs
        self.assertEqual(kwargs["args"], (CID, "placeframe-localizer-cuda-1"))
        thread.return_value.start.assert_called_once()
        self.assertIn("a restart is in progress", self.actor.container_skip(CID))

    def test_restart_timeout_then_start_is_retried_until_it_runs(self):
        calls, states = [], iter(["exited", "exited", "exited", "exited", "running"])
        docker = lambda *a, timeout: calls.append(a[0]) or (  # noqa: E731
            "Command '['docker', 'restart']' timed out after 60 seconds" if a[0] == "restart"
            else "Error response from daemon: busy" if len(calls) == 2 else "ok")
        with mock.patch.object(health, "_docker", side_effect=docker), \
                mock.patch.object(health, "docker_state", side_effect=lambda cid: next(states)):
            self.assertTrue(self.actor.restart_container(CID, "placeframe-localizer-cuda-1"))
        self.assertEqual(calls, ["restart", "start", "start"])
        self.alert.assert_not_called()
        self.assertEqual(self.events[-1][0], "container_restart")
        self.assertEqual(self.events[-1][1]["starts"], 2)
        self.assertIn("running after 2 docker start", self.actor.drain()[0])
        self.assertNotIn(CID, self.actor.restarting)

    def test_start_fails_then_a_loud_alert(self):
        with mock.patch.object(health, "_docker", side_effect=lambda *a, timeout: "ok" if a[0] == "restart"
                               else "Error response from daemon: no space"), \
                mock.patch.object(health, "docker_state", return_value="exited"):
            self.assertFalse(self.actor.restart_container(CID, "placeframe-localizer-cuda-1"))
        text = self.alert.call_args.args[0]
        self.assertIn("placeframe-localizer-cuda-1", text)
        self.assertIn("`docker start placeframe-localizer-cuda-1`", text)
        self.assertIn("failed 3 times", text)
        self.assertEqual(self.events[-1][0], "container_down")
        self.assertIn("NOT running", self.actor.drain()[0])

    def test_container_memory_reads_its_own_cgroup(self):
        with tempfile.TemporaryDirectory() as d:
            cg = Path(d, "system.slice", f"docker-{CID}.scope")
            cg.mkdir(parents=True)
            (cg / "memory.current").write_text(str(10 << 30))
            (cg / "memory.max").write_text(str(10 << 30))
            (cg / "memory.events").write_text("low 0\nhigh 0\nmax 812\noom 0\noom_kill 0\n")
            (cg / "memory.pressure").write_text("some avg10=60.00 avg60=1 avg300=1 total=1\n"
                                                "full avg10=35.50 avg60=1 avg300=1 total=1\n")
            with mock.patch.object(health, "CG_ROOT", Path(d)):
                self.assertEqual(health.container_memory(CID), {"current": 10240, "max": 10240, "max_events": 812,
                                                                "oom": 0, "psi_full": 35.5})
                (cg / "memory.max").write_text("max\n")
                self.assertIsNone(health.container_memory(CID)["max"])
                self.assertEqual(health.container_memory("d" * 64)["current"], None)  # vanished: quiet


if __name__ == "__main__":
    unittest.main()
