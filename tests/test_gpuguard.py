"""GPU watch: when a lost GPU leads to a reboot, an alert, or nothing.

No real reboot: the commands are replaced.

    .venv/bin/python -m unittest tests.test_gpuguard
"""

import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from harness import config, gpuguard


class DecideTests(unittest.TestCase):
    def test_rules(self):
        now = time.time()
        with mock.patch.object(config, "GPU_AUTO_REBOOT", True), mock.patch.object(config, "GPU_REBOOT_MIN_GAP", 7200):
            self.assertEqual(gpuguard.decide(30, {}, now, True), "wait")  # not confirmed yet
            self.assertEqual(gpuguard.decide(300, {}, now, True), "reboot")
            self.assertEqual(gpuguard.decide(300, {}, now, False), "alert")  # no permission
            self.assertEqual(gpuguard.decide(300, {"last_reboot": now - 600}, now, True), "alert")  # too soon
            self.assertEqual(gpuguard.decide(300, {"last_reboot": now - 8000}, now, True), "reboot")
        with mock.patch.object(config, "GPU_AUTO_REBOOT", False):
            self.assertEqual(gpuguard.decide(300, {}, now, True), "alert")


class RunTests(unittest.IsolatedAsyncioTestCase):
    async def run_guard(self, answers=None, seconds=1.5, back_after_warning=False, script=None, rule=True,
                        stuck_after=300.0, fail="dead", script_rc=0):
        """script: None (absent) or "present"; rule: sudo allows the script without a password;
        fail: what nvidia-smi says while the GPU is lost; script_rc: the script's exit code."""
        answers = iter(answers or [])
        posts, told, reboots, events = [], [], [], []
        fail = {"dead": gpuguard.DEAD, "mismatch": gpuguard.MISMATCH}[fail]

        def status():
            if back_after_warning:
                up = bool(told)  # lost until the agents are warned, then it answers again
            else:
                up = next(answers, False)
            return gpuguard.OK if up else fail

        def fake_run(cmd, **kw):
            if cmd[:3] == ["sudo", "-n", "-l"]:  # what sudo allows
                return mock.Mock(returncode=0 if rule or cmd[3:] == gpuguard.PLAIN_REBOOT else 1)
            if cmd[:2] == ["sudo", "-n"]:
                reboots.append(cmd)
                return mock.Mock(returncode=script_rc if cmd[2:] != gpuguard.PLAIN_REBOOT else 0)
            return mock.Mock(returncode=0)

        if script == "present":
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            script = str(Path(tmp.name) / "pf-reboot-dead-gpu")
            Path(script).write_text("#!/bin/sh\n")
            os.chmod(script, 0o755)

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(gpuguard, "STATE", Path(d) / "guard.json"), \
                mock.patch.object(gpuguard, "REBOOT_SCRIPT", script or str(Path(d) / "absent")), \
                mock.patch.object(gpuguard, "STUCK_AFTER", stuck_after), \
                mock.patch.object(config, "GPU_REBOOT_MIN_GAP", 7200), \
                mock.patch.object(gpuguard, "CHECK_EVERY", 0.05), mock.patch.object(gpuguard, "CONFIRM", 0.1), \
                mock.patch.object(config, "GPU_AUTO_REBOOT", True), mock.patch.object(config, "GPU_REBOOT_DELAY", 0.2), \
                mock.patch.object(config, "GPU_MONITOR", True), \
                mock.patch.object(gpuguard.shutil, "which", return_value="/usr/bin/nvidia-smi"), \
                mock.patch.object(gpuguard, "gpu_status", side_effect=status), \
                mock.patch.object(gpuguard, "_discord", side_effect=posts.append), \
                mock.patch.object(gpuguard, "_tell_agents", side_effect=told.append), \
                mock.patch.object(gpuguard.subprocess, "run", side_effect=fake_run):
            stop = asyncio.Event()
            task = asyncio.ensure_future(gpuguard.run(stop, lambda ev, **kw: events.append((ev, kw)) or {}))
            await asyncio.sleep(seconds)
            stop.set()
            await asyncio.wait_for(task, 5)
            state = gpuguard._load()
        return posts, told, reboots, [e for e, _ in events], state

    async def test_lost_gpu_warns_then_reboots_once(self):
        posts, told, reboots, events, state = await self.run_guard([True, False])
        self.assertEqual(len(reboots), 1)  # the 2 h limit stops a second one
        self.assertIn("reboots at", posts[0])
        self.assertIn("Save and commit", told[0])
        self.assertIn("gpu_lost", events)
        self.assertIn("auto_reboot", events)
        self.assertIn("last_reboot", state)
        self.assertEqual(reboots[0], ["sudo", "-n", "/usr/bin/systemctl", "reboot"])  # no script: old command
        self.assertIn("reboot_requested", events)

    async def test_script_present_runs_it(self):
        posts, _, reboots, events, _ = await self.run_guard([True, False], script="present")
        self.assertEqual(len(reboots), 1)
        self.assertEqual(reboots[0][:2], ["sudo", "-n"])
        self.assertEqual(len(reboots[0]), 3)
        self.assertTrue(reboots[0][2].endswith("/pf-reboot-dead-gpu"))
        self.assertFalse(any("Plain reboot" in p for p in posts))  # no hang warning

    async def test_script_absent_warns_before_the_plain_reboot(self):
        posts, _, reboots, _, _ = await self.run_guard([True, False])
        self.assertEqual(reboots, [["sudo", "-n", "/usr/bin/systemctl", "reboot"]])
        warn = [p for p in posts if "Plain reboot" in p]
        self.assertEqual(len(warn), 1)
        self.assertIn("power-cycle it", warn[0])
        self.assertIn("Install the forced reboot once", warn[0])

    async def test_still_up_after_the_delay_alerts_once(self):
        posts, _, reboots, events, _ = await self.run_guard([True, False], seconds=1.5, stuck_after=0.2)
        self.assertEqual(len(reboots), 1)  # no second reboot
        stuck = [p for p in posts if "still up" in p]
        self.assertEqual(len(stuck), 1)
        self.assertIn("power-cycle", stuck[0])
        self.assertEqual(events.count("reboot_stuck"), 1)

    async def test_stop_before_the_delay_no_stuck_alert(self):
        posts, _, reboots, events, _ = await self.run_guard([True, False])  # stuck_after 300 s > test time
        self.assertEqual(len(reboots), 1)
        self.assertFalse(any("still up" in p for p in posts))
        self.assertNotIn("reboot_stuck", events)

    async def test_script_without_sudo_rule_uses_plain_reboot(self):
        posts, _, reboots, _, _ = await self.run_guard([True, False], script="present", rule=False)
        self.assertEqual(reboots, [["sudo", "-n", "/usr/bin/systemctl", "reboot"]])
        self.assertTrue(any("Plain reboot" in p for p in posts))

    async def test_script_exit_3_means_gpu_back(self):
        posts, _, reboots, events, _ = await self.run_guard([True, False], script="present", script_rc=3,
                                                            stuck_after=0.2)
        self.assertEqual(len(reboots), 1)  # no fallback to the plain reboot
        self.assertTrue(reboots[0][2].endswith("/pf-reboot-dead-gpu"))
        self.assertTrue(any("found the GPU" in p for p in posts))
        self.assertFalse(any("still up" in p for p in posts))  # no stuck alert
        self.assertNotIn("reboot_stuck", events)

    async def test_driver_mismatch_uses_plain_reboot_without_hang_alert(self):
        posts, _, reboots, _, _ = await self.run_guard([True, False], script="present", fail="mismatch")
        self.assertEqual(reboots, [["sudo", "-n", "/usr/bin/systemctl", "reboot"]])
        self.assertFalse(any("Plain reboot" in p for p in posts))


