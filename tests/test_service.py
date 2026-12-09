"""Dependency install command used by /update, and the rendered unit files.

    .venv/bin/python -m unittest tests.test_service
"""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import config, service


class PipInstallCmdTests(unittest.TestCase):
    def test_prefers_uv(self):
        with mock.patch.object(service.shutil, "which", return_value="/opt/bin/uv"):
            cmd = service.pip_install_cmd()
        self.assertEqual(cmd[:3], ["/opt/bin/uv", "pip", "install"])
        self.assertEqual(cmd[cmd.index("--python") + 1], sys.executable)
        self.assertEqual(cmd[-2:], ["-r", "requirements.txt"])

    def test_falls_back_to_pip(self):
        with mock.patch.object(service.shutil, "which", return_value=None):
            cmd = service.pip_install_cmd()
        self.assertEqual(cmd[:4], [sys.executable, "-m", "pip", "install"])


class BotUnitTests(unittest.TestCase):
    def test_bot_unit_stops_agent_scopes(self):
        """A stop, restart or crash of the bot also stops the agent sessions' scopes (#1069)."""
        text = service.render()[service.BOT_UNIT]
        self.assertIn("ExecStopPost=-systemctl --user stop agent-*.scope", text)


class DashboardUnitTests(unittest.TestCase):
    def test_render_includes_dashboard_unit(self):
        with mock.patch.object(config, "DASHBOARD_ENABLED", True), mock.patch.object(config, "DASHBOARD_PORT", 8123):
            units = service.render()
        text = units[service.DASHBOARD_UNIT]
        self.assertEqual(service.DASHBOARD_UNIT, "worklog-dashboard-preview.service")
        self.assertIn("-m harness.dashboard_server", text)
        self.assertIn("Restart=always", text)
        self.assertIn("WantedBy=default.target", text)
        self.assertIn("port 8123", text)
        self.assertIn(f"WorkingDirectory={config.BASE_DIR}", text)
        self.assertNotIn("BindsTo", text)

    def test_disabled_leaves_it_out(self):
        with mock.patch.object(config, "DASHBOARD_ENABLED", False):
            self.assertNotIn(service.DASHBOARD_UNIT, service.render())

    def _sync(self, unit_dir, enabled):
        calls = []
        with mock.patch.object(service, "UNIT_DIR", unit_dir), \
                mock.patch.object(config, "DASHBOARD_ENABLED", enabled), \
                mock.patch.object(service.subprocess, "run", side_effect=lambda argv, **kw: calls.append(argv)):
            changed = service.sync(service.BOT_UNIT)
        return changed, calls

    def test_sync_installs_enables_and_restarts_dashboard(self):
        with tempfile.TemporaryDirectory() as tmp:
            unit_dir = Path(tmp)
            (unit_dir / service.DASHBOARD_UNIT).write_text("[Service]\nExecStart=python preview_server.py\n")
            changed, calls = self._sync(unit_dir, True)
            self.assertIn(service.DASHBOARD_UNIT, changed)
            self.assertIn("harness.dashboard_server", (unit_dir / service.DASHBOARD_UNIT).read_text())
            enable = next(c for c in calls if "enable" in c)
            self.assertIn(service.DASHBOARD_UNIT, enable)
            self.assertIn(["systemctl", "--user", "--no-block", "restart", service.DASHBOARD_UNIT], calls)
            # A second sync changes nothing.
            self.assertEqual(self._sync(unit_dir, True), ([], []))

    def test_sync_disabled_removes_managed_unit_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            unit_dir = Path(tmp)
            self._sync(unit_dir, True)
            changed, calls = self._sync(unit_dir, False)
            self.assertFalse((unit_dir / service.DASHBOARD_UNIT).exists())
            self.assertIn(f"{service.DASHBOARD_UNIT} (removed)", changed)
            self.assertTrue(any("disable" in c and service.DASHBOARD_UNIT in c for c in calls))
            # A hand-written unit is not ours to remove.
            (unit_dir / service.DASHBOARD_UNIT).write_text("[Service]\n")
            self._sync(unit_dir, False)
            self.assertTrue((unit_dir / service.DASHBOARD_UNIT).exists())


class TmpcareUnitTests(unittest.TestCase):
    def test_timer_is_enabled_and_started_the_service_is_not_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = []
            with mock.patch.object(service, "UNIT_DIR", Path(tmp)), \
                    mock.patch.object(service.subprocess, "run", side_effect=lambda argv, **kw: calls.append(argv)):
                changed = service.sync(service.BOT_UNIT)
            self.assertIn(service.TMPCARE_TIMER, changed)
            self.assertIn("-m harness.tmpcare clean", (Path(tmp) / service.TMPCARE_UNIT).read_text())
            enable = next(c for c in calls if "enable" in c)
            self.assertIn(service.TMPCARE_TIMER, enable)
            self.assertNotIn(service.TMPCARE_UNIT, enable)
            self.assertIn(["systemctl", "--user", "--no-block", "restart", service.TMPCARE_TIMER], calls)



class FreezerTests(unittest.TestCase):
    """#1068: the watchdog thaws a frozen harness unit."""

    def test_freezer_state(self):
        out = subprocess.CompletedProcess([], 0, stdout="frozen\n", stderr="")
        with mock.patch.object(service.subprocess, "run", return_value=out) as run:
            self.assertEqual(service.freezer_state(), "frozen")
        self.assertEqual(run.call_args.args[0],
                         ["systemctl", "--user", "show", service.BOT_UNIT, "-p", "FreezerState", "--value"])
        for effect in (FileNotFoundError(), subprocess.TimeoutExpired(["systemctl"], 10),
                       subprocess.CompletedProcess([], 1, stdout="", stderr="no bus")):
            kw = {"side_effect": effect} if isinstance(effect, BaseException) else {"return_value": effect}
            with mock.patch.object(service.subprocess, "run", **kw):
                self.assertEqual(service.freezer_state(), "")

    def test_thaw(self):
        with mock.patch.object(service.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
            self.assertTrue(service.thaw())
        self.assertEqual(run.call_args.args[0], ["systemctl", "--user", "thaw", service.BOT_UNIT])
        with mock.patch.object(service.subprocess, "run", side_effect=OSError()):
            self.assertFalse(service.thaw())

if __name__ == "__main__":
    unittest.main()
