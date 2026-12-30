"""self-heal loop (work item 2690, harness/selfheal.py): detection, owner mapping, rate limit, escalation.

Only fakes: fake reasons, fake health.json lines, fake cgroup folders, a fake wl. Nothing is sent and nothing is paused.

    .venv/bin/python -m unittest tests.test_selfheal
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import selfheal as sh

M = "m1"
IO = [{"kind": "io", "text": "IO pressure 60 % (avg60; max 30)"}]
MEM = [{"kind": "swap", "text": "swap 40 MB/s (max 20)"}]
BUSY = [{"kind": "io", "text": "IO pressure 60 % (resume below 15)"}]


def C(key, kind="io", owner="placeframe@m1", text="read 80 MB/s on sda", owner_text=""):
    return {"key": key, "kind": kind, "owner": owner, "how": "test", "text": text, "owner_text": owner_text,
            "cgroup": f"/user.slice/x/{key}", "pid": None, "cmd": ""}


def run(st, t, reasons=IO, busy=BUSY, heavy_left=False, culprits=(), tuned=False):
    with mock.patch.object(sh, "me", return_value="harness-2@m1"):
        return sh.step(st, t, reasons, busy, heavy_left, list(culprits), "IO pressure 60 %", tuned, M)


def sends(acts):
    return [a for a in acts if a["do"] == "send"]


class Detection(unittest.TestCase):
    def test_calm_node_no_episode(self):
        st, acts = run({}, 0, reasons=[], busy=[])
        self.assertIsNone(st.get("episode"))
        self.assertEqual(acts, [])

    def test_detect_then_hold_before_message(self):
        cs = [C("pf-clean-jobs.service")]
        st, acts = run({}, 0, culprits=cs)
        self.assertEqual([a["event"] for a in acts if a["do"] == "log"], ["detect"])
        st, acts = run(st, 600, culprits=cs)  # 10 min: still in the hold
        self.assertEqual(sends(acts), [])
        self.assertEqual(st["episode"]["waits"], "hold")
        st, acts = run(st, sh.HOLD_S, culprits=cs)
        self.assertEqual([a["to"] for a in sends(acts)], ["placeframe@m1"])
        self.assertIn("pf-clean-jobs.service", sends(acts)[0]["text"])

    def test_waits_while_governor_can_pause(self):
        cs = [C("pf-x.service")]
        st, _ = run({}, 0, culprits=cs)
        st, acts = run(st, sh.HOLD_S + 1, heavy_left=True, culprits=cs)
        self.assertEqual(sends(acts), [])
        self.assertIn("governor", st["episode"]["waits"])

    def test_culprit_seen_once_is_not_named(self):
        st, _ = run({}, 0)
        st, acts = run(st, sh.HOLD_S, culprits=[C("pf-once.service")])
        self.assertEqual(sends(acts), [])

    def test_between_levels_keeps_episode_calm_ends_it(self):
        st, _ = run({}, 0)
        st, _ = run(st, 100, reasons=[], busy=BUSY)
        self.assertIsNotNone(st["episode"])
        st, acts = run(st, 200, reasons=[], busy=[])
        self.assertIsNone(st["episode"])
        self.assertEqual(acts[0]["event"], "calm")

    def test_cause_kinds(self):
        self.assertEqual(sh.cause_of(IO + [{"kind": "disk"}]), {"io"})
        self.assertEqual(sh.cause_of(MEM + [{"kind": "mem"}]), {"mem"})
        self.assertEqual(sh.cause_of([]), set())

    def test_mem_culprit_only_for_mem_cause(self):
        cs = [C("minio", kind="mem", text="9 GB")]
        st, _ = run({}, 0, culprits=cs)
        st, acts = run(st, sh.HOLD_S, culprits=cs)  # IO reasons: a memory culprit is not asked
        self.assertEqual(sends(acts), [])
        st, _ = run({}, 0, reasons=MEM, culprits=cs)
        st, acts = run(st, sh.HOLD_S, reasons=MEM, culprits=cs)
        self.assertEqual(sends(acts)[0]["cause"], "mem")


class Culprits(unittest.TestCase):
    HEALTH = {"top_io": [
        {"cgroup": "/user.slice/u/app.slice/pf-clean-jobs.service", "read_mbs": 80.1, "write_mbs": 0.0,
         "device": "hdd12t-data", "pid": 7, "owner": "unit pf-clean-jobs (MemoryMax 896M)", "cmd": "python clean"},
        {"cgroup": "/user.slice/u/app.slice/heavy-gradle-2773525.scope", "read_mbs": 59.1, "write_mbs": 0,
         "device": "hdd12t-data", "pid": 8, "owner": "heavy gradle job of jcl5m1"},
        {"cgroup": "/user.slice", "read_mbs": 3, "write_mbs": 6, "nprocs": 196, "device": "sda", "leaves": [
            {"cgroup": "/user.slice/u/app.slice/heavy-default-1.scope", "read_mbs": 50, "owner": "heavy x"},
            {"cgroup": "/user.slice/u/app.slice/pf-job-worker@1.service", "read_mbs": 0, "write_mbs": 0,
             "swap_out_mbs": 30.0, "swap_in_mbs": 1.0, "owner": "unit pf-job-worker@1"},
            {"cgroup": "/user.slice/u/app.slice/tiny.service", "read_mbs": 0.5, "owner": "unit tiny"}]},
        {"cgroup": "/system.slice/docker-abc.scope", "read_mbs": 7.4, "write_mbs": 0, "device": "sda", "pid": 9,
         "owner": "container placeframe-minio-1 (MemoryMax 8G)", "cmd": "minio server"}]}

    def test_io_culprits_skip_heavy_and_small(self):
        keys = [c["key"] for c in sh.io_culprits(self.HEALTH)]
        self.assertEqual(keys, ["pf-clean-jobs.service", "pf-job-worker@1.service", "placeframe-minio-1"])

    def test_mem_leaves_and_culprits(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for name, anon, swap in (("a/pf-big.service", 6 << 30, 2 << 30), ("a/small.service", 100 << 20, 0),
                                     ("a/heavy-ml-1.scope", 9 << 30, 0)):
                p = root / name
                p.mkdir(parents=True)
                (p / "memory.stat").write_text(f"anon {anon}\nfile 5\n")
                (p / "memory.swap.current").write_text(f"{swap}\n")
            leaves = sh.mem_leaves(root)
            self.assertEqual(len(leaves), 3)  # "a" has children: not a leaf
            cs = sh.mem_culprits(leaves)
            self.assertEqual([c["key"] for c in cs], ["pf-big.service"])
            self.assertEqual(cs[0]["mib"], 8192)


class Owners(unittest.TestCase):
    RULES = sh.DEFAULT_RULES

    def own(self, c, links=None):
        return sh.owner_of(c, links or {}, self.RULES, M)

    def test_agent_scope(self):
        c = C("agent-harness 2-1234abcd.scope", owner_text="agent harness 2")
        self.assertEqual(self.own(c)[0], "harness-2@m1")

    def test_started_by_agent(self):
        c = C("x.service", owner_text="unit x (MemoryMax 1G), started by agent placeframe-compute")
        self.assertEqual(self.own(c)[0], "placeframe-compute@m1")

    def test_wl_link_parent(self):
        links = {"sub2639-tests": {"by": "placeframe@m1/sub-2639", "task": 2639}}
        w, how = self.own(C("sub2639-tests.service"), links)
        self.assertEqual(w, "placeframe@m1")
        self.assertIn("2639", how)

    def test_template_unit_link(self):
        links = {"pf-job-worker": {"by": "placeframe-compute@m1", "task": 5}}
        self.assertEqual(self.own(C("pf-job-worker@2.service"), links)[0], "placeframe-compute@m1")

    def test_rules(self):
        self.assertEqual(self.own(C("pf-clean-jobs.service"))[0], "placeframe@m1")
        self.assertEqual(self.own(C("placeframe-minio-1"))[0], "placeframe@m1")
        gradle = C("session-3.scope")
        gradle["cmd"] = "/home/u/rs-testenv/sdk/jdk-17/bin/java GradleDaemon"
        self.assertEqual(self.own(gradle)[0], "ci-remotesupportlivekit@gx10-645d")

    def test_unknown(self):
        self.assertIsNone(self.own(C("gnome-shell.scope"))[0])

    def test_file_rules_first(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "selfheal_owners.json"
            f.write_text(json.dumps({"rules": [{"match": "^pf-clean", "worker": "janitor@{host}"}]}))
            with mock.patch.object(sh, "rules_path", return_value=f):
                rules = sh.load_rules()
        self.assertEqual(sh.owner_of(C("pf-clean-jobs.service"), {}, rules, M)[0], "janitor@m1")

    def test_unit_links_live_only(self):
        rows = [{"task": 1, "target": "a", "machine": M, "by": "p@m1/sub-1", "end": None},
                {"task": 2, "target": "b", "machine": M, "by": "p@m1", "end": 5.0},
                {"task": 3, "target": "c.service", "machine": "other", "by": "q@o", "end": None},
                {"task": 4, "target": "d.service", "machine": M, "by": "r@m1", "end": None}]
        fake = mock.Mock(return_value=(True, json.dumps(rows)))
        with mock.patch.object(sh, "me", return_value="h@m1"):
            links = sh.unit_links(M, fake)
        self.assertEqual(sorted(links), ["a", "d"])


class RateLimit(unittest.TestCase):
    def test_one_message_per_owner_cause_per_6h(self):
        cs = [C("pf-a.service"), C("pf-b.service")]
        st, _ = run({}, 0, culprits=cs)
        st, acts = run(st, sh.HOLD_S, culprits=cs)
        self.assertEqual(len(sends(acts)), 1)  # one message with both units
        self.assertIn("pf-b.service", sends(acts)[0]["text"])
        st, acts = run(st, sh.HOLD_S + 600, culprits=cs)
        self.assertEqual(sends(acts), [])
        st, acts = run(st, sh.HOLD_S + sh.RATE_S, culprits=cs)
        self.assertEqual(len(sends(acts)), 1)

    def test_other_cause_and_owner_are_separate(self):
        cs = [C("pf-a.service"), C("rs-x.service", owner="ci@gx"), C("pf-m.service", kind="mem")]
        st, _ = run({}, 0, reasons=IO + MEM, culprits=cs)
        st, acts = run(st, sh.HOLD_S, reasons=IO + MEM, culprits=cs)
        self.assertEqual(sorted((a["to"], a["cause"]) for a in sends(acts)),
                         [("ci@gx", "io"), ("placeframe@m1", "io"), ("placeframe@m1", "mem")])

    def test_rate_limit_survives_a_new_episode(self):
        cs = [C("pf-a.service")]
        st, _ = run({}, 0, culprits=cs)
        st, acts = run(st, sh.HOLD_S, culprits=cs)
        self.assertEqual(len(sends(acts)), 1)
        st, _ = run(st, sh.HOLD_S + 60, reasons=[], busy=[])  # calm
        self.assertIsNone(st["episode"])
        t = sh.HOLD_S + 120
        st, _ = run(st, t, culprits=cs)
        st, acts = run(st, t + sh.HOLD_S, culprits=cs)
        self.assertEqual(sends(acts), [])
        self.assertIn("placeframe@m1|io", st["episode"]["asked"])

    def test_no_owner_no_message(self):
        cs = [C("gnome.scope", owner=None)]
        st, _ = run({}, 0, culprits=cs)
        st, acts = run(st, sh.HOLD_S, culprits=cs)
        self.assertEqual(sends(acts), [])


class Escalation(unittest.TestCase):
    def episode(self, tuned=False, cs=None):
        cs = cs or [C("pf-a.service", owner_text="unit pf-a")]
        st, _ = run({}, 0, culprits=cs)
        st, _ = run(st, sh.HOLD_S, culprits=cs)
        return st, cs

    def blocks(self, acts):
        return [a for a in acts if a["do"] == "block"]

    def test_no_escalation_before_2h(self):
        st, cs = self.episode()
        st, acts = run(st, sh.HOLD_S + sh.ESCALATE_S - 60, culprits=cs)
        self.assertEqual(self.blocks(acts), [])

    def test_escalates_once_with_apply_script_when_not_tuned(self):
        st, cs = self.episode()
        st, acts = run(st, sh.HOLD_S + sh.ESCALATE_S, culprits=cs)
        b = self.blocks(acts)
        self.assertEqual(len(b), 1)
        self.assertTrue(b[0]["text"].startswith("Needs user OK: on m1 run: `sudo bash "))
        self.assertIn("apply-recommended.sh", b[0]["text"])
        st, acts = run(st, sh.HOLD_S + sh.ESCALATE_S + 600, culprits=cs)
        self.assertEqual(self.blocks(acts), [])

    def test_escalates_with_stop_when_tuned(self):
        st, cs = self.episode()
        st, acts = run(st, sh.HOLD_S + sh.ESCALATE_S, culprits=cs, tuned=True)
        self.assertIn("`systemctl --user stop pf-a.service`", self.blocks(acts)[0]["text"])
        cs = [C("placeframe-minio-1", owner_text="container placeframe-minio-1 (MemoryMax 8G)")]
        st, _ = self.episode(cs=cs)
        st, acts = run(st, sh.HOLD_S + sh.ESCALATE_S, culprits=cs, tuned=True)
        self.assertIn("`docker stop placeframe-minio-1`", self.blocks(acts)[0]["text"])

    def test_no_escalation_when_calm(self):
        st, cs = self.episode()
        st, _ = run(st, sh.HOLD_S + 60, reasons=[], busy=[])
        self.assertIsNone(st["episode"])
        st, acts = run(st, sh.HOLD_S + sh.ESCALATE_S, culprits=cs)
        self.assertEqual(self.blocks(acts), [])

    def test_tuned_reads_zswap_and_swappiness(self):
        with tempfile.TemporaryDirectory() as d:
            r = Path(d)
            (r / "sys/module/zswap/parameters").mkdir(parents=True)
            (r / "proc/sys/vm").mkdir(parents=True)
            (r / "sys/module/zswap/parameters/enabled").write_text("N\n")
            (r / "proc/sys/vm/swappiness").write_text("20\n")
            self.assertFalse(sh.tuned(r))
            (r / "sys/module/zswap/parameters/enabled").write_text("Y\n")
            (r / "proc/sys/vm/swappiness").write_text("10\n")
            self.assertTrue(sh.tuned(r))


class Containers(unittest.TestCase):
    """Work item 2798: a container that hangs is reported to its owner, else to the user."""

    def tick(self, problem, held=(), ok=True):
        from harness import heavy, heavy_gov
        wl, seen = mock.Mock(return_value=(ok, "[]")), {"c1": {"since": 0, "told": True}}
        with mock.patch.object(heavy_gov, "check_containers", return_value=[problem] if problem else []), \
                mock.patch.object(heavy, "holders", return_value=list(held)), \
                mock.patch.object(sh, "write_log"), mock.patch.object(sh, "load_rules", return_value=[]), \
                mock.patch.object(sh, "me", return_value="harness-2@m1"):
            sh.containers_tick(seen, M, False, 0, wl)
        return [c.args[0][:2] for c in wl.call_args_list if c.args[0][0] != "links"], seen["c1"]["told"]

    def test_owner_or_block(self):
        p = {"cid": "c1", "name": "box", "unit": "heavy-gpu-1", "text": "x"}
        held = [{"unit": "heavy-gpu-1", "who": "placeframe@m1/sub-3"}]
        self.assertEqual(self.tick(p, held), ([["send", "placeframe@m1"]], True))
        self.assertEqual(self.tick(p), ([["block", str(sh.ITEM)]], True))
        self.assertEqual(self.tick(p, held, ok=False)[1], False)  # sent again at the next tick
        self.assertEqual(self.tick(None)[0], [])


class Execute(unittest.TestCase):
    def test_dry_run_sends_nothing_and_logs(self):
        with tempfile.TemporaryDirectory() as d:
            fake = mock.Mock(return_value=(True, "sent"))
            with mock.patch.object(sh, "log_path", return_value=Path(d) / "l.jsonl"), \
                    mock.patch.object(sh, "me", return_value="h@m1"):
                sh.execute([{"do": "send", "to": "p@m1", "cause": "io", "text": "t"}], M, True, 1.0, fake)
                fake.assert_not_called()
                sh.execute([{"do": "send", "to": "p@m1", "cause": "io", "text": "t"},
                            {"do": "block", "text": "Needs user OK: x"}], M, False, 2.0, fake)
            argv = [c.args[0] for c in fake.call_args_list]
            self.assertEqual(argv[0][:2], ["send", "p@m1"])
            self.assertIn("--task", argv[0])
            self.assertEqual(argv[1][:2], ["block", str(sh.ITEM)])
            events = [json.loads(x)["event"] for x in (Path(d) / "l.jsonl").read_text().splitlines()]
            self.assertEqual(events, ["send", "send", "block"])

    def test_status_lines(self):
        st, _ = Escalation().episode()
        with mock.patch.object(sh, "mode", return_value="on"):
            lines = sh.status_lines(st, now=sh.HOLD_S + 60)
        self.assertIn("OVER since", lines[0])
        self.assertTrue(any(x.startswith("  asked placeframe@m1 about io") for x in lines))
        with mock.patch.object(sh, "mode", return_value="on"):
            self.assertIn("calm", sh.status_lines({}, now=1)[0])


if __name__ == "__main__":
    unittest.main()
