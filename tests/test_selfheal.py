"""self-heal loop (work items 2690 and 3012, harness/selfheal.py): detection, owner mapping, rate limit, escalation.

Only fakes: fake reasons, fake health.json lines, fake cgroup folders, a fake wl or a worklog in memory (MemWl). Nothing is sent and nothing is paused.

    .venv/bin/python -m unittest tests.test_selfheal
"""

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from harness import selfheal as sh
from harness import worklog, worklog_service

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


class MemWl:
    """A wl runner on a real Worklog in memory: the real commands and rules, and nothing leaves the test."""

    def __init__(self):
        self.state, self.n, self.calls = worklog.Worklog(), 0, []

    def __call__(self, argv, timeout=60.0):
        self.calls.append(list(argv))
        try:
            text, ev, _ = worklog.run_command(self.state, argv, "", set())
        except worklog.CommandError as e:
            return False, str(e)
        if ev is None:
            return True, text
        self.n += 1
        now_id = int((time.time() - 1420070400) * 1000) << 22
        return self.state.apply(now_id + self.n, ev)

    def cmds(self, name):
        return [c for c in self.calls if c[0] == name]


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


class ItemNumbers(unittest.TestCase):
    """Work item 3012: the owner from a work item number in the unit name."""

    def setUp(self):
        p = mock.patch.object(sh, "me", return_value="harness-2@m1")
        p.start()
        self.addCleanup(p.stop)

    LIST = ("#2830 p1 claimed  placeframe@m1/sub-2830 (5m ago) [placeframe] Person masks\n"
            "#2145 p2 claimed  placeframe-compute@m1/sub-9 (LAPSED) [placeframe] Redact again\n"
            "#2914 p2 blocked  om@m1/sub-1                 [om] Proof\n"
            "#2915 p2 blocked  gone@m1                     [om] Proof\n"
            "#2916 p2 open                                 [om] write to x@m1 about it\n"
            "#2917 p2 blocked  johnny@lgitech.net          [om] A person holds it\n")
    WORKERS = "Agents and subagents:\n  om@m1       stale  seen 01-01 10:00 on m1  x\n"

    def own(self, key, links=None, rules=sh.DEFAULT_RULES):
        self.wl = mock.Mock(side_effect=lambda argv, t: (True, {"list": self.LIST, "workers": self.WORKERS}[argv[0]]))
        return sh.owner_of(C(key), links or {}, rules, M, sh.ItemOwners(M, self.wl))[0]

    def test_numbers(self):
        for key, want in {"sub2830-pcseries.service": [2830], "om360-proof-2914.service": [2914],
                          "om360-proof-2914b.service": [2914], "pf-reredact-2145-w0": [2145],
                          "pf-sub893-review.service": [893], "2145-sub2830.service": [2830, 2145],
                          "pf-signage-418bad1c.service": [], "pf-floorplan-02e299e6.service": [],
                          "pf-check-f6049ff-1798856610.service": [], "backup-20261230.service": [],
                          "backup-2026-12-30.service": [], "pf-frames-light-4fc0cc6d-10348.scope": [],
                          "x-2145.scope": [], "tmux-spawn-377f66e9-6b50-4804-987a-c9993b453e97.scope": [],
                          "rtx-3090-test.service": [], "rtx3090.service": [], "om360.service": []}.items():
            self.assertEqual(sh.item_numbers(key), want, key)

    def test_owner_from_number(self):
        self.assertEqual(self.own("sub2830-pcseries.service"), "placeframe@m1")
        self.assertEqual(len(self.wl.call_args_list), 1)
        self.assertEqual(self.own("pf-reredact-2145-w0"), "placeframe-compute@m1")  # before the rule ^pf-
        self.assertEqual(self.own("om360-proof-2914.service"), "om@m1")  # blocked, the agent still exists

    def test_no_owner_from_number(self):
        for n in (2915, 2916, 2917, 1234):  # agent gone, open, a person, done or unknown
            self.assertIsNone(self.own(f"job-{n}.service"), n)
        self.assertEqual(self.own("pf-x-1234.service"), "placeframe@m1")  # the general rule

    def test_link_and_file_rule_first_and_no_read(self):
        links = {"sub2830-pcseries": {"by": "q@m1/sub-1", "task": 7}}
        self.assertEqual(self.own("sub2830-pcseries.service", links), "q@m1")
        rules = [("^sub28", "r@{host}"), *sh.DEFAULT_RULES]
        self.assertEqual(self.own("sub2830-pcseries.service", rules=rules), "r@m1")
        self.assertIsNone(self.own("gnome-shell.service"))
        self.wl.assert_not_called()

    def test_one_read_per_tick_and_worklog_down(self):
        wl = mock.Mock(return_value=(True, self.LIST))
        items = sh.ItemOwners(M, wl)
        self.assertEqual([bool(items(n)) for n in (2830, 2145, 1)], [True, True, False])
        self.assertEqual(wl.call_count, 1)
        self.assertIsNone(sh.ItemOwners(M, mock.Mock(side_effect=OSError("down")))(2830))

    def test_real_list_format(self):
        wl = MemWl()
        wl(["add", "one", "--as", "p@m1"])
        wl(["claim", "1", "--as", "p@m1/sub-1"])
        self.assertEqual(sh.ItemOwners(M, wl)(1), "p@m1/sub-1")
        wl(["block", "1", "wait", "--as", "p@m1/sub-1"])
        self.assertEqual(sh.ItemOwners(M, wl)(1), "p@m1/sub-1")
        wl(["done", "1", "ok", "--as", "p@m1/sub-1"])
        self.assertIsNone(sh.ItemOwners(M, wl)(1))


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

    def test_stop_goes_to_the_coordinator_when_tuned(self):
        st, cs = self.episode()
        st, acts = run(st, sh.HOLD_S + sh.ESCALATE_S, culprits=cs, tuned=True)
        self.assertEqual(self.blocks(acts), [])
        e = [a for a in acts if a["do"] == "escalate"]
        self.assertEqual([a["to"] for a in e], ["harness-2@m1"])
        for part in ("pf-a.service", "owner placeframe@m1, asked 2.0 h ago", "read 80 MB/s on sda", "IO pressure 60 %",
                     "`systemctl --user stop pf-a.service`"):
            self.assertIn(part, e[0]["text"])
        self.assertNotIn("Needs user OK", e[0]["text"])
        with mock.patch.object(sh, "mode", return_value="on"):
            self.assertTrue(any("escalated to harness-2@m1" in x for x in sh.status_lines(st, now=1)))
        st, acts = run(st, sh.HOLD_S + sh.ESCALATE_S + 600, culprits=cs, tuned=True)
        self.assertEqual(acts, [])  # once
        cs = [C("placeframe-minio-1", owner_text="container placeframe-minio-1 (MemoryMax 8G)")]
        st, _ = self.episode(cs=cs)
        st, acts = run(st, sh.HOLD_S + sh.ESCALATE_S, culprits=cs, tuned=True)
        self.assertIn("`docker stop placeframe-minio-1`", acts[-1]["text"])

    def test_no_known_owner(self):
        text = sh.escalation(C("x.service", owner=None), None, "s", 7200, ["p@m1"], M)
        self.assertIn("no known owner, not asked about this", text)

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
    """Work item 2798: a container that hangs is reported to its owner, else to the coordinator (3012)."""

    def tick(self, problem, held=(), ok=True):
        from harness import heavy, heavy_gov
        wl, seen = mock.Mock(return_value=(ok, "[]")), {"c1": {"since": 0, "told": True}}
        with mock.patch.object(heavy_gov, "check_containers", return_value=[problem] if problem else []), \
                mock.patch.object(heavy, "holders", return_value=list(held)), \
                mock.patch.object(sh, "write_log"), mock.patch.object(sh, "load_rules", return_value=[]), \
                mock.patch.object(sh, "me", return_value="harness-2@m1"):
            sh.containers_tick(seen, M, False, 0, wl)
        calls = [c.args[0] for c in wl.call_args_list if c.args[0][0] != "links"]
        self.senders = [c[c.index("--as") + 1] for c in calls]
        return [c[:2] for c in calls], seen["c1"]["told"]

    def test_owner_or_coordinator(self):
        p = {"cid": "c1", "name": "box", "unit": "heavy-gpu-1", "text": "x"}
        held = [{"unit": "heavy-gpu-1", "who": "placeframe@m1/sub-3"}]
        self.assertEqual(self.tick(p, held), ([["send", "placeframe@m1"]], True))
        self.assertEqual(self.tick(p), ([["send", "harness-2@m1"]], True))
        self.assertEqual(self.senders, ["harness@m1"])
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
                            {"do": "escalate", "to": "h@m1", "text": "t"}], M, False, 2.0, fake)
            argv = [c.args[0] for c in fake.call_args_list]
            self.assertEqual(argv[0][:2], ["send", "p@m1"])
            self.assertIn("--task", argv[0])
            self.assertEqual(argv[0][-2:], ["--as", "h@m1"])
            self.assertEqual((argv[1][:2], argv[1][-2:]), (["send", "h@m1"], ["--as", "harness@m1"]))
            events = [json.loads(x)["event"] for x in (Path(d) / "l.jsonl").read_text().splitlines()]
            self.assertEqual(events, ["send", "send", "escalate"])

    def test_coordinator_message_is_delivered(self):
        """The real delivery rule of the worklog service: the message to me() must reach the agent's session."""
        got = []

        async def deliver(to, by, text):
            got.append((to, by))

        svc = mock.Mock(hub_worker="", on_hub_message=None, deliver=deliver)
        svc.my_workers.return_value = {"h@m1"}
        with mock.patch.object(sh, "me", return_value="h@m1"):
            for by in ("h@m1", sh.sender("h@m1", M)):
                msg = worklog.Message(1, by, "h@m1", None, 0.0, "t")
                asyncio.run(worklog_service.WorklogService._side_effects(svc, {"op": "send"}, [msg]))
            self.assertEqual(sh.sender("p@m1", M), "h@m1")
        self.assertEqual(got, [("h@m1", "harness@m1")])  # the message from h@m1 to itself is dropped

    def test_status_lines(self):
        st, _ = Escalation().episode()
        with mock.patch.object(sh, "mode", return_value="on"):
            lines = sh.status_lines(st, now=sh.HOLD_S + 60)
        self.assertIn("OVER since", lines[0])
        self.assertTrue(any(x.startswith("  asked placeframe@m1 about io") for x in lines))
        with mock.patch.object(sh, "mode", return_value="on"):
            self.assertIn("calm", sh.status_lines({}, now=1)[0])


