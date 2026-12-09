"""Watchdog: frozen harness units are thawed (#1068), "alive but not processing", gateway down, the
User-Agent (placeframe #1070).

    .venv/bin/python -m unittest tests.test_watchdog
"""

import os
import shutil
import subprocess
import time
import unittest
from unittest import mock

from harness import service, watchdog


class FrozenTests(unittest.TestCase):
    def run_check(self, states, since, alerted, now, thaw_ok=True):
        posts = []
        with mock.patch.object(watchdog, "_units", return_value=["bot.service"]), \
                mock.patch.object(watchdog, "freezer_state", side_effect=states), \
                mock.patch.object(watchdog, "thaw", return_value=thaw_ok) as thaw, \
                mock.patch.object(watchdog, "_post_all", side_effect=lambda ch, t: posts.append(t)):
            watchdog.check_frozen(since, alerted, [1], now)
        return posts, thaw

    def test_running_unit_is_left_alone(self):
        posts, thaw = self.run_check(["running"], {}, set(), 1000.0)
        self.assertEqual(posts, [])
        thaw.assert_not_called()

    def test_frozen_unit_is_thawed_and_reported_once(self):
        """Default WATCHDOG_FROZEN_AFTER 0: thaw at the first check, one alert, no "runs again" (#1068)."""
        for state in ("frozen", "freezing"):
            since, alerted = {}, set()
            with mock.patch.object(watchdog.config, "WATCHDOG_AUTO_THAW", True), \
                    mock.patch.object(watchdog.config, "WATCHDOG_FROZEN_AFTER", 0):
                posts, thaw = self.run_check([state], since, alerted, 1000.0)
            thaw.assert_called_once_with("bot.service")
            self.assertEqual(len(posts), 1)
            self.assertIn("The watchdog thawed it.", posts[0])
            self.assertIn("heavy stop", posts[0])
            posts, _ = self.run_check(["running"], since, alerted, 1060.0)
            self.assertEqual(posts, [])
            self.assertEqual((since, alerted), ({}, set()))

    def test_grace_then_failed_thaw_then_back(self):
        since, alerted = {}, set()
        with mock.patch.object(watchdog.config, "WATCHDOG_AUTO_THAW", True), \
                mock.patch.object(watchdog.config, "WATCHDOG_FROZEN_AFTER", 60):
            posts, thaw = self.run_check(["frozen"], since, alerted, 1000.0)
            self.assertEqual(posts, [])  # not yet WATCHDOG_FROZEN_AFTER
            posts, thaw = self.run_check(["frozen"], since, alerted, 1060.0, thaw_ok=False)
            self.assertEqual(len(posts), 1)
            self.assertIn("frozen", posts[0])
            self.assertIn("systemctl --user thaw bot.service", posts[0])
            thaw.assert_called_once_with("bot.service")
            posts, _ = self.run_check(["frozen"], since, alerted, 2000.0)
            self.assertEqual(posts, [])  # once
            posts, _ = self.run_check(["running"], since, alerted, 2100.0)
        self.assertIn("runs again", posts[0])
        self.assertEqual((since, alerted), ({}, set()))

    def test_uses_service_helpers(self):
        """One source for the systemctl calls: harness/service.py (#1068)."""
        self.assertIs(watchdog.freezer_state, service.freezer_state)
        self.assertIs(watchdog.thaw, service.thaw)

    def test_no_auto_thaw(self):
        with mock.patch.object(watchdog.config, "WATCHDOG_AUTO_THAW", False):
            posts, thaw = self.run_check(["frozen"], {"bot.service": 0.0}, set(), 1000.0)
        thaw.assert_not_called()
        self.assertIn("systemctl --user thaw bot.service", posts[0])

    def test_unknown_state_is_quiet(self):
        posts, _ = self.run_check([""], {}, set(), 1000.0)
        self.assertEqual(posts, [])


