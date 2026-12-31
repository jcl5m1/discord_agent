"""Large agent scripts outside heavy (#2834): which process trees are candidates, the stop, the messages.

    .venv/bin/python -m unittest tests.test_rogue

The process tables are fake. The only real process that gets a signal is a child of the test itself.
"""

import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import health, rogue

APP = "/user.slice/user-1000.slice/user@1000.service/app.slice/"
SCOPE = APP + "agent-placeframe-72e56750.scope"
BOT_CG = APP + "discord-agent.service"
TOOL = "/bin/bash -c source /home/u/.claude/shell-snapshots/snapshot-bash-1.sh && eval 'x'"
VIEW = {"jobs": [], "holds": [], "labels": {}, "pids": set()}
UID = os.getuid()


def P(pid, ppid, comm, mib=5, cmd=None, cg=SCOPE, uid=UID, start=None):
    return rogue.Proc(pid, ppid, uid, comm, start or pid * 10, cg, mib, comm if cmd is None else cmd)


BASE = [P(1, 0, "systemd", cg="/init.scope", uid=0), P(50, 1, "systemd", cg=APP + "init.scope"),
        P(60, 50, "python", 300, "python -m harness.bot", BOT_CG),
        P(100, 60, "claude", 400, "/home/u/.local/bin/claude --resume abc"), P(110, 100, "bash", 4, TOOL)]
SCRIPT = P(200, 110, "python", 5500, ".venv/bin/python /home/u/sub2826/scripts/access3.py")


def find(*procs, limit=2048, view=VIEW, extra=frozenset(), pss=None):
    table = {p.pid: p for p in [*BASE, *procs]}
    return rogue.find(limit, view, extra, table, cmd=lambda pid: table[pid].cmd, pss=pss or (lambda pid: table[pid].mib))


def cands(*procs, **kw):
    return [s.root.pid for s in find(*procs, **kw) if not s.skip]


