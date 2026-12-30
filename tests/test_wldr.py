"""Worklog disaster recovery (#2608): retention, snapshot (backup API, tar, zstd, age) and the restore test.

    .venv/bin/python -m unittest tests.test_wldr
"""

import json
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from harness import wldr

DAY = 86400
NOW = 1_800_000_000.0  # 2027-01-15


def names_every(hours: float, days: float, now: float = NOW) -> list[str]:
    n, t = [], now
    while t > now - days * DAY:
        n.append(wldr.snap_name(t))
        t -= hours * 3600
    return n


class Retention(unittest.TestCase):
    def test_name_round_trip(self):
        self.assertEqual(wldr.snap_time(wldr.snap_name(NOW)), NOW)
        self.assertIsNone(wldr.snap_time("notes.txt"))
        self.assertIsNone(wldr.snap_time("worklog-20270115T000000Z.tar.zst.age.part"))

    def test_daily_then_weekly(self):
        names = names_every(24, 400)
        keep = wldr.to_keep(names, NOW)
        recent = [n for n in names if NOW - wldr.snap_time(n) <= 30 * DAY]
        self.assertTrue(set(recent) <= keep)  # every day of the last 30 days
        old = [n for n in keep if NOW - wldr.snap_time(n) > 30 * DAY]
        weeks = {time.strftime("%G-%V", time.gmtime(wldr.snap_time(n))) for n in old}
        self.assertEqual(len(weeks), len(old))  # at most one a week after 30 days
        self.assertTrue(all(NOW - wldr.snap_time(n) <= 365 * DAY for n in keep))  # nothing older than a year
        self.assertGreaterEqual(len(old), 45)

    def test_one_per_day(self):
        names = names_every(1, 3)  # hourly snapshots: one a day stays
        keep = wldr.to_keep(names, NOW)
        days = {time.strftime("%Y%m%d", time.gmtime(wldr.snap_time(n))) for n in keep}
        self.assertEqual(len(keep), len(days))
        self.assertIn(max(names), keep)  # the newest

    def test_newest_kept_even_if_old(self):
        old = [wldr.snap_name(NOW - 500 * DAY)]
        self.assertEqual(wldr.to_keep(old, NOW), set(old))

    def test_other_files_kept(self):
        self.assertIn("README", wldr.to_keep(["README"], NOW))


class DirTarget:
    """A target in a local folder, for the tests."""

    def __init__(self, path: Path):
        self.path, self.name = path, f"dir:{path}"
        path.mkdir(parents=True, exist_ok=True)

    def list(self):
        return [p.name for p in self.path.iterdir() if wldr.NAME_RE.match(p.name)]

    def put(self, src, name):
        shutil.copy(src, self.path / name)

    def get(self, name, dest):
        shutil.copy(self.path / name, dest)

    def delete(self, names):
        for n in names:
            (self.path / n).unlink()


