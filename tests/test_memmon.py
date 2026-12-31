"""Process recorder: memory, swap, pressure, top processes by memory and CPU, events.

    .venv/bin/python -m unittest tests.test_memmon
"""

import csv
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from harness import memmon


@unittest.skipUnless(sys.platform.startswith("linux"), "reads /proc")
class MemmonTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = mock.patch.object(memmon, "DIR", Path(tmp.name))
        p.start()
        self.addCleanup(p.stop)

    def test_sample_write_and_report(self):
        # Keep every busy process: on a loaded machine this test process is not in the top TOP_N by CPU (#2120).
        p = mock.patch.object(memmon, "TOP_N", 1_000_000)
        p.start()
        self.addCleanup(p.stop)
        rec = memmon.Recorder()
        rec.processes()
        end = time.time() + 0.3
        while time.time() < end:  # use some CPU, so this process shows up
            sum(range(10000))
        row = rec.sample()
        self.assertEqual(len(row), len(memmon.HEADER))
        top_mem, top_cpu = json.loads(row[6]), json.loads(row[7])
        self.assertTrue(top_mem and {"pid", "rss_mib", "swap_mib", "cmd"} <= set(top_mem[0]))
        self.assertTrue(any(p["pid"] == __import__("os").getpid() for p in top_cpu))
        memmon.write(row)
        memmon.write(row)
        with next(memmon.DIR.glob("*.csv")).open() as fh:
            rows = list(csv.reader(fh))
        self.assertEqual((rows[0], len(rows)), (memmon.HEADER, 3))
        text = "\n".join(memmon.summary_lines([], time.time()))
        self.assertIn("**Memory**", text)
        self.assertIn("GB —", text)

    def test_low_and_ok_events_once_each(self):
        events = []
        rec = memmon.Recorder(lambda ev, **kw: events.append((ev, kw)))
        top = json.dumps([{"pid": 1, "rss_mib": 9000, "swap_mib": 100, "cmd": "python big.py"}])
        row = lambda pct: ["t", str(pct), 0, "90", 1, 1, top, "[]"]  # noqa: E731
        for pct in (30, 8, 5, 12, 20, 25):
            rec.events(row(pct))
        self.assertEqual([e for e, _ in events], ["mem_low", "mem_ok"])
        self.assertIn("9100 MiB", events[0][1]["top"][0])
        self.assertIn("python big.py", events[0][1]["top"][0])
        text = "\n".join(memmon.summary_lines([{"ts": time.time(), "event": "mem_low", **events[0][1]}], time.time()))
        self.assertIn("Low memory", text)


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(sys.platform.startswith("linux"), "reads /proc")
class QuietStallLoopTests(unittest.TestCase):
    """#1530: the monitor writes ok and a quiet note (not warn) for a stall in one capped cgroup."""

    def run_once(self, avail: float, hot: list[dict], some300: float = 15.0) -> dict:
        import asyncio

        from harness import config, health, iomon
        with tempfile.TemporaryDirectory(dir=Path.home()) as d:
            state = Path(d) / "health.json"
            cg = "/user.slice/heavy-ml-cpu-1.scope"
            with mock.patch.object(memmon, "DIR", Path(d)), mock.patch.object(health, "STATE_PATH", state), \
                    mock.patch.object(config, "MEM_MONITOR", True), \
                    mock.patch.object(memmon, "_quick", return_value=(avail, 37.0, 22.0, 5.0)), \
                    mock.patch.object(memmon, "TIGHT_EVERY", 0.01), \
                    mock.patch.object(health.Actor, "warn_scripts") as self.warn_scripts, \
                    mock.patch.object(iomon, "psi", return_value=(1.0, 0.0)), \
                    mock.patch.object(health, "psi_some", return_value=(22.0, some300)), \
                    mock.patch.object(health, "hot_cgroups", return_value=[dict(h, cg=cg) for h in hot]), \
                    mock.patch("harness.owners.owner", return_value="heavy ml-cpu job of w@m"), \
                    mock.patch("harness.owners.Context"):
                async def go():
                    stop = asyncio.Event()
                    task = asyncio.create_task(memmon.run(stop))
                    for _ in range(300):
                        await asyncio.sleep(0.02)
                        if state.exists():
                            break
                    stop.set()
                    await task
                asyncio.run(go())
                return json.loads(state.read_text())

    def test_capped_cgroup_stall_is_quiet(self):
        s = self.run_once(76.0, [{"some": 20.0, "current": 1300, "limit": 5120}])
        self.assertEqual(s["level"], "ok")
        self.assertEqual(s["quiet"]["kind"], "local")
        self.assertEqual(s["quiet"]["worker"], "w@m")
        self.warn_scripts.assert_not_called()

    def test_low_ram_still_warns(self):
        s = self.run_once(8.0, [{"some": 20.0, "current": 1300, "limit": 5120}])
        self.assertEqual(s["level"], "warn")
        self.assertIsNone(s["quiet"])
        self.warn_scripts.assert_called()  # #2834
