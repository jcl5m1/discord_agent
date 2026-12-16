"""Fast-forward of the shared checkouts (#872): which checkouts move and which are skipped.

    .venv/bin/python -m unittest tests.test_sharedff
"""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from harness import sharedff

ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          env=ENV).stdout.strip()


def commit(repo: Path, name: str) -> str:
    (repo / name).write_text(name)
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", name)
    return git(repo, "rev-parse", "HEAD")


class SharedFFTests(unittest.TestCase):
    def setUp(self):
        # Scratch under ~/, not /tmp (machine rule).
        t = tempfile.TemporaryDirectory(dir=Path.home(), prefix=".test-sharedff-")
        self.addCleanup(t.cleanup)
        root = Path(t.name)
        self.origin = root / "origin.git"
        git(root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.dev = root / "dev"  # where "subagents" push from
        git(root, "clone", "-q", str(self.origin), str(self.dev))
        git(self.dev, "checkout", "-q", "-b", "main")
        self.base = commit(self.dev, "a")
        git(self.dev, "push", "-q", "-u", "origin", "main")
        self.shared = root / "shared"
        git(root, "clone", "-q", str(self.origin), str(self.shared))
        self.top = os.path.realpath(self.shared)
        self.log = root / "ff.jsonl"

    def push_new(self) -> str:
        head = commit(self.dev, f"c{len(git(self.dev, 'log', '--oneline').splitlines())}")
        git(self.dev, "push", "-q", "origin", "main")
        return head

    def head(self) -> str:
        return git(self.shared, "rev-parse", "HEAD")

    def test_clean_checkout_fast_forwards(self):
        new = self.push_new()
        r = sharedff.ff_checkout(self.top)
        self.assertEqual((r.status, r.old, r.new, r.branch), ("ff", self.base, new, "main"))
        self.assertEqual(self.head(), new)
        self.assertEqual(sharedff.ff_checkout(self.top).status, "current")

    def test_untracked_files_do_not_block(self):
        (self.shared / "scratch.txt").write_text("x")
        new = self.push_new()
        self.assertEqual(sharedff.ff_checkout(self.top).status, "ff")
        self.assertEqual(self.head(), new)

    def test_dirty_tree_is_skipped(self):
        (self.shared / "a").write_text("changed")
        self.push_new()
        self.assertEqual(sharedff.ff_checkout(self.top).status, "dirty")
        self.assertEqual(self.head(), self.base)
        self.assertEqual((self.shared / "a").read_text(), "changed")
        git(self.shared, "add", "a")  # staged is dirty too
        self.assertEqual(sharedff.ff_checkout(self.top).status, "dirty")

    def test_ahead_is_skipped_and_reported_once(self):
        local = commit(self.shared, "unpushed")
        sweeper = sharedff.Sweeper(self.log)
        news = sweeper.sweep([self.top])
        self.assertEqual([r.status for r in news], ["ahead"])
        self.assertIn("1 commit(s) not on origin/main", news[0].detail)
        self.assertEqual(self.head(), local)
        self.assertEqual(sweeper.sweep([self.top]), [])  # the same state is not news again
        self.assertEqual(json.loads(self.log.read_text().splitlines()[0])["status"], "ahead")
        self.assertIn("needs a person", sharedff.note_text(news))

    def test_diverged_is_skipped(self):
        local = commit(self.shared, "local")
        self.push_new()
        self.assertEqual(sharedff.ff_checkout(self.top).status, "diverged")
        self.assertEqual(self.head(), local)

    def test_other_branch_is_skipped(self):
        git(self.shared, "checkout", "-q", "-b", "feature", "--track", "origin/main")
        self.push_new()
        r = sharedff.ff_checkout(self.top, branches=())
        self.assertEqual((r.status, r.detail), ("branch", "on feature"))
        self.assertEqual(self.head(), self.base)
        self.assertEqual(sharedff.ff_checkout(self.top, branches=("feature",)).status, "ff")

    def test_detached_head_is_skipped(self):
        git(self.shared, "checkout", "-q", "--detach")
        self.push_new()
        self.assertEqual(sharedff.ff_checkout(self.top).status, "branch")

    def test_merge_in_progress_is_skipped(self):
        Path(git(self.shared, "rev-parse", "--absolute-git-dir"), "MERGE_HEAD").write_text(self.base)
        self.push_new()
        r = sharedff.ff_checkout(self.top)
        self.assertEqual((r.status, r.detail), ("busy", "MERGE_HEAD"))
        self.assertEqual(self.head(), self.base)

    def test_leased_checkout_is_skipped(self):
        self.push_new()
        r = sharedff.ff_checkout(self.top, leases=("gpu", "shared"))
        self.assertEqual((r.status, r.detail), ("leased", "shared"))
        self.assertEqual(self.head(), self.base)

    def test_sweep_logs_ff_and_note(self):
        new = self.push_new()
        news = sharedff.Sweeper(self.log).sweep([self.top], trigger=872)
        self.assertEqual([r.status for r in news], ["ff"])
        rec = json.loads(self.log.read_text())
        self.assertEqual((rec["old"], rec["new"], rec["trigger"]), (self.base, new, 872))
        self.assertIn(f"shared (main): {self.base[:9]} -> {new[:9]}", sharedff.note_text(news))

    def test_checkouts_dedupes_and_skips_non_repos(self):
        sub = self.shared / "sub"
        sub.mkdir()
        tops = sharedff.checkouts([str(self.shared), str(sub), str(self.shared.parent), "/nonexistent"], extra=())
        self.assertEqual(tops, [self.top])

    def test_fetch_failure_is_an_error_not_a_crash(self):
        git(self.shared, "remote", "set-url", "origin", str(self.shared.parent / "missing.git"))
        r = sharedff.ff_checkout(self.top)
        self.assertEqual(r.status, "error")
        self.assertEqual(self.head(), self.base)


if __name__ == "__main__":
    unittest.main()