class RebootCommandTests(unittest.TestCase):
    def test_choice(self):
        plain = ["/usr/bin/systemctl", "reboot"]
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "pf-reboot-dead-gpu"
            with mock.patch.object(gpuguard, "REBOOT_SCRIPT", str(path)), \
                    mock.patch.object(gpuguard, "_sudo_allows", return_value=True) as allows:
                self.assertEqual(gpuguard.reboot_command(gpuguard.DEAD), plain)  # absent
                path.write_text("#!/bin/sh\n")
                self.assertEqual(gpuguard.reboot_command(gpuguard.DEAD), [str(path)])
                allows.assert_called_with([str(path)])  # the sudo rule decides
                self.assertEqual(gpuguard.reboot_command(gpuguard.MISMATCH), plain)
                allows.return_value = False  # no sudo rule
                self.assertEqual(gpuguard.reboot_command(gpuguard.DEAD), plain)

    def test_may_reboot_asks_sudo_for_the_chosen_command(self):
        with mock.patch.object(gpuguard, "reboot_command", return_value=["/x/script"]), \
                mock.patch.object(gpuguard.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            self.assertTrue(gpuguard.may_reboot())
        self.assertEqual(run.call_args[0][0], ["sudo", "-n", "-l", "/x/script"])

    def test_request_reboot_logs_exit_code(self):
        with mock.patch.object(gpuguard.subprocess, "run", return_value=mock.Mock(returncode=1)), \
                self.assertLogs("gpuguard", "WARNING") as logs:
            rc = gpuguard.request_reboot(["/x/script"])
        self.assertEqual(rc, 1)
        self.assertTrue(any("sudo -n /x/script, exit code 1" in m for m in logs.output))

    def test_status_split(self):
        def smi(rc, out="", err=""):
            return mock.patch.object(gpuguard.subprocess, "run", return_value=mock.Mock(
                returncode=rc, stdout=out, stderr=err))
        with smi(0, "GPU 0: NVIDIA GeForce RTX 3090 (UUID: x)\n"):
            self.assertEqual(gpuguard.gpu_status(), gpuguard.OK)
        with smi(6, "No devices were found\n"):
            self.assertEqual(gpuguard.gpu_status(), gpuguard.DEAD)
        with smi(18, "Failed to initialize NVML: Driver/library version mismatch\n"):
            self.assertEqual(gpuguard.gpu_status(), gpuguard.MISMATCH)
        with mock.patch.object(gpuguard.subprocess, "run", side_effect=gpuguard.subprocess.TimeoutExpired("x", 30)):
            self.assertEqual(gpuguard.gpu_status(), gpuguard.DEAD)

    def test_install_hint(self):
        with tempfile.NamedTemporaryFile() as f, mock.patch.object(gpuguard, "INSTALLER", f.name):
            self.assertEqual(gpuguard.install_hint(), f"`sudo bash {f.name}` (placeframe #470)")
        with mock.patch.object(gpuguard, "INSTALLER", "/nonexistent/install.sh"):
            self.assertEqual(gpuguard.install_hint(), "see placeframe #470")


if __name__ == "__main__":
    unittest.main()