class CandidateTests(unittest.TestCase):
    def test_the_12_31_script_is_a_candidate(self):
        s, = find(SCRIPT)
        self.assertEqual((s.root.pid, s.size_mib, s.label, s.skip), (200, 5500, "placeframe", None))

    def test_a_small_script_is_not(self):
        self.assertEqual(find(P(200, 110, "python", 1900)), [])

    def test_a_detached_script_is_a_candidate(self):
        self.assertEqual(cands(P(200, 50, "python", 3000)), [200])
        self.assertEqual(cands(P(199, 50, "bash", 3, "bash run.sh"), P(200, 199, "python", 3000)), [200])

    def test_a_tree_counts_as_one_and_shared_pages_once(self):
        pool = [P(200, 110, "timeout", 1), P(201, 200, "python", 900), *(P(n, 201, "python", 900) for n in (202, 203))]
        s, = find(*pool)
        self.assertEqual(([p.pid for p in s.tree], s.size_mib, s.skip), ([200, 201, 202, 203], 2701, None))
        self.assertEqual(find(*pool, pss=lambda pid: 300), [])  # 2.7 GB is mostly the same pages

    def test_the_cli_its_ancestors_and_shells_are_never_candidates(self):
        big = [P(100, 60, "claude", 9000, "claude --resume abc"), P(110, 100, "bash", 9000, TOOL),
               P(60, 50, "python", 9000, "python -m harness.bot", BOT_CG)]
        self.assertEqual(find(*big), [])
        for comm, cmd in (("kimi", "python /x/kimi"), ("MainThread", "node /x/codex"), ("python", "python /x/bin/kimi")):
            self.assertEqual(cands(P(100, 60, comm, 9000, cmd)), [], cmd)
        # A program that holds a nested CLI, also below a shell.
        self.assertEqual(cands(P(200, 110, "python", 5000), P(201, 200, "bash", 1), P(202, 201, "claude", 300)), [])

    def test_a_nested_cli_can_own_a_script(self):
        self.assertEqual(cands(P(120, 110, "claude", 300), P(121, 120, "bash", 4, TOOL), P(200, 121, "python", 3000)), [200])

    def test_protected_programs(self):
        for comm, cmd in (("node", "node server.js"), ("node-MainThread", "vitest"), ("chrome", "/opt/chrome --headless"),
                          ("postgres", "postgres -D x"), ("docker", "docker run x"), ("tmux: server", "tmux new"),
                          ("sshd", "sshd: u"), ("ttyd", "ttyd bash"), ("qdrant", "/x/redis-server *:1"),
                          ("python", "python -m harness.uptime"), ("python", "python -m harness.dashboard_server"),
                          ("python", "python /r/bin/heavy --mem 4G -- python x.py"), ("python", "python -m my_mcp_server"),
                          ("python", "")):
            self.assertEqual(cands(P(200, 110, comm, 5000, cmd)), [], (comm, cmd))
            self.assertEqual(cands(P(200, 50, comm, 5000, cmd)), [], (comm, cmd))  # detached
            self.assertEqual(cands(P(200, 110, "python", 5000), P(201, 200, comm, 10, cmd)), [], (comm, cmd))  # a child

    def test_a_direct_child_of_the_cli_is_unclear(self):
        self.assertEqual(cands(P(200, 100, "python", 5000, "python server.py")), [])
        self.assertEqual(cands(P(199, 100, "sh", 1, "sh -c server"), P(200, 199, "python", 5000)), [])

    def test_an_unclear_parent(self):
        self.assertEqual(cands(P(200, 60, "python", 5000)), [])  # started by the bot
        self.assertEqual(cands(P(200, 9999, "python", 5000)), [])  # the parent is not in the table

    def test_other_cgroups_and_users(self):
        for cg in (APP + "heavy-ml-cpu-7.scope", APP + "pf-x.service", "/system.slice/docker-" + "a" * 64 + ".scope",
                   APP + "tmux-spawn-1.scope", APP + "app-com.google.Chrome-1.scope", BOT_CG,
                   "/user.slice/user-1000.slice/session-3.scope"):
            self.assertEqual(find(P(200, 110, "python", 5000, cg=cg)), [], cg)
            self.assertEqual(cands(SCRIPT, P(201, 200, "python", 5000, cg=cg)), [], cg)  # a child in another unit
        self.assertEqual(cands(P(200, 110, "python", 5000, uid=UID + 1)), [])
        self.assertEqual(cands(SCRIPT, P(201, 200, "python", uid=0)), [])

    def test_holds_slot_holders_and_the_bot(self):
        self.assertEqual(cands(SCRIPT, view={**VIEW, "pids": {200}}), [])
        self.assertEqual(cands(SCRIPT, P(201, 200, "python"), view={**VIEW, "pids": {201}}), [])
        self.assertEqual(cands(SCRIPT, view={**VIEW, "holds": [{"cgroup": SCOPE.strip("/")}]}), [])
        self.assertEqual(cands(SCRIPT, extra={200}), [])


class SignalTests(unittest.TestCase):
    def child(self):
        c = subprocess.Popen([sys.executable, "-c", "import time; print(1, flush=True); time.sleep(60)"], stdout=subprocess.PIPE)
        self.addCleanup(c.stdout.close)
        self.addCleanup(c.wait)
        self.addCleanup(c.kill)
        c.stdout.readline()
        return c

    def test_only_the_same_process_gets_the_signal(self):
        c = self.child()
        p = rogue.read_proc(c.pid)
        self.assertEqual((p.ppid, p.uid), (os.getpid(), UID))
        with mock.patch.object(rogue.signal, "pidfd_send_signal") as sig:
            for other in ({"start": p.start - 1}, {"cg": "/x"}, {"uid": UID + 1}):  # the pid is another process now
                self.assertEqual(rogue.send(rogue.Proc(**{**p.__dict__, **other}), signal.SIGTERM), "gone")
            sig.assert_not_called()
        self.assertIsNone(c.poll())
        self.assertEqual(rogue.send(p, signal.SIGTERM), "ok")
        self.assertEqual(c.wait(10), -signal.SIGTERM)
        self.assertEqual(rogue.send(p, signal.SIGTERM), "gone")

    def test_a_process_that_became_a_cli_gets_no_signal(self):
        p = P(200, 110, "python")
        with mock.patch.object(rogue, "read_proc", return_value=P(200, 110, "claude")):
            self.assertFalse(rogue.same(p))


