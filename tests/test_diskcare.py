"""Disk care: cold-data scan, move to the secondary drive and back, old temp files, the levels.

    .venv/bin/python -m unittest tests.test_diskcare
"""

import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from harness import config, diskcare

OLD = time.time() - 30 * 86400
REAL_STALLED = diskcare._stalled  # setUp patches it


def make(path: Path, size: int = 2048, old: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    if old:
        os.utime(path, (OLD, OLD))


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("rsync"), "needs Linux and rsync")
class DiskCareTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home, self.drive = Path(tmp.name) / "home", Path(tmp.name) / "drive"
        self.drive.mkdir()
        for p in (mock.patch.object(diskcare, "HOME", self.home), mock.patch.object(diskcare, "OFFLOAD_MIN_GB", 1e-6),
                  mock.patch.object(diskcare, "ACTIONS_PATH", Path(tmp.name) / "actions.jsonl"),
                  mock.patch.object(diskcare, "_open_paths", return_value=set()),
                  mock.patch.object(diskcare, "_stalled", return_value=False),
                  mock.patch.object(diskcare, "USE_CTIME", False)):  # a test can't set ctime back
            p.start()
            self.addCleanup(p.stop)

    def test_scan_finds_cold_folders_only(self):
        make(self.home / "old_data" / "a.bin")
        make(self.home / "mixed" / "cold" / "b.bin")
        make(self.home / "mixed" / "hot" / "c.bin", old=False)
        make(self.home / "repo" / ".git" / "HEAD")
        make(self.home / "repo" / "big.bin")
        make(self.home / ".config" / "x" / "y.bin")
        (self.home / "venv").mkdir()
        (self.home / "venv" / "pyvenv.cfg").write_text("x")
        make(self.home / "venv" / "lib" / "z.bin")
        for d in ("old_data", "mixed/cold", "venv", "venv/lib"):  # folders themselves are old too
            os.utime(self.home / d, (OLD, OLD))
        found = sorted(Path(c["path"]).relative_to(self.home).as_posix() for c in diskcare.scan())
        self.assertEqual(found, ["mixed/cold", "old_data"])

    def test_offload_and_restore(self):
        make(self.home / "old_data" / "sub" / "a.bin", size=5000)
        line = diskcare.offload(str(self.home / "old_data"), str(self.drive))
        self.assertIn("symlink left", line)
        self.assertTrue((self.home / "old_data").is_symlink())
        self.assertEqual((self.home / "old_data" / "sub" / "a.bin").stat().st_size, 5000)  # path still works
        self.assertTrue((self.drive / "old_data" / "sub" / "a.bin").exists())
        diskcare.restore(str(self.home / "old_data"))
        self.assertFalse((self.home / "old_data").is_symlink())
        self.assertTrue((self.home / "old_data" / "sub" / "a.bin").exists())
        self.assertFalse((self.drive / "old_data").exists())
        with self.assertRaises(SystemExit):
            diskcare.offload("/etc", str(self.drive))  # outside the home folder

    def test_old_temp_files_only(self):
        tmp = self.home / "tmp"
        make(tmp / "old.txt")
        os.utime(tmp / "old.txt", (OLD, OLD))
        make(tmp / "new.txt", old=False)
        freed = diskcare._old_tmp(tmp, 2)
        self.assertEqual((freed, sorted(p.name for p in tmp.iterdir())), (2048, ["new.txt"]))

    def test_step_cleans_then_moves_until_target(self):
        G = 1024 ** 3
        usage = iter([(91.0, 10 * G), (91.0, 10 * G), (85.0, 20 * G), (79.0, 30 * G), (79.0, 30 * G)])
        with mock.patch.object(diskcare.disk, "usage", side_effect=lambda p: next(usage)), \
                mock.patch.object(diskcare, "clean", return_value=["cache: 1 GB"]), \
                mock.patch.object(diskcare, "scan", return_value=[{"path": "/a", "gb": 5, "days": 20},
                                                                   {"path": "/b", "gb": 3, "days": 20},
                                                                   {"path": "/c", "gb": 1, "days": 20}]), \
                mock.patch.object(diskcare, "offload", side_effect=lambda p: f"moved {p}") as off, \
                mock.patch.object(config, "DISK_OFFLOAD_TO", str(self.drive)):
            state = diskcare.step({}, time.time())
        self.assertEqual([c.args[0] for c in off.call_args_list], ["/a", "/b"])  # stopped under 80%
        self.assertEqual(state["level"], "ok")
        self.assertTrue(any(a["text"].startswith("cleaned") for a in state["actions"]))


    def _step(self, state, usage=(86.0, 50 * 1024 ** 3), stalled=False, now=None):
        """Run one step with a fixed disk usage; returns (new state, clean mock, scan mock)."""
        with mock.patch.object(diskcare.disk, "usage", return_value=usage), \
                mock.patch.object(diskcare, "_stalled", return_value=stalled), \
                mock.patch.object(diskcare, "clean", return_value=["total freed: 0 B"]) as cl, \
                mock.patch.object(diskcare, "scan", return_value=[]) as sc, \
                mock.patch.object(config, "DISK_OFFLOAD_TO", ""):
            return diskcare.step(dict(state), now or time.time()), cl, sc

    def test_clean_that_freed_little_waits_6h(self):
        now = time.time()
        _, cl, _ = self._step({"cleaned": now - 2 * 3600, "clean_freed": 10 << 20, "scanned": now}, now=now)
        cl.assert_not_called()
        _, cl, _ = self._step({"cleaned": now - 7 * 3600, "clean_freed": 10 << 20, "scanned": now}, now=now)
        cl.assert_called_once()
        state, cl, _ = self._step({"cleaned": now - 2 * 3600, "clean_freed": 500 << 20, "scanned": now}, now=now)
        cl.assert_called_once()
        self.assertEqual(state["clean_freed"], 0)  # the fixed usage frees nothing
        _, cl, _ = self._step({"cleaned": now - 2 * 3600, "clean_freed": 0, "scanned": now},
                              usage=(96.0, 20 * 1024 ** 3), now=now)
        cl.assert_called_once()  # critical: every hour

    def test_no_rescan_at_warn_after_an_empty_scan(self):
        now, warn = time.time(), (91.0, 40 * 1024 ** 3)
        state, _, sc = self._step({"cleaned": now, "scanned": now - 3600}, usage=warn, now=now)
        sc.assert_called_once()  # no record of the last result: scan once
        self.assertEqual(state["scan_found"], 0)
        state, _, sc = self._step(state, usage=warn, now=now + 600)
        sc.assert_not_called()
        _, _, sc = self._step(state, usage=warn, now=now + diskcare.SCAN_EVERY + 1)
        sc.assert_called_once()  # SCAN_EVERY still applies

    def test_stall_defers_clean_and_scan_unless_critical(self):
        state, cl, sc = self._step({}, usage=(91.0, 40 * 1024 ** 3), stalled=True)
        cl.assert_not_called()
        sc.assert_not_called()
        self.assertEqual((state["level"], state["pct"]), ("warn", 91.0))
        _, cl, sc = self._step({}, usage=(96.0, 20 * 1024 ** 3), stalled=True)
        cl.assert_called_once()
        sc.assert_called_once()

    def test_stalled_reads_io_pressure(self):
        for some, want in ((55.0, True), (40.0, True), (12.0, False), (None, False)):
            with mock.patch("harness.iomon.psi", return_value=(some, None)), \
                    mock.patch.object(config, "IO_STALL_PSI_PCT", 40.0):
                self.assertEqual(REAL_STALLED(), want, some)


if __name__ == "__main__":
    unittest.main()
