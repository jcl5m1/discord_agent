"""harness/linkjobs.py and `wl link`: a long job linked to a work item; its progress is progress on the claim,
a stalled job is flagged once with its evidence (placeframe #828)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import config, idlemon, linkjobs, progress
from harness.worklog import CommandError, Worklog, run_command
from tests.test_idlemon import MIN, T0, A, Base, agent_row


class LinkCommandTests(unittest.TestCase):
    def setUp(self):
        self.state = Worklog()
        self.seq = 0
        self.apply({"op": "add", "by": A, "title": "Build"})

    def apply(self, ev):
        self.seq += 1
        return self.state.apply(((int(T0 * 1000) - 1420070400000) << 22) | self.seq, ev)

    def wl(self, line):
        return run_command(self.state, line, A, set(), machine="m")

    def test_link_unit_job_watch_list_and_off(self):
        _, ev, _ = self.wl("link 1 --unit pf-683-richmond.service")
        self.assertEqual(ev, {"op": "link", "by": A, "task": 1, "kind": "unit", "target": "pf-683-richmond.service",
                              "machine": "m"})
        self.assertEqual(self.apply(ev), (True, "#1: linked unit pf-683-richmond.service"))
        self.apply(self.wl("link 1 --job 0cd733e254a4")[1])
        self.apply(self.wl("link 1 --watch /tmp/x/progress.txt")[1])
        self.apply(self.wl("link 1 --job 0cd733e254a4")[1])  # the same link again: no copy
        self.assertEqual([x["kind"] for x in self.state.tasks[1].links], ["unit", "watch", "job"])
        text = self.wl("link 1")[0]
        self.assertIn("#1 unit pf-683-richmond.service on m", text)
        self.assertIn("linked: unit pf-683-richmond.service on m; ", self.wl("show 1")[0])
        ok, out = self.apply(self.wl("link 1 --off --watch /tmp/x/progress.txt")[1])
        self.assertTrue(ok, out)
        self.assertEqual(len(self.state.tasks[1].links), 2)
        self.assertTrue(self.apply(self.wl("link 1 --off")[1])[0])
        self.assertEqual(self.state.tasks[1].links, [])
        self.assertFalse(self.apply(self.wl("link 1 --off")[1])[0])  # nothing to remove

    def test_resolve_job_by_reconstruction_id(self):
        """#850: a reconstruction id (or its 8+ character prefix) maps to the job folder that names it."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        jobs = Path(tmp.name) / "jobs"
        run = jobs / "0cd733e254a4"
        (run / "work").mkdir(parents=True)
        (run / "job.json").write_text(json.dumps({"state": "running"}))
        (run / "work" / "reconstruct.json").write_text(json.dumps(
            {"reconstruction_id": "47683ac6-eb33-49d8-b8fa-178e2e2fe319"}))
        done = jobs / "2911cf4d6524"
        done.mkdir()
        (done / "job.json").write_text(json.dumps({"state": "succeeded", "result": {
            "reconstruction_id": "e3d69129-06f4-4b60-86b7-9ee800b1c821"}}))
        with mock.patch.object(config, "IDLEMON_JOB_DIRS", [str(jobs)]):
            self.assertEqual(linkjobs.resolve_job("0cd733e254a4"), (run, ""))
            self.assertEqual(linkjobs.resolve_job(str(run)), (run, ""))
            d, why = linkjobs.resolve_job("47683ac6")
            self.assertEqual((d, why), (run, "reconstruction 47683ac6 is job 0cd733e254a4"))
            self.assertEqual(linkjobs.resolve_job("47683AC6-eb33-49d8-b8fa-178e2e2fe319")[0], run)
            self.assertEqual(linkjobs.resolve_job("e3d69129")[0], done)
            self.assertEqual(linkjobs.probe_job("47683ac6", T0)["evidence"].split(":")[0], "job 0cd733e254a4")
            for bad in ("4768", "deadbeef", "/x/y", "nope"):
                d, why = linkjobs.resolve_job(bad)
                self.assertIsNone(d)
                self.assertIn("no job folder", why)
            (done / "work").mkdir()
            (done / "work" / "reconstruct.json").write_text(json.dumps({"reconstruction_id": "47683ac6-ffff"}))
            d, why = linkjobs.resolve_job("47683ac6")
            self.assertIsNone(d)
            self.assertIn("matches 2 jobs", why)
            p = linkjobs.probe_job("deadbeef", T0)
            self.assertTrue(p["missing"])
            self.assertEqual(p["stage"], "not found")

    def test_link_checks(self):
        for line in ("link 1 --watch rel/path.txt", "link 1 --unit 'a b'", "link 1 --job '../x'",
                     "link 1 --unit u --job j"):
            with self.assertRaises(CommandError, msg=line):
                self.wl(line)
        self.assertFalse(self.apply({"op": "link", "by": A, "task": 1, "kind": "cron", "target": "x"})[0])
        self.assertFalse(self.apply({"op": "link", "by": A, "task": 9, "kind": "unit", "target": "x"})[0])
        self.assertIn("wl link N", run_command(self.state, "help", A, set())[0])

    def test_link_is_not_progress_by_itself(self):
        from harness.worklog import no_progress
        self.apply({"op": "claim", "by": A, "task": 1})
        self.apply(self.wl("link 1 --unit u")[1])
        self.assertEqual(no_progress(self.state.tasks[1], T0 + 30 * MIN)[0], 30 * MIN)


class ProbeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_job_state_files(self):
        job = self.dir / "jobs" / "abc123"
        (job / "work").mkdir(parents=True)
        (job / "job.json").write_text(json.dumps({"state": "running"}))
        (job / "log.txt").write_text("stitch\n  server: extracting_features 10/90\n")
        (job / "work" / ".done-stitch").touch()
        with mock.patch.object(config, "IDLEMON_JOB_DIRS", [str(self.dir / "jobs")]):
            p = linkjobs.probe_job("abc123", T0)
            self.assertFalse(p["ended"])
            self.assertIn("running, 1 stage(s) done (last: stitch)", p["evidence"])
            self.assertIn("extracting_features 10/90", p["evidence"])
            (job / "work" / ".done-views").touch()
            self.assertNotEqual(linkjobs.probe_job("abc123", T0)["fp"], p["fp"])
            (job / "job.json").write_text(json.dumps({"state": "failed"}))
            os.utime(job / "log.txt", (T0 - 60, T0 - 60))
            self.assertFalse(linkjobs.probe_job("abc123", T0)["ended"])  # a manual rerun writes its log
            os.utime(job / "log.txt", (T0 - 3600, T0 - 3600))
            self.assertTrue(linkjobs.probe_job(str(job), T0)["ended"])  # an absolute job folder works too
            self.assertEqual(linkjobs.probe_job("nope", T0)["fp"], "missing")

    def test_rented_part_progress_from_lease_ticket(self):
        """#2118: job.json "queued" and no local log.txt while the ingest part runs on a rented host: the leased
        ticket's log_tail is progress; a lease renewal with the same log_tail is not."""
        job = self.dir / "jobs" / "c2266c99f507-r6"
        job.mkdir(parents=True)
        (job / "job.json").write_text(json.dumps({"state": "queued"}))
        lease = self.dir / "leases" / f"ingest-{job.name}"
        lease.mkdir(parents=True)
        tf = lease / "ticket.json"
        ticket = {"state": "leased", "part": "ingest", "dir": job.name, "stage": "calibrate",
                  "lease": {"host": "vast-1", "until": T0 + 600}, "log_tail": ["step R", "     stitched 12000/41776"]}
        tf.write_text(json.dumps(ticket))
        os.utime(tf, (T0 - 30, T0 - 30))
        with mock.patch.object(config, "IDLEMON_JOB_DIRS", [str(self.dir / "jobs")]):
            p = linkjobs.probe_job(job.name, T0)
            self.assertFalse(p["ended"] or p.get("missing"))
            self.assertIn("ingest part leased on vast-1 (stage calibrate)", p["evidence"])
            self.assertIn("stitched 12000/41776", p["evidence"])
            self.assertNotIn("; no log.txt", p["evidence"])
            ticket["lease"]["until"] = T0 + 1200  # a renewal, no new log line: no change
            tf.write_text(json.dumps(ticket))
            self.assertEqual(linkjobs.probe_job(job.name, T0 + 60)["fp"], p["fp"])
            ticket["log_tail"].append("     stitched 12500/41776")  # new remote log output: a change
            tf.write_text(json.dumps(ticket))
            q = linkjobs.probe_job(job.name, T0 + 60)
            self.assertNotEqual(q["fp"], p["fp"])
            self.assertIn("lease EXPIRED", linkjobs.probe_job(job.name, T0 + 3600)["evidence"])
            # The ticket ended (the work tar is back): only the job folder counts again.
            tf.write_text(json.dumps(dict(ticket, state="succeeded", lease=None)))
            r = linkjobs.probe_job(job.name, T0 + 60)
            self.assertNotIn("leased", r["evidence"])
            self.assertIn("; no log.txt", r["evidence"])
            # A job that has ended does not read its ticket.
            tf.write_text(json.dumps(ticket))
            (job / "job.json").write_text(json.dumps({"state": "done"}))
            self.assertNotIn("leased", linkjobs.probe_job(job.name, T0 + 60)["evidence"])

    def _redo(self, ticket: dict | None = None):
        """A redo job folder as a leased part makes it (#938): log.txt and work/, no job.json."""
        jobs = self.dir / "jobs"
        job = jobs / "6dd16243f8e3-r1"
        (job / "work").mkdir(parents=True)
        (job / "log.txt").write_text("     mapping: 257 frames registered, global bundle adjustment\n")
        (job / "work" / "sampling.json").write_text("{}")
        for p in (job / "log.txt", job / "work" / "sampling.json"):
            os.utime(p, (T0 - 120, T0 - 120))
        if ticket is not None:
            lease = self.dir / "leases" / f"ingest-{job.name}"
            lease.mkdir(parents=True)
            (lease / "ticket.json").write_text(json.dumps(ticket))
            other = self.dir / "leases" / "ingest-x-6dd16243f8e3-r1"  # another job's ticket: not read as this one
            other.mkdir()
            (other / "ticket.json").write_text(json.dumps({"state": "failed", "dir": "x-6dd16243f8e3-r1"}))
        return jobs, job

    def test_redo_job_without_job_json_is_a_job(self):
        """#938: a folder with log.txt and no job.json resolves; its log.txt / work/ mtimes are its progress."""
        jobs, job = self._redo({"state": "leased", "part": "ingest", "dir": "6dd16243f8e3-r1", "exit_code": None})
        with mock.patch.object(config, "IDLEMON_JOB_DIRS", [str(jobs)]):
            self.assertEqual(linkjobs.resolve_job("6dd16243f8e3-r1"), (job, ""))
            self.assertEqual(linkjobs.resolve_job(str(job)), (job, ""))
            p = linkjobs.probe_job("6dd16243f8e3-r1", T0)
            self.assertFalse(p["ended"] or p.get("missing"))
            self.assertIn("no job.json, lease ingest leased", p["evidence"])
            self.assertIn("257 frames registered", p["evidence"])
            self.assertEqual(linkjobs.probe_job("6dd16243f8e3-r1", T0 + 60)["fp"], p["fp"])  # no change
            os.utime(job / "log.txt", (T0, T0))  # new log output
            q = linkjobs.probe_job("6dd16243f8e3-r1", T0)
            self.assertNotEqual(q["fp"], p["fp"])
            (job / "work" / "fisheye").mkdir()  # a new entry in work/ (top level)
            os.utime(job / "work" / "fisheye", (T0 + 30, T0 + 30))
            self.assertNotEqual(linkjobs.probe_job("6dd16243f8e3-r1", T0 + 30)["fp"], q["fp"])
            # The ingest part succeeded: the build part follows, the job has not ended.
            t = self.dir / "leases" / "ingest-6dd16243f8e3-r1" / "ticket.json"
            t.write_text(json.dumps({"state": "succeeded", "part": "ingest", "dir": "6dd16243f8e3-r1"}))
            self.assertFalse(linkjobs.probe_job("6dd16243f8e3-r1", T0 + 3600)["ended"])
            t.write_text(json.dumps({"state": "failed", "part": "ingest", "dir": "6dd16243f8e3-r1", "exit_code": 1}))
            self.assertFalse(linkjobs.probe_job("6dd16243f8e3-r1", T0 + 60)["ended"])  # its log is not quiet yet
            end = linkjobs.probe_job("6dd16243f8e3-r1", T0 + 3600)
            self.assertTrue(end["ended"])
            self.assertIn("lease ingest failed (exit 1)", end["evidence"])
            # Still refused: an id with no folder, and a folder with neither job.json nor log.txt.
            (jobs / "empty").mkdir()
            for bad in ("6dd16243f8e3-r2", "empty"):
                d, why = linkjobs.resolve_job(bad)
                self.assertIsNone(d)
                self.assertIn("no job.json or log.txt", why)

    def test_redo_job_without_job_json_stalls_and_unreadable_is_not_found(self):
        """#938: a redo folder (no lease ticket) whose log.txt and work/ do not change for the limit is stalled;
        one that cannot be read is said once as not found, never as a stall."""
        jobs, job = self._redo()
        task = mock.Mock(num=1, status="claimed", owner=A, links=[{"kind": "job", "target": job.name}])
        st = mock.Mock(tasks={1: task})
        limit = linkjobs.stall_limit("job")
        with mock.patch.object(config, "IDLEMON_JOB_DIRS", [str(jobs)]):
            poller = linkjobs.Poller(self.dir / "idle")
            self.assertEqual(poller.tick(st, "", T0), [])
            os.utime(job / "log.txt", (T0 + limit / 2, T0 + limit / 2))  # alive: new log output
            self.assertEqual(poller.tick(st, "", T0 + limit / 2), [])
            self.assertEqual(poller.tick(st, "", T0 + limit), [])  # changed limit/2 ago: not stalled
            ev = poller.tick(st, "", T0 + 1.5 * limit)
            self.assertEqual([e["kind"] for e in ev], ["stalled"])
            self.assertIn("no job.json, no lease ticket", ev[0]["rec"]["evidence"])
            with mock.patch.object(linkjobs, "probe_job", side_effect=PermissionError("denied")):
                poller = linkjobs.Poller(self.dir / "idle2")
                kinds = []
                for m in range(0, 3 * int(limit), int(limit) // 2):
                    for e in poller.tick(st, "", T0 + m):
                        kinds.append(e["kind"])
                        poller.mark(e)
            self.assertEqual(kinds, ["missing"])
            self.assertEqual(progress.claim_progress(poller.jobs, T0), {})

    def test_watch_touch_is_not_progress(self):
        f = self.dir / "progress.txt"
        f.write_text("stage 1/3\n")
        a = linkjobs.probe_watch(str(f), T0)
        os.utime(f, (T0 + 60, T0 + 60))
        self.assertEqual(linkjobs.probe_watch(str(f), T0)["fp"], a["fp"])
        f.write_text("stage 1/3\nstage 2/3\n")
        b = linkjobs.probe_watch(str(f), T0)
        self.assertNotEqual(b["fp"], a["fp"])
        self.assertIn("last line: stage 2/3", b["evidence"])

    def test_unit(self):
        def run(argv):
            if argv[0] == "systemctl":
                return "LoadState=loaded\nActiveState=active\nSubState=running\nResult=success\n"
            return json.dumps({"__CURSOR": "c1", "__REALTIME_TIMESTAMP": str(int((T0 - 120) * 1e6)),
                               "MESSAGE": "reconstructing 40%"})
        p = linkjobs.probe_unit("pf-x.service", T0, run)
        self.assertFalse(p["ended"])
        self.assertIn("unit pf-x.service: active (running); last journal line 2m ago: reconstructing 40%",
                      p["evidence"])
        gone = linkjobs.probe_unit("pf-x.service", T0, lambda argv: "LoadState=not-found\nActiveState=inactive\n"
                                   if argv[0] == "systemctl" else "")
        self.assertTrue(gone["ended"])

    def test_unit_bare_name_finds_the_heavy_scope(self):
        """#2063: `wl link N --unit heavy-ml-cpu-1991` names a heavy scope with no suffix. systemctl reads a bare
        name as .service (not-found); the probe must find heavy-ml-cpu-1991.scope and see it run."""
        asked = []

        def run(argv):
            if argv[0] == "systemctl":
                asked.append(argv[3])
                if argv[3] == "heavy-ml-cpu-1991.scope":
                    return "LoadState=loaded\nActiveState=active\nSubState=running\nResult=success\n"
                return "LoadState=not-found\nActiveState=inactive\nSubState=dead\nResult=success\n"
            asked.append(argv[3])
            return ""
        with mock.patch.object(linkjobs, "_heavy_alive", return_value=True):
            p = linkjobs.probe_unit("heavy-ml-cpu-1991", T0, run)
        self.assertFalse(p["ended"])
        self.assertIn("unit heavy-ml-cpu-1991.scope: active (running)", p["evidence"])
        self.assertEqual(asked, ["heavy-ml-cpu-1991.service", "heavy-ml-cpu-1991.scope", "heavy-ml-cpu-1991.scope"])
        gone = lambda argv: "LoadState=not-found\nActiveState=inactive\n" if argv[0] == "systemctl" else ""
        # A heavy job that waits for a slot has no scope; its heavy process runs: not ended.
        with mock.patch.object(linkjobs, "_heavy_alive", return_value=True):
            w = linkjobs.probe_unit("heavy-ml-cpu-1991", T0, gone)
        self.assertFalse(w["ended"])
        self.assertIn("waits for a slot", w["evidence"])
        # No scope and no heavy process: ended.
        with mock.patch.object(linkjobs, "_heavy_alive", return_value=False):
            e = linkjobs.probe_unit("heavy-ml-cpu-1991", T0, gone)
        self.assertTrue(e["ended"])
        self.assertIn("unit heavy-ml-cpu-1991: gone", e["evidence"])
        # A bare name of a service still finds the service first.
        svc = linkjobs.probe_unit("pf-x", T0, lambda argv: "LoadState=loaded\nActiveState=active\nSubState=running\n"
                                  if argv[0] == "systemctl" and argv[3] == "pf-x.service" else "")
        self.assertIn("unit pf-x.service: active (running)", svc["evidence"])

    def test_unit_quiet_but_busy_is_progress(self):
        """#858: a unit that logs to a file writes no journal lines; its CPU time or IO bytes that grow are
        progress, the same counters are not; sub-second CPU growth and unset counters do not change it."""
        def unit(cpu="[not set]", rd="[not set]", wr="[not set]", active="active", sub="running"):
            props = (f"LoadState=loaded\nActiveState={active}\nSubState={sub}\nResult=success\n"
                     f"CPUUsageNSec={cpu}\nIOReadBytes={rd}\nIOWriteBytes={wr}\n")
            return lambda argv: props if argv[0] == "systemctl" else ""
        a = linkjobs.probe_unit("u.service", T0, unit(cpu="5000000000"))
        self.assertIn("unit u.service: active (running); CPU time 5 s; no journal lines", a["evidence"])
        self.assertEqual(linkjobs.probe_unit("u.service", T0, unit(cpu="5400000000"))["fp"], a["fp"])
        self.assertNotEqual(linkjobs.probe_unit("u.service", T0, unit(cpu="6000000000"))["fp"], a["fp"])
        b = linkjobs.probe_unit("u.service", T0, unit(cpu="5000000000", rd="0", wr=str(3 * 2 ** 20)))
        self.assertIn("CPU time 5 s, IO 3 MiB", b["evidence"])
        self.assertNotEqual(linkjobs.probe_unit("u.service", T0, unit(cpu="5000000000", rd="1",
                                                                       wr=str(3 * 2 ** 20)))["fp"], b["fp"])
        unset = linkjobs.probe_unit("u.service", T0, unit(cpu=str(2 ** 64 - 1)))
        self.assertNotIn("CPU time", unset["evidence"])
        self.assertEqual(unset["fp"], linkjobs.probe_unit("u.service", T0, unit())["fp"])
        end = linkjobs.probe_unit("u.service", T0, unit(cpu="7000000000", active="inactive", sub="dead"))
        self.assertTrue(end["ended"])
        self.assertNotIn("CPU time", end["evidence"])

    def test_poller_quiet_unit_with_cpu_is_not_stalled(self):
        """A linked unit with no journal output: growing CPU keeps it running; no growth for the limit stalls it."""
        cpu = [1]
        run = lambda argv: (f"LoadState=loaded\nActiveState=active\nSubState=running\n"
                            f"CPUUsageNSec={cpu[0] * 10 ** 9}\n" if argv[0] == "systemctl" else "")
        task = mock.Mock(num=1, status="claimed", owner=A, links=[{"kind": "unit", "target": "u.service"}])
        st = mock.Mock(tasks={1: task})
        poller = linkjobs.Poller(self.dir, run=run)
        limit = linkjobs.stall_limit("unit")
        t = T0
        for _ in range(4):  # busy: CPU grows each poll
            self.assertEqual(poller.tick(st, "", t), [])
            cpu[0] += 30
            t += limit / 2
        self.assertEqual(poller.tick(st, "", t), [])
        ev = poller.tick(st, "", t + limit)  # quiet and idle: the same CPU time for the limit
        self.assertEqual([e["kind"] for e in ev], ["stalled"])
        self.assertIn("CPU time", ev[0]["rec"]["evidence"])


class MonitorTests(Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(config, "IDLEMON_LINK_STALL_WATCH_MIN", 30)
        p.start()
        self.addCleanup(p.stop)
        self.file = self.dir / "progress.txt"
        self.file.write_text("stage 1\n")
        self.svc.at(0).apply({"op": "add", "by": A, "title": "Long build", "topic": "app"})
        self.svc.at(0).apply({"op": "claim", "by": f"{A}/sub-1", "task": 1, "text": "start"})
        self.svc.at(0).apply({"op": "link", "by": f"{A}/sub-1", "task": 1, "kind": "watch",
                              "target": str(self.file), "machine": "m"})

    def claim(self, t):
        snap = json.loads((self.dir / "idle" / idlemon.SNAPSHOT).read_text())
        return next(c for c in snap["claims"] if c["n"] == 1)

    async def test_progress_keeps_the_claim_active_and_a_stall_is_flagged_once(self):
        agents = [agent_row(A, "idle", 0)]
        for k in range(1, 9):  # 80 min: the file gets a new line each 10 min
            self.file.write_text("".join(f"stage {i}\n" for i in range(k + 1)))
            await self.tick(k * 10 * MIN, agents)
            self.assertEqual(self.claim(k)["idle_s"], 0)
        self.assertEqual([d for d in self.svc.delivered if "#1" in d[1]], [])  # no idle-claim prompt
        self.assertEqual(progress.load_job_progress(str(self.dir / "idle" / linkjobs.STATE), self.svc.now), {1: self.svc.now})
        self.assertIn("Linked jobs", idlemon.text(json.loads((self.dir / "idle" / idlemon.SNAPSHOT).read_text())))
        # No change for 30 min: stalled; flagged once with the file's evidence.
        alerts = []
        for m in range(81, 115):
            alerts += await self.tick(m * MIN, agents)
        flags = [d for d in self.svc.delivered if "linked job stalled" in d[1]]
        self.assertEqual(len(flags), 1)
        self.assertEqual(flags[0][0], A)
        self.assertIn("last line: stage 8", flags[0][1])
        self.assertEqual(sum("is stalled" in a for a in alerts), 1)
        notes = [n for n in self.svc.state.tasks[1].notes if "is stalled" in n[2]]
        self.assertEqual(len(notes), 1)
        self.assertIn("last line: stage 8", notes[0][2])
        # The claim's idle clock runs from the last change (80 min).
        self.assertEqual(round(self.claim(0)["idle_s"] / MIN), 114 - 80)
        # New progress, then a second stall: a second flag.
        self.file.write_text("stage 9\n")
        await self.tick(115 * MIN, agents)
        self.assertEqual(self.claim(0)["idle_s"], 0)
        for m in range(116, 150):
            await self.tick(m * MIN, agents)
        self.assertEqual(len([d for d in self.svc.delivered if "linked job stalled" in d[1]]), 2)

    async def test_ended_job_is_told_once(self):
        self.svc.at(0).apply({"op": "link", "by": A, "task": 1, "kind": "unit", "target": "pf-x.service",
                              "machine": "m"})
        state = {"s": "active"}
        self.monitor.poller.run = lambda argv: (f"LoadState=loaded\nActiveState={state['s']}\nSubState=x\n"
                                                if argv[0] == "systemctl" else "")
        await self.tick(1 * MIN)
        state["s"] = "failed"
        for m in range(2, 6):
            await self.tick(m * MIN)
        ended = [d for d in self.svc.delivered if "linked job ended" in d[1]]
        self.assertEqual(len(ended), 1)
        self.assertIn("unit pf-x.service: failed", ended[0][1])

    async def test_job_not_found_is_flagged_at_once_and_is_no_progress(self):
        """#850: a --job link with no job folder: one message at once; it does not keep the claim active."""
        self.svc.at(0).apply({"op": "link", "by": f"{A}/sub-1", "task": 1, "kind": "watch", "off": True,
                              "target": str(self.file)})
        self.svc.at(0).apply({"op": "link", "by": f"{A}/sub-1", "task": 1, "kind": "job",
                              "target": "47683ac6", "machine": "m"})
        with mock.patch.object(config, "IDLEMON_JOB_DIRS", [str(self.dir / "jobs")]):
            for m in range(1, 6):
                await self.tick(m * MIN)
        told = [d for d in self.svc.delivered if "linked job not found" in d[1]]
        self.assertEqual(len(told), 1)
        self.assertEqual(told[0][0], A)
        self.assertIn("job 47683ac6", told[0][1])
        self.assertEqual(self.claim(0)["jobs"][0]["state"], "not found")
        self.assertEqual(progress.claim_progress(self.monitor.poller.jobs, self.svc.now), {})
        self.assertGreaterEqual(self.claim(0)["idle_s"], 5 * MIN)

    async def test_other_machine_does_not_poll(self):
        self.svc.machine = "other"
        await self.tick(1 * MIN)
        self.assertEqual(self.monitor.poller.jobs, {})


if __name__ == "__main__":
    unittest.main()