class ActorTests(unittest.TestCase):
    JOB = {"unit": "heavy-gpu-short-1", "prio": "normal", "cls": "gpu-short", "who": "w@m", "name": "j", "size_mib": 2900, "job": {}}

    def setUp(self):
        self.events, self.sent, self.told = [], [], []
        self.result = "ok"
        self.scripts = [rogue.Script(SCRIPT, [SCRIPT, P(201, 200, "python")], 5500, "placeframe")]
        self.actor = health.Actor(lambda ev, **kw: self.events.append((ev, kw)), alert=mock.Mock(), sleep=lambda s: None)
        self.actor.view = lambda: {**VIEW, "jobs": [self.JOB]}
        self.actor.need = lambda: 313

        class Now:  # a thread that runs at once
            def __init__(self, target, args=(), **kw):
                self.run = lambda: target(*args)

            def start(self):
                self.run()

        def send(p, sig):
            self.sent.append((p.pid, sig))
            return self.result

        self.stop_jobs = mock.Mock()
        self.actor.stop_jobs = self.stop_jobs
        for p in (mock.patch.object(rogue, "find", side_effect=lambda *a, **k: list(self.scripts)),
                  mock.patch.object(rogue, "send", side_effect=send), mock.patch.object(rogue, "same", return_value=True),
                  mock.patch.object(rogue, "tell", side_effect=lambda s, stopped: self.told.append((s.root.pid, stopped)) or True),
                  mock.patch.object(health.threading, "Thread", Now), mock.patch.object(health.os, "kill")):
            p.start()
            self.addCleanup(p.stop)

    def test_the_script_stops_and_no_heavy_job(self):
        line = self.actor.act([])
        self.assertTrue(line.startswith("stop script pid 200 (5500 MiB)"), line)
        self.assertEqual(self.sent, [(200, signal.SIGTERM), (201, signal.SIGTERM)])
        self.assertEqual(self.told, [(200, True)])
        self.assertEqual(self.events[-1][1]["owner"], "agent placeframe")
        self.assertIsNone(self.actor.act([]))  # the script gets KILL_AFTER seconds
        self.stop_jobs.assert_not_called()

    def test_sigkill_after_kill_after_also_when_the_ram_is_ok(self):
        self.actor.act([])
        self.actor.scripts = {pid: (p, t - 16) for pid, (p, t) in self.actor.scripts.items()}
        self.actor.need = lambda: 0
        self.assertIn("kill pid 200", self.actor.act([]))
        self.assertEqual(self.sent[2:], [(200, signal.SIGKILL), (201, signal.SIGKILL)])
        self.assertEqual(self.actor.scripts, {})

    def test_an_ended_script_or_an_old_stop_gets_no_sigkill(self):
        self.actor.act([])
        self.actor.scripts = {pid: (p, t - 500) for pid, (p, t) in self.actor.scripts.items()}
        self.actor.act([])
        self.actor.scripts = {200: (SCRIPT, 0.0)}
        with mock.patch.object(rogue, "same", return_value=False):
            self.actor.act([])
        self.assertNotIn(signal.SIGKILL, [s for _, s in self.sent])

    def test_a_heavy_job_is_next_when_the_script_is_not_enough(self):
        self.actor.act([])
        self.actor.scripts.clear()
        self.actor.last_action = 0
        self.assertIn("heavy stop heavy-gpu-short-1", self.actor.act([]))  # the same script is not tried twice
        self.assertEqual(len(self.told), 1)

    def test_only_as_many_scripts_as_needed(self):
        self.scripts.append(rogue.Script(P(300, 110, "python", 3000), [P(300, 110, "python", 3000)], 3000, "a"))
        self.actor.act([])
        self.assertNotIn(300, [pid for pid, _ in self.sent])
        self.actor.scripts.clear()
        self.actor.scripts_tried.clear()
        self.actor.last_action, self.actor.need = 0, lambda: 7000
        self.actor.act([])
        self.assertIn(300, [pid for pid, _ in self.sent])

    def assert_old_order(self):
        self.assertIn("heavy stop heavy-gpu-short-1", self.actor.act([]))
        self.assertEqual(self.told, [])

    def test_a_skipped_script_keeps_the_old_order(self):
        self.scripts[0].skip = "maybe an MCP server"
        self.assert_old_order()
        self.assertEqual(self.sent, [])

    def test_a_refused_signal_keeps_the_old_order(self):
        self.result = "Operation not permitted"
        self.assert_old_order()

    def test_unknown_slot_holders_keep_the_old_order(self):
        self.actor.view = lambda: {"jobs": [self.JOB], "holds": [], "labels": {}}
        self.assert_old_order()
        self.assertEqual(self.sent, [])

    def test_the_off_switch(self):
        with mock.patch.object(health.config, "HEALTH_SCRIPT_FIRST", False):
            self.assert_old_order()
            self.actor.warn_scripts()
        self.assertEqual((self.sent, self.told), ([], []))

    def test_no_stop_when_the_ram_is_ok_or_for_a_disk_stall(self):
        self.actor.act([], cause="io")
        self.actor.need = lambda: 0
        self.actor.act([])
        self.assertEqual(self.sent, [])

    def test_one_warning_per_process(self):
        for t in (100, 105, 120, 5000):
            self.actor.warn_scripts(now=t)
        self.assertEqual(self.told, [(200, False)])
        self.assertEqual(self.sent, [])  # a warning is no signal
        again = P(200, 110, "python", 5500, start=77)  # a new process with the same pid
        self.scripts = [rogue.Script(again, [again], 5500, "placeframe")]
        self.actor.warn_scripts(now=6000)
        self.assertEqual(len(self.told), 2)

    def test_a_failed_message_is_tried_3_times(self):
        with mock.patch.object(rogue, "tell", return_value=False) as tell:
            self.actor.warn_scripts(now=100)
        self.assertEqual(tell.call_count, 3)