@unittest.skipUnless(shutil.which("age") and shutil.which("age-keygen") and shutil.which("zstd"), "needs age, zstd")
class SnapshotAndVerify(unittest.TestCase):
    def setUp(self):
        base = Path.home() / ".cache"
        base.mkdir(exist_ok=True)
        self.dir = Path(tempfile.mkdtemp(prefix="test-wldr-", dir=base))  # under ~/, never /tmp
        self.addCleanup(shutil.rmtree, self.dir, True)
        d = self.dir
        self.db = d / "data/worklog.db"
        self.db.parent.mkdir()
        c = sqlite3.connect(self.db)
        c.execute("pragma journal_mode=wal")
        c.execute("create table events(id integer primary key, json text not null)")
        for op in ("add", "claim", "add", "done"):
            c.execute("insert into events(json) values (?)", (json.dumps({"op": op}),))
        c.commit()
        self.live = c  # an open writer, as the worklog server
        self.addCleanup(c.close)
        (d / "data/instances.json").write_text("{}")
        (d / "data/worklog_token").write_text("tok")
        (d / ".env").write_text("A=1")
        self.files = [(d / "data/instances.json", "data/instances.json"), (d / "data/worklog_token", "data/worklog_token"),
                      (d / "data/worklog_token_nonraw", "data/worklog_token_nonraw"), (d / ".env", ".env")]
        self.key = d / "age.key"
        subprocess.run(["age-keygen", "-o", str(self.key)], check=True, capture_output=True)
        self.recip = subprocess.run(["age-keygen", "-y", str(self.key)], check=True, capture_output=True,
                                    text=True).stdout.strip()
        for name, value in (("WORK", d / "work"), ("STATE", d / "data/wldr_state.json"), ("DB", self.db),
                            ("FILES", self.files), ("AGE_KEY", self.key)):
            p = mock.patch.object(wldr, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(wldr, "recipient", lambda: self.recip)
        p.start()
        self.addCleanup(p.stop)

    def test_round_trip(self):
        out = self.dir / "s.age"
        man = wldr.make_snapshot(out, db=self.db, files=self.files, recip=self.recip)
        self.assertEqual(man["db"]["items"], 2)
        self.assertNotIn(b"tok", out.read_bytes())  # encrypted
        self.assertEqual([p.name for p in (self.dir / "work").iterdir()], [])  # no plain copy left
        dest = self.dir / "x"
        dest.mkdir()
        wldr.open_snapshot(out, dest, key=self.key)
        facts = wldr.check_unpacked(dest)
        self.assertEqual((facts["check"], facts["items"], facts["events"]), ("ok", 2, 4))
        self.assertEqual((dest / "data/worklog_token").read_text(), "tok")

    def test_wrong_key_fails(self):
        out = self.dir / "s.age"
        wldr.make_snapshot(out, db=self.db, files=self.files, recip=self.recip)
        other = self.dir / "other.key"
        subprocess.run(["age-keygen", "-o", str(other)], check=True, capture_output=True)
        dest = self.dir / "x"
        dest.mkdir()
        with self.assertRaises(Exception):
            wldr.open_snapshot(out, dest, key=other)

    def test_missing_required_file(self):
        (self.dir / ".env").unlink()
        with self.assertRaises(RuntimeError):
            wldr.make_snapshot(self.dir / "s.age", db=self.db, files=self.files, recip=self.recip)

    def test_snapshot_upload_prune_and_verify(self):
        good = DirTarget(self.dir / "t1")
        old = wldr.snap_name(time.time() - 3 * DAY - 3600)
        older = wldr.snap_name(time.time() - 3 * DAY - 7200)  # same day as old: pruned
        for n in (old, older):
            (good.path / n).write_bytes(b"x")
        bad = mock.Mock(name="bad")
        bad.name = "bad"
        bad.put.side_effect = subprocess.CalledProcessError(1, ["scp"], stderr="no route")
        self.assertEqual(wldr.cmd_snapshot(tgts=[good, bad]), 1)  # one target down: the other still gets it
        names = sorted(good.list())
        self.assertEqual(len(names), 2)
        self.assertIn(old, names)
        state = json.loads(wldr.STATE.read_text())
        self.assertIn("no route", state["errors"]["bad"]["error"])
        with mock.patch.object(wldr, "alert") as alert:
            self.assertEqual(wldr.cmd_verify(tgts=[good], litestream=False), 0)
            alert.assert_not_called()  # no message on success

    def test_verify_alerts_on_stale_and_broken(self):
        stale = DirTarget(self.dir / "stale")
        wldr.make_snapshot(stale.path / wldr.snap_name(time.time() - 27 * 3600), db=self.db, files=self.files,
                           recip=self.recip)
        broken = DirTarget(self.dir / "broken")
        (broken.path / wldr.snap_name(time.time())).write_bytes(b"not age")
        empty = DirTarget(self.dir / "empty")
        with mock.patch.object(wldr, "alert") as alert:
            self.assertEqual(wldr.cmd_verify(tgts=[stale, broken, empty], litestream=False), 1)
        problems = alert.call_args[0][0]
        self.assertEqual(len(problems), 3)
        self.assertIn("27 h old", problems[0])
        self.assertIn("fails", problems[1])
        self.assertIn("no snapshot", problems[2])

    def test_backup_sees_uncommitted_wal_content_committed_only(self):
        self.live.execute("insert into events(json) values (?)", (json.dumps({"op": "add"}),))  # not committed
        facts = wldr.backup_db(self.db, self.dir / "copy.db")
        self.assertEqual((facts["check"], facts["items"]), ("ok", 2))
        self.live.commit()
        facts = wldr.backup_db(self.db, self.dir / "copy2.db")
        self.assertEqual(facts["items"], 3)


if __name__ == "__main__":
    unittest.main()
