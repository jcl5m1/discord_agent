"""/tmp care (#1024): what the cleaner removes and what it keeps.

    .venv/bin/python -m unittest tests.test_tmpcare
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from harness import tmpcare

NOW = time.time()
H = 3600


def entry(root: Path, name: str, idle_h: float, size: int = 2 << 20, is_dir: bool = True) -> dict:
    p = root / name
    if is_dir:
        p.mkdir()
        (p / "f").write_bytes(b"x" * 10)
    else:
        p.write_bytes(b"x" * size)
    return {"path": str(p), "name": name, "dir": is_dir, "bytes": size, "idle_h": idle_h}


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t"})


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux only")
class DecideTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.status = tmpcare.parse_item_status("#1013 p2 claimed  a [x] t\n#982 p2 done     a [x] t\n"
                                                "#547 p1 dropped  a [x] t\n")

    def test_parse_item_status(self):
        self.assertEqual(self.status, {1013: "claimed", 982: "done", 547: "dropped"})

    def test_done_item_goes_after_an_hour_open_item_stays(self):
        self.assertEqual(tmpcare.decide(entry(self.root, "sub982", 2), set(), self.status, NOW)[0], "remove")
        self.assertEqual(tmpcare.decide(entry(self.root, "s547", 2), set(), self.status, NOW)[0], "remove")
        self.assertEqual(tmpcare.decide(entry(self.root, "sub982b", 0.5), set(), self.status, NOW)[0], "keep")
        self.assertEqual(tmpcare.decide(entry(self.root, "wt-1013", 5), set(), self.status, NOW)[0], "keep")

    def test_a_datestamp_is_not_an_item_number(self):
        e = entry(self.root, "pf-1013-261209_003439.apk", 5, is_dir=False)
        self.assertEqual(tmpcare.decide(e, set(), self.status, NOW)[0], "keep")

    def test_unchanged_a_day_goes(self):
        self.assertEqual(tmpcare.decide(entry(self.root, "flutter_tools.X", 25), set(), {}, NOW)[0], "remove")
        self.assertEqual(tmpcare.decide(entry(self.root, "flutter_tools.Y", 23), set(), {}, NOW)[0], "keep")

    def test_python_temp_folders_go_after_six_hours(self):
        for name in ("tmp81ip5kui", "pf_test_incidents_8fwxr2b7", "pf_test_bad_machines_s_4kcm6h"):
            self.assertEqual(tmpcare.decide(entry(self.root, name, 7), set(), {}, NOW)[0], "remove", name)
        self.assertEqual(tmpcare.decide(entry(self.root, "tmpiob2tuby", 5), set(), {}, NOW)[0], "keep")
        self.assertEqual(tmpcare.decide(entry(self.root, "tmp-my-build", 7), set(), {}, NOW)[0], "keep")
        e = entry(self.root, "tmpafidu12p", 7)
        self.assertEqual(tmpcare.decide(e, {e["path"] + "/f"}, {}, NOW)[0], "keep")

    def test_in_use_system_small_and_lock_entries_stay(self):
        e = entry(self.root, "sub982", 30)
        self.assertEqual(tmpcare.decide(e, {e["path"] + "/f"}, self.status, NOW),
                         ("keep", "in use by a process or container"))
        self.assertEqual(tmpcare.decide(entry(self.root, "claude-1000", 30), set(), {}, NOW)[0], "keep")
        self.assertEqual(tmpcare.decide(entry(self.root, "systemd-private-x", 30), set(), {}, NOW)[0], "keep")
        self.assertEqual(tmpcare.decide(entry(self.root, "pf_backup.lock", 30, size=3 << 20, is_dir=False),
                                        set(), {}, NOW)[0], "keep")
        self.assertEqual(tmpcare.decide(entry(self.root, "note.txt", 30, size=100, is_dir=False),
                                        set(), {}, NOW)[0], "keep")

    def test_unknown_use_keeps_everything(self):
        entry(self.root, "old", 0)
        with mock.patch.object(tmpcare, "in_use_paths", return_value=None), \
                mock.patch.object(tmpcare, "item_status", return_value={}):
            plan = tmpcare.plan(self.root, NOW + 100 * H)
        self.assertEqual([(e["name"], e["action"]) for e in plan], [("old", "keep")])


    def test_read_only_folders_are_removed(self):
        d = self.root / "ro"
        (d / "sub").mkdir(parents=True)
        (d / "sub" / "f").write_text("x")
        os.chmod(d / "sub", 0o500)
        self.assertEqual(tmpcare.remove_entry(d, []), "removed")
        self.assertFalse(d.exists())


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("git"), "needs Linux and git")
class GitTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.origin = self.root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(self.origin)], check=True)
        self.main = self.root / "main"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.main)], check=True, capture_output=True)
        (self.main / "a").write_text("a")
        git(self.main, "add", "a")
        git(self.main, "commit", "-qm", "a")
        git(self.main, "push", "-q", "origin", "HEAD:main")
        git(self.main, "fetch", "-q")
        self.tmp = self.root / "tmp"
        self.tmp.mkdir()

    def worktree(self, name: str) -> Path:
        wt = self.tmp / name
        git(self.main, "worktree", "add", "-q", "--detach", str(wt), "origin/main")
        return wt

    def test_clean_worktree_is_removed_and_unregistered(self):
        wt = self.worktree("wt-982")
        e = {"path": str(wt), "name": wt.name, "dir": True, "bytes": 1, "idle_h": 30}
        self.assertEqual(tmpcare.decide(e, set(), {}, NOW)[0], "remove")
        self.assertEqual(tmpcare.remove_entry(wt, e["worktrees"]), "removed")
        self.assertFalse(wt.exists())
        out = subprocess.run(["git", "-C", str(self.main), "worktree", "list"], capture_output=True, text=True).stdout
        self.assertNotIn("wt-982", out)

    def test_worktree_with_changes_or_unpushed_commits_stays(self):
        dirty = self.worktree("dirty")
        (dirty / "new").write_text("n")
        ahead = self.worktree("ahead")
        (ahead / "b").write_text("b")
        git(ahead, "add", "b")
        git(ahead, "commit", "-qm", "b")
        for wt in (dirty, ahead):
            e = {"path": str(wt), "name": wt.name, "dir": True, "bytes": 1, "idle_h": 30}
            action, why = tmpcare.decide(e, set(), {}, NOW)
            self.assertEqual(action, "keep", wt.name)
            self.assertIn("git changes", why)

    def test_nested_checkout_is_found(self):
        outer = self.tmp / "sub920"
        outer.mkdir()
        wt = self.worktree("sub920/repo")
        (wt / "x").write_text("x")
        e = {"path": str(outer), "name": outer.name, "dir": True, "bytes": 1, "idle_h": 30}
        self.assertEqual(tmpcare.decide(e, set(), {}, NOW)[0], "keep")


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux only")
class RunTests(unittest.TestCase):
    def test_run_removes_old_entries_and_writes_the_state(self):
        with tempfile.TemporaryDirectory() as d:
            root, data = Path(d) / "tmp", Path(d) / "data"
            root.mkdir()
            old = root / "old_build"
            old.mkdir()
            (old / "f").write_bytes(b"x" * 4096)
            new = root / "new_build"
            new.mkdir()
            with mock.patch.object(tmpcare, "STATE_PATH", data / "tmp.json"), \
                    mock.patch.object(tmpcare, "ACTIONS_PATH", data / "tmpcare.jsonl"), \
                    mock.patch.object(tmpcare, "in_use_paths", return_value=set()), \
                    mock.patch.object(tmpcare, "item_status", return_value={}), \
                    mock.patch.object(tmpcare, "WARN_BYTES", 0):
                dry = tmpcare.run(root, remove=False, now=time.time() + 30 * H)
                self.assertTrue(old.exists())
                self.assertEqual({Path(e["path"]).name for e in dry["removed"]}, {"old_build", "new_build"})
                state = tmpcare.run(root, remove=True, now=time.time() + 30 * H)
            self.assertFalse(old.exists())
            self.assertEqual(state["level"], "warn")
            self.assertTrue((data / "tmp.json").exists())
            lines = (data / "tmpcare.jsonl").read_text().splitlines()
            self.assertEqual([json.loads(x)["count"] for x in lines], [2])  # two small removals: one line
            self.assertIn("removed", tmpcare.format_state(state))


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux only")
class LogTests(unittest.TestCase):
    """#2966: the log stays small."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.data = Path(t.name) / "data"
        self.log = self.data / "tmpcare.jsonl"
        self.old = self.data / "tmpcare.jsonl.1"
        for name, value in (("STATE_PATH", self.data / "tmp.json"), ("ACTIONS_PATH", self.log)):
            p = mock.patch.object(tmpcare, name, value)
            p.start()
            self.addCleanup(p.stop)

    def clean(self, sizes: dict[str, int], results: dict | None = None, now: float = NOW, remove: bool = True) -> dict:
        """A run over made-up entries; results: name -> what remove_entry returns (or raises)."""
        plan = [{"path": f"/none/{n}", "name": n, "dir": True, "bytes": b, "idle_h": 30.0, "action": "remove",
                 "why": "unchanged 30.0 h"} for n, b in sizes.items()]

        def remove_entry(p, _worktrees):
            r = (results or {}).get(p.name, "removed")
            if isinstance(r, Exception):
                raise r
            return r

        with mock.patch.object(tmpcare, "plan", return_value=plan), \
                mock.patch.object(tmpcare, "remove_entry", side_effect=remove_entry):
            return tmpcare.run(Path("/none"), remove=remove, now=now)

    def lines(self) -> list[dict]:
        return [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_small_removals_are_one_line_and_large_ones_have_their_own(self):
        big = tmpcare.LOG_ENTRY_BYTES
        state = self.clean({**{f"s{i}": i for i in range(100)}, "big": big, "under": big - 1})
        own, small = self.lines()
        self.assertEqual((own["path"], own["bytes"], own["result"]), ("/none/big", big, "removed"))
        self.assertEqual((small["count"], small["bytes"]), (101, sum(range(100)) + big - 1))
        self.assertEqual(small["samples"], ["/none/under", "/none/s99", "/none/s98", "/none/s97", "/none/s96"])
        self.assertEqual(len(state["removed"]), 102)

    def test_no_line_without_a_removal(self):
        self.clean({})
        self.clean({"a": 1}, remove=False)
        self.assertEqual(self.lines(), [])

    def test_a_failure_is_logged_once_a_day_for_each_path(self):
        bad = {"a": "failed: x", "b": "failed: y"}
        for i in range(96):  # 24 h, a run each 15 min
            self.clean({"a": 0}, bad, NOW + i * 900)
        self.assertEqual([x["path"] for x in self.lines()], ["/none/a"])
        self.clean({"a": 0, "b": 0}, bad, NOW + 95 * 900)
        self.assertEqual([x["path"] for x in self.lines()], ["/none/a", "/none/b"])
        self.clean({"a": 0, "b": 0}, bad, NOW + 24 * H)
        self.assertEqual([x["path"] for x in self.lines()], ["/none/a", "/none/b", "/none/a"])
        self.assertEqual(self.lines()[-1]["result"], "failed: x")

    def test_a_broken_failure_file_is_ignored(self):
        self.data.mkdir()
        for text in ("{", "[]", '{"/none/a": "x"}'):
            (self.data / "tmpcare-failed.json").write_text(text)
            self.clean({"a": 0}, {"a": "failed: x"})
        self.assertEqual(len(self.lines()), 3)

    def test_removals_before_an_exception_are_logged(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            self.clean({"a": 1, "b": 1}, {"b": subprocess.TimeoutExpired("git", 120)})
        self.assertEqual([x["samples"] for x in self.lines()], [["/none/a"]])

    def test_the_log_rotates_with_one_old_copy(self):
        with mock.patch.object(tmpcare, "LOG_MAX_BYTES", 1):
            for name in ("a", "b", "c"):
                self.clean({name: 1})
        self.assertEqual(self.lines()[0]["samples"], ["/none/c"])
        self.assertEqual(json.loads(self.old.read_text())["samples"], ["/none/b"])
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), ["tmp.json", "tmpcare.jsonl", "tmpcare.jsonl.1"])


if __name__ == "__main__":
    unittest.main()