@unittest.skipUnless(shutil.which("systemd-run") and os.environ.get("XDG_RUNTIME_DIR"), "needs a systemd user manager")
class RealFrozenUnitTests(unittest.TestCase):
    """A real frozen unit: a transient `sleep` service of its own (never a harness unit)."""

    def setUp(self):
        self.unit = f"watchdog-test-{os.getpid()}.service"
        r = subprocess.run(["systemd-run", "--user", "--quiet", "--collect", f"--unit={self.unit}", "sleep", "120"],
                           capture_output=True, timeout=30)
        if r.returncode:
            self.skipTest(f"systemd-run failed: {r.stderr!r}")
        self.addCleanup(subprocess.run, ["systemctl", "--user", "stop", self.unit], capture_output=True, timeout=30)
        self.addCleanup(subprocess.run, ["systemctl", "--user", "thaw", self.unit], capture_output=True, timeout=30)

    def test_frozen_unit_is_reported_and_thawed(self):
        if subprocess.run(["systemctl", "--user", "freeze", self.unit], capture_output=True, timeout=30).returncode:
            self.skipTest("this systemd can't freeze units")
        self.assertEqual(watchdog.freezer_state(self.unit), "frozen")
        posts, since, alerted = [], {}, set()
        with mock.patch.object(watchdog, "_units", return_value=[self.unit]), \
                mock.patch.object(watchdog.config, "WATCHDOG_AUTO_THAW", True), \
                mock.patch.object(watchdog.config, "WATCHDOG_FROZEN_AFTER", 0), \
                mock.patch.object(watchdog, "_post_all", side_effect=lambda ch, t: posts.append(t)):
            watchdog.check_frozen(since, alerted, [1], time.time())
            watchdog.check_frozen(since, alerted, [1], time.time() + 60)
        self.assertEqual(len(posts), 1)
        self.assertIn("thawed", posts[0])
        self.assertEqual(watchdog.freezer_state(self.unit), "running")


class StaleTests(unittest.TestCase):
    def test_alive_but_not_processing(self):
        with mock.patch.object(watchdog, "freezer_state", return_value="frozen"):
            text = watchdog.stale_alert({"pid": os.getpid()}, 400, False)
        self.assertIn("alive but not processing", text)
        self.assertIn("thaw", text)
        with mock.patch.object(watchdog, "freezer_state", return_value="running"):
            self.assertIn("event loop", watchdog.stale_alert({"pid": os.getpid()}, 400, False))

    def test_down(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        text = watchdog.stale_alert({"pid": dead.pid}, 400, True)
        self.assertIn("appears down", text)
        self.assertIn("disk is full", text)


class GatewayTests(unittest.TestCase):
    def run_check(self, payload, alerted, now):
        posts = []
        with mock.patch.object(watchdog, "_post_all", side_effect=lambda ch, t: posts.append(t)):
            return watchdog.check_gateway(payload, alerted, now), posts

    def test_down_then_back(self):
        after = watchdog.config.WATCHDOG_GATEWAY_AFTER
        p = {"gateway_ok": False, "gateway_ok_at": 1000.0, "last_channel_id": 5}
        self.assertEqual(self.run_check(p, False, 1000.0 + after - 1), (False, []))
        alerted, posts = self.run_check(p, False, 1000.0 + after + 1)
        self.assertTrue(alerted)
        self.assertIn("not connected to Discord", posts[0])
        self.assertEqual(self.run_check(p, True, 5000.0), (True, []))
        alerted, posts = self.run_check({"gateway_ok": True, "gateway_ok_at": 5000.0, "last_channel_id": 5},
                                        True, 5000.0)
        self.assertFalse(alerted)
        self.assertIn("again", posts[0])

    def test_old_bot_without_field(self):
        self.assertEqual(self.run_check({"ts": 1}, False, 1e9), (False, []))


class PostTests(unittest.TestCase):
    def test_user_agent(self):
        """Discord's Cloudflare refuses urllib's default User-Agent with 403 (error 1010)."""
        with mock.patch.object(watchdog.urllib.request, "urlopen") as urlopen:
            watchdog._post(1, "x")
        req = urlopen.call_args[0][0]
        self.assertTrue(req.get_header("User-agent").startswith("DiscordBot "))


if __name__ == "__main__":
    unittest.main()