class MessageTests(unittest.TestCase):
    def test_worker_from_the_scope_label(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as d, mock.patch.object(rogue.config, "DATA_DIR", Path(d)):
            self.assertEqual(rogue.worker("harness_2", "m"), "harness-2@m")  # no instances.json
            Path(d, "instances.json").write_text('{"1": {"name": "harness 2"}, "2": {"name": "my_app"}}')
            self.assertEqual(rogue.worker("harness_2", "m"), "harness-2@m")
            self.assertEqual(rogue.worker("my_app", "m"), "my_app@m")

    def test_the_text_and_the_send(self):
        root = P(200, 110, "python", 5500, "python access3.py --api-key abc123")
        s = rogue.Script(root, [root], 5500, "placeframe")
        with mock.patch("harness.agentmail_bridge.send_worklog", return_value=(True, "")) as send, \
                mock.patch("harness.selfheal.host", return_value="m"):
            self.assertTrue(rogue.tell(s, True))
            self.assertTrue(rogue.tell(s, False))
        (to, stop), (_, warn) = (c.args for c in send.call_args_list)
        self.assertEqual((to, send.call_args.kwargs["as_"]), ("placeframe@m", "harness@m"))
        for text in (stop, warn):
            for part in ("pid 200", "5.4 GB", "python access3.py", "heavy --class ml-cpu --mem 7G --resumable -- <command>"):
                self.assertIn(part, text)
            self.assertNotIn("abc123", text)
        self.assertIn("stopped your script", stop)
        self.assertNotIn("stopped your script", warn)


if __name__ == "__main__":
    unittest.main()
