"""The coordinator's rules: agent state, fallback, provider capability, assignment.

    .venv/bin/python -m unittest tests.test_coordinator
"""

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from harness import config, coordinator, limits
from harness.instances import Instance


class StateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for patch in (mock.patch.object(limits, "PATH", Path(self.tmp.name) / "usage_limit.json"),
                      mock.patch.object(config, "AUTO_FALLBACK", True),
                      mock.patch.object(config, "SECONDARY_PROVIDER", "kimi"),
                      mock.patch.object(config, "SECONDARY_MODEL", None)):
            patch.start()
            self.addCleanup(patch.stop)
        self.now = time.time()

    def inst(self, **kw):
        return Instance(channel_id=1, name="a", provider=kw.pop("provider", "claude"), workdir="/x", **kw)

    def state(self, inst, turn=None, busy=False, last_user=None, ended=0.0):
        last_user = self.now - 60 if last_user is None else last_user
        return coordinator.agent_state(inst, turn, busy, last_user, ended, self.now - 3600, self.now)

    def test_states(self):
        inst = self.inst()
        self.assertEqual(self.state(inst), ("idle", 60))
        self.assertEqual(self.state(inst, turn={"waiting_background": False}), ("busy", None))
        bg = {"waiting_background": True, "last_event_at": self.now - 30}
        self.assertEqual(self.state(inst, turn=bg), ("background", 30))
        self.assertEqual(self.state(inst, busy=True), ("busy", None))
        self.assertEqual(self.state(inst, last_user=self.now - 10 * 86400), ("dormant", None))
        self.assertEqual(self.state(self.inst(stopped=True)), ("stopped", None))

    def test_limit_with_and_without_secondary(self):
        limits._save({"resume_at": self.now + 3600, "known": True})
        inst = self.inst()
        self.assertTrue(coordinator.use_secondary(inst))
        self.assertEqual(coordinator.next_provider(inst), "kimi")
        self.assertEqual(self.state(inst)[0], "idle")
        off = self.inst(secondary_provider="")
        self.assertFalse(coordinator.use_secondary(off))
        self.assertEqual(self.state(off), ("limit", None))
        limits._save({"resume_at": self.now - 1, "known": True})
        self.assertFalse(coordinator.use_secondary(inst))
        self.assertEqual(coordinator.next_provider(inst), "claude")

    def test_background_capability(self):
        self.assertTrue(coordinator.background_ok("claude"))
        self.assertFalse(coordinator.background_ok("kimi"))
        self.assertFalse(coordinator.background_ok("muse"))
        self.assertFalse(coordinator.background_ok("unknown"))


if __name__ == "__main__":
    unittest.main()
