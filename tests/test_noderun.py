"""The guard for agent jobs on the user's Windows game PC (scripts/windows/noderun.py, work item 2769)."""
import importlib.util
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "noderun", Path(__file__).resolve().parent.parent / "scripts" / "windows" / "noderun.py")
noderun = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(noderun)


class NoderunTest(unittest.TestCase):
    def guard(self, appid=0, use=None, own=()):
        return noderun.Guard(lambda: appid, lambda: use or {}, lambda: set(own))

    def test_free(self):
        g = self.guard(use={5: 3.0})
        self.assertEqual([g.reason() for _ in range(3)], [None] * 3)

    def test_a_steam_game_stops_the_job_at_the_first_check(self):
        self.assertIn("RunningAppID 730", self.guard(appid=730).reason())

    def test_another_process_must_use_the_gpu_in_two_checks_in_a_row(self):
        use = {5: 60.0}
        g = noderun.Guard(lambda: 0, lambda: dict(use), set)
        self.assertIsNone(g.reason())
        use[5] = 0.0
        self.assertIsNone(g.reason())
        use[5] = 60.0
        self.assertIsNone(g.reason())
        self.assertIn("process 5 uses 60 %", g.reason())

    def test_the_gpu_use_of_the_job_does_not_count(self):
        g = self.guard(use={7: 99.0, 8: 2.0}, own={7})
        self.assertEqual([g.reason() for _ in range(3)], [None] * 3)

    def test_pid_use_takes_the_busiest_engine(self):
        eng = "pid_{}_luid_0x0_0x1_phys_0_eng_{}_engtype_{}"
        self.assertEqual(noderun.pid_use([(eng.format(12, 0, "3D"), 10.0), (eng.format(12, 1, "Copy"), 30.0),
                                          (eng.format(9, 0, "3D"), 1.0), ("_Total", 50.0)]), {12: 30.0, 9: 1.0})


if __name__ == "__main__":
    unittest.main()