class SudoRequest(unittest.TestCase):
    """Work item 3012: the sudo request reaches the user when ITEM is done, with no duplicate."""

    def setUp(self):
        for name, value in (("me", mock.Mock(return_value="h@m1")), ("ITEM", 1)):
            p = mock.patch.object(sh, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.wl = MemWl()
        self.wl(["add", "loop", "--as", "h@m1/sub-1"])
        self.wl(["claim", "1", "--as", "h@m1"])
        self.tasks = self.wl.state.tasks

    def test_item_not_done(self):
        self.assertTrue(sh.sudo_request("Needs user OK: x", M, self.wl)[0])
        self.assertEqual((len(self.tasks), self.tasks[1].status), (1, "blocked"))

    def test_wl_block_opens_a_done_item_again(self):
        self.wl(["done", "1", "the result", "--as", "h@m1"])
        self.assertTrue(self.wl(["block", "1", "x", "--as", "h@m1"])[0])
        self.assertEqual((self.tasks[1].status, self.tasks[1].result), ("blocked", "x"))

    def test_item_done(self):
        self.wl(["done", "1", "the result", "--as", "h@m1"])
        for _ in range(2):
            self.assertTrue(sh.sudo_request("Needs user OK: x", M, self.wl)[0])
        self.assertEqual((self.tasks[1].status, self.tasks[1].result), ("done", "the result"))
        self.assertEqual((len(self.tasks), self.tasks[2].status, self.tasks[2].result),
                         (2, "blocked", "Needs user OK: x"))
        self.assertEqual(len(self.wl.cmds("block")), 1)
        self.wl(["release", "2", "--as", "h@m1"])  # not blocked any more: the same item is used again
        self.assertTrue(sh.sudo_request("Needs user OK: y", M, self.wl)[0])
        self.assertEqual((len(self.tasks), self.tasks[2].status), (2, "blocked"))

    def test_no_list_no_new_item(self):
        wl = mock.Mock(return_value=(False, "down"))
        self.assertFalse(sh.sudo_request("x", M, wl)[0])
        self.assertEqual(wl.call_count, 1)


if __name__ == "__main__":
    unittest.main()
