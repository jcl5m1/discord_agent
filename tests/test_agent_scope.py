"""Agent CLI sessions in their own systemd user scopes (#1069): the command, the name, the fallback.

    .venv/bin/python -m unittest tests.test_agent_scope
"""

import asyncio
import subprocess
import unittest
from unittest import mock

from harness import config
from harness.providers import base


class ScopeNameTests(unittest.TestCase):
    def test_name_is_unique_and_valid(self):
        a, b = base.scope_unit("placeframe-compute"), base.scope_unit("placeframe-compute")
        self.assertNotEqual(a, b)
        self.assertRegex(a, r"^agent-placeframe-compute-[0-9a-f]{8}$")
        self.assertEqual(base.scope_label(a + ".scope"), "placeframe-compute")

    def test_name_escapes_unit_chars(self):
        unit = base.scope_unit("harness-2@box/sub 1")
        self.assertRegex(unit, r"^agent-harness-2_box_sub_1-[0-9a-f]{8}$")
        self.assertRegex(base.scope_unit(""), r"^agent-session-[0-9a-f]{8}$")

    def test_label_of_other_units(self):
        self.assertIsNone(base.scope_label("agent-mail-poller"))
        self.assertIsNone(base.scope_label("heavy-cpu-123.scope"))

    def test_agent_label(self):
        self.assertEqual(base.agent_label("/w/x", {"HARNESS_AGENT": "pf"}), "pf")
        self.assertEqual(base.agent_label("/w/placeframe/", None), "placeframe")


class ScopeCmdTests(unittest.TestCase):
    def test_cmd(self):
        cmd = base.scope_cmd(["claude", "-p", "hi"], "agent-x-0a1b2c3d", "discord-agent.service")
        self.assertEqual(cmd[:7], ["systemd-run", "--user", "--scope", "--quiet", "--collect",
                                   "--expand-environment=no", "--unit=agent-x-0a1b2c3d"])
        self.assertEqual(cmd[-4:], ["--", "claude", "-p", "hi"])
        props = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-p" and i < cmd.index("--")]
        self.assertIn("PartOf=discord-agent.service", props)
        self.assertIn("OOMPolicy=continue", props)
        self.assertIn("TimeoutStopSec=10s", props)

    def test_no_harness_unit_no_partof(self):
        cmd = base.scope_cmd(["kimi"], "agent-x-0a1b2c3d", None)
        self.assertFalse(any(a.startswith("PartOf=") for a in cmd))


class AvailabilityTests(unittest.TestCase):
    def setUp(self):
        base._scope_probe = None
        self.addCleanup(setattr, base, "_scope_probe", None)

    def test_off_in_config(self):
        with mock.patch.object(config, "AGENT_SCOPES", False), mock.patch.object(base.subprocess, "run") as run:
            self.assertFalse(base.scopes_available())
        run.assert_not_called()

    def test_no_systemd_run_warns(self):
        with mock.patch.object(config, "AGENT_SCOPES", True), mock.patch.object(base.os, "name", "posix"), \
                mock.patch.object(base.shutil, "which", return_value=None), \
                self.assertLogs("discord_agent.scope", "WARNING") as logs:
            self.assertFalse(base.scopes_available())
        self.assertIn("systemd-run is not on PATH", logs.output[0])

    def test_failed_probe_warns_and_is_cached(self):
        failed = subprocess.CompletedProcess([], 1, "", "Failed to connect to bus: No medium found")
        with mock.patch.object(config, "AGENT_SCOPES", True), mock.patch.object(base.os, "name", "posix"), \
                mock.patch.object(base.shutil, "which", return_value="/usr/bin/systemd-run"), \
                mock.patch.object(base.subprocess, "run", return_value=failed) as run, \
                self.assertLogs("discord_agent.scope", "WARNING") as logs:
            self.assertFalse(base.scopes_available())
            self.assertFalse(base.scopes_available())
        self.assertEqual(run.call_count, 1)
        self.assertIn("Failed to connect to bus", logs.output[0])

    def test_probe_ok(self):
        ok = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(config, "AGENT_SCOPES", True), mock.patch.object(base.os, "name", "posix"), \
                mock.patch.object(base.shutil, "which", return_value="/usr/bin/systemd-run"), \
                mock.patch.object(base.subprocess, "run", return_value=ok) as run:
            self.assertTrue(base.scopes_available())
            self.assertTrue(base.scopes_available())
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args[0][0][:3], ["systemd-run", "--user", "--scope"])
        self.assertIn("--expand-environment=no", run.call_args[0][0])  # an old systemd fails the check


class SpawnTests(unittest.TestCase):
    def spawn(self, available, env=None):
        calls = []

        async def fake_exec(*cmd, **kw):
            calls.append((list(cmd), kw))
            return "proc"

        with mock.patch.object(base, "scopes_available", return_value=available), \
                mock.patch.object(base, "_harness_unit", return_value="discord-agent.service"), \
                mock.patch.object(base.asyncio, "create_subprocess_exec", fake_exec):
            proc = asyncio.run(base.spawn_agent(["claude", "-p", "hi"], label="pf", env=env, cwd="/tmp",
                                                stdout=asyncio.subprocess.PIPE))
        self.assertEqual(proc, "proc")
        return calls[0]

    def test_in_scope(self):
        cmd, kw = self.spawn(True, {"A": "1"})
        self.assertEqual(cmd[:3], ["systemd-run", "--user", "--scope"])
        self.assertEqual(cmd[-3:], ["claude", "-p", "hi"])
        unit = next(a for a in cmd if a.startswith("--unit=")).removeprefix("--unit=")
        self.assertEqual(kw["env"], {"A": "1", "AGENT_SCOPE": unit})
        self.assertIn("PartOf=discord-agent.service", cmd)
        self.assertEqual(kw["cwd"], "/tmp")
        self.assertTrue(kw.get("start_new_session"))  # kill_process_tree's killpg still works

    def test_fallback_direct(self):
        cmd, kw = self.spawn(False, {"A": "1", "AGENT_SCOPE": "stale"})
        self.assertEqual(cmd, ["claude", "-p", "hi"])
        self.assertEqual(kw["env"], {"A": "1"})
        self.assertTrue(kw.get("start_new_session"))

    def test_env_none_inherits(self):
        cmd, kw = self.spawn(False)
        self.assertEqual(kw["env"].get("PATH"), base.os.environ.get("PATH"))


if __name__ == "__main__":
    unittest.main()
