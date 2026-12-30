"""`/update all`: worklog events, each machine's part, and the report.

    .venv/bin/python -m unittest tests.test_update_all
"""

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from harness import bot, config, update_queue
from harness.worklog import Worklog, summary

EPOCH_MS = 1420070400000


def eid(offset=0):
    return (int(time.time() * 1000) - EPOCH_MS + offset) << 22


class WorklogOpTests(unittest.TestCase):
    def test_update_and_results(self):
        st = Worklog()
        req = eid()
        ok, text = st.apply(req, {"op": "update", "by": "human:me", "force": True, "machine": "m1",
                                  "channel": 7})
        self.assertTrue(ok)
        self.assertIn("(force)", text)
        ok, _ = st.apply(eid(1), {"op": "updated", "by": "harness@m2", "req": req, "machine": "m2",
                                  "ok": True, "text": "pulled; restarting", "old": "a", "new": "b"})
        self.assertTrue(ok)
        self.assertEqual(st.updates[req]["results"]["m2"]["new"], "b")
        self.assertEqual((st.updates[req]["channel"], st.updates[req]["force"]), (7, True))
        self.assertFalse(st.apply(eid(2), {"op": "updated", "by": "harness@m2", "req": 1,
                                           "machine": "m2"})[0])
        self.assertFalse(st.apply(eid(3), {"op": "updated", "by": "harness@m2", "req": "x"})[0])

    def test_summary_lines(self):
        self.assertIn("asks every harness to update", summary({"op": "update", "by": "human:me"}))
        self.assertTrue(summary({"op": "updated", "ok": False, "machine": "m2", "text": "x"}).startswith("❌ m2"))


class FakeWorklog:
    def __init__(self, machine="m1", machines=("m1", "m2")):
        self.machine = machine
        self.machines = set(machines)
        self.state = Worklog()
        self.reports = []

    def bot_machines(self):
        return self.machines

    async def report_update(self, req, ok, text, old="", new=""):
        self.reports.append((req, ok, text, old, new))
        self.state.updates[req]["results"][self.machine] = {"ok": ok, "text": text, "old": old,
                                                            "new": new, "at": 0}


class WorklogUpdateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.channel = NS(sent=[])

        async def send(text):
            self.channel.sent.append(text)

        self.channel.send = send
        self.wl = FakeWorklog()
        self.restarts = []
        self.drains = []
        self.steps = mock.AsyncMock(return_value=("restart", ["⬇️", "🔄 restarting…"], "aaa", "bbb"))
        self.patches = [
            mock.patch.object(bot, "worklog", self.wl),
            mock.patch.object(bot, "UPDATE_HANDLED", Path(tmp.name) / "handled.json"),
            mock.patch.object(bot, "UPDATE_MARKER", Path(tmp.name) / "marker.json"),
            mock.patch.object(bot, "UPDATE_WAIT", 0.3),
            mock.patch.object(bot, "_update_steps", self.steps),
            mock.patch.object(bot, "_restart_harness", lambda: self.restarts.append(1)),
            mock.patch.object(bot, "_busy_turns", lambda: []),
            mock.patch.object(update_queue, "PATH", Path(tmp.name) / "queue.json"),
            mock.patch.object(bot, "_upstream_ahead", mock.AsyncMock(return_value=2)),
            mock.patch.object(bot, "_start_drain", lambda: self.drains.append(1)),
            mock.patch.object(bot.client, "get_channel", lambda cid: self.channel if cid == 7 else None),
            mock.patch.object(bot.asyncio, "sleep", self.fast_sleep),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    _real_sleep = asyncio.sleep

    async def fast_sleep(self, delay):
        await WorklogUpdateTests._real_sleep(min(delay, 0.01))

    def request(self, machine="m2", force=False, req=11):
        self.wl.state.updates[req] = {"by": "human:me", "at": 0, "force": force, "machine": machine,
                                      "channel": 7, "results": {}}
        return req, self.wl.state.updates[req]

    async def test_other_machine_pulls_reports_and_restarts_once(self):
        req, request = self.request(machine="m2")
        await bot._worklog_update(req, request)
        await bot._worklog_update(req, request)  # replayed after the restart: not run again
        self.assertEqual(self.wl.reports, [(req, True, "pulled; restarting", "aaa", "bbb")])
        self.assertEqual(self.restarts, [1])
        self.assertEqual(self.channel.sent, [])  # only the asking machine posts the report
        self.assertFalse(bot.UPDATE_MARKER.exists())

    async def test_busy_machine_queues_the_update_without_force(self):
        req, request = self.request()
        with mock.patch.object(bot, "_busy_turns", lambda: ["harness 2 (subagents)"]):
            await bot._worklog_update(req, request)
        self.assertTrue(self.wl.reports[0][1])
        self.assertIn("queued", self.wl.reports[0][2])
        self.assertIn("harness 2 (subagents)", self.wl.reports[0][2])
        self.steps.assert_not_called()
        self.assertEqual(self.restarts, [])
        self.assertEqual(self.drains, [1])
        rec = update_queue.draining()
        self.assertEqual(rec["reqs"][str(req)], {"asker": False, "channel": 7})

    async def test_busy_machine_with_nothing_to_pull_does_not_queue(self):
        req, request = self.request()
        self.steps.return_value = ("current", ["✅ already up to date"], "aaa", "aaa")
        with mock.patch.object(bot, "_busy_turns", lambda: ["harness 2"]), \
                mock.patch.object(bot, "_upstream_ahead", mock.AsyncMock(return_value=0)):
            await bot._worklog_update(req, request)
        self.assertIsNone(update_queue.load())
        self.assertEqual(self.wl.reports[0][1:3], (True, "already up to date"))
        self.assertEqual(self.restarts, [])

    async def test_busy_machine_running_older_code_than_its_checkout_queues(self):
        """#560: an agent committed here and pushed: `git pull` brings nothing, but this process
        still runs the old commit, so the update is due."""
        req, request = self.request()
        with mock.patch.object(bot, "_busy_turns", lambda: ["harness 2"]), \
                mock.patch.object(bot, "_upstream_ahead", mock.AsyncMock(return_value=0)), \
                mock.patch.object(bot, "_running_stale", mock.AsyncMock(return_value=True)):
            await bot._worklog_update(req, request)
        self.assertEqual(update_queue.draining()["reqs"][str(req)], {"asker": False, "channel": 7})
        self.steps.assert_not_called()

    async def test_force_updates_a_busy_machine(self):
        req, request = self.request(force=True)
        with mock.patch.object(bot, "_busy_turns", lambda: ["harness 2"]):
            await bot._worklog_update(req, request)
        self.steps.assert_awaited_once_with(True)
        self.assertEqual(self.restarts, [1])

    async def test_asking_machine_updates_last_and_posts_the_report(self):
        req, request = self.request(machine="m1")

        async def other_reports():
            await WorklogUpdateTests._real_sleep(0.05)
            self.wl.state.updates[req]["results"]["m2"] = {
                "ok": True, "text": "already up to date", "old": "bbb", "new": "bbb", "at": 0}

        asyncio.get_running_loop().create_task(other_reports())
        await bot._worklog_update(req, request)
        self.assertEqual(self.restarts, [1])
        report = self.channel.sent[0]
        self.assertIn("**m1** `aaa` → `bbb` pulled; restarting", report)
        self.assertIn("**m2** already up to date", report)
        self.assertNotIn("no answer", report)
        marker = json.loads(bot.UPDATE_MARKER.read_text())
        self.assertEqual((marker["req"], marker["channel_id"], marker["old"]), (req, 7, "aaa"))

    async def test_report_lists_machines_with_no_answer_and_errors(self):
        req, request = self.request(machine="m1")
        self.wl.machines = {"m1", "m2", "m3"}
        self.steps.return_value = ("error", ["⬇️", "❌ `git pull` failed, not restarting:\n```\nconflict\n```"],
                                   "aaa", "aaa")
        await bot._worklog_update(req, request)
        self.assertEqual(self.restarts, [])
        self.assertEqual(self.wl.reports[0][:3], (req, False, "`git pull` failed, not restarting:"))
        self.assertIn("⏳ no answer yet: m2, m3", self.channel.sent[0])


class UpdateStepsTests(unittest.IsolatedAsyncioTestCase):
    async def steps(self, running, heads):
        """_update_steps with git mocked: `heads` are the short HEADs before and after the pull."""
        calls = []

        async def run_cmd(*args, timeout=300):
            calls.append(args)
            if args[:3] == ("git", "rev-parse", "--short"):
                return 0, heads.pop(0) if args[3] == "HEAD" else "run1234"
            if args == ("git", "rev-parse", "HEAD"):
                return 0, "full-new"
            return 0, ""

        with mock.patch.object(bot, "_run_cmd", run_cmd), mock.patch.object(bot, "_RUNNING_HEAD", running), \
                mock.patch.object(bot.os, "name", "nt"):
            return await bot._update_steps(False), calls

    async def test_checkout_newer_than_the_running_code_restarts(self):
        (outcome, lines, old, new), calls = await self.steps("full-old", ["new5678", "new5678"])
        self.assertEqual((outcome, old, new), ("restart", "run1234", "new5678"))
        self.assertIn(("git", "log", "--format=• %h %s", "run1234..new5678"), calls)

    async def test_running_the_checkout_and_nothing_to_pull_is_current(self):
        (outcome, _, old, new), _ = await self.steps("full-new", ["new5678", "new5678"])
        self.assertEqual((outcome, old, new), ("current", "new5678", "new5678"))


class WindowsRestartTests(unittest.TestCase):
    def test_restart_command_runs_the_installer_outside_the_process_tree(self):
        cmd = bot._windows_restart_cmd()
        # One string: a list would make list2cmdline write '""' as \\"\\", and `start` then
        # takes that as the program, so the script never runs and cmd.exe hangs (#489).
        self.assertIsInstance(cmd, str)
        self.assertTrue(cmd.startswith('cmd.exe /c start "" /b powershell.exe '), cmd)
        self.assertNotIn('\\"', cmd)
        self.assertTrue(cmd.endswith(f'{bot.subprocess.list2cmdline([str(config.BASE_DIR / "install-windows-tasks.ps1")])} -Start'), cmd)

    def restart(self, os_name, unit=None, script=True):
        """Run _restart_harness with the platform mocked; return the mocks."""
        m = NS(popen=mock.MagicMock(), run=mock.MagicMock(), execve=mock.MagicMock(), timer=mock.MagicMock())
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            if script:
                (base / "install-windows-tasks.ps1").write_text("")
            with mock.patch.object(bot.service, "current_unit", return_value=unit), \
                    mock.patch.object(bot.os, "name", os_name), \
                    mock.patch.object(bot.config, "BASE_DIR", base), \
                    mock.patch.object(bot, "RESTART_LOG", base / "logs" / "restart.log"), \
                    mock.patch.object(bot.subprocess, "Popen", m.popen), \
                    mock.patch.object(bot.subprocess, "run", m.run), \
                    mock.patch.object(bot.os, "execve", m.execve), \
                    mock.patch.object(bot.os, "chdir"), \
                    mock.patch.object(bot.logfile, "_git_head", return_value="abc1234 msg"), \
                    mock.patch.object(bot.threading, "Timer", m.timer), \
                    self.assertLogs("discord_agent", "WARNING") as logs:
                bot._restart_harness()
            m.logs = logs.output
            m.restart_log = (base / "logs" / "restart.log").read_text() if script and os_name == "nt" else ""
        return m

    def test_windows_restarts_through_the_scheduled_task_not_exec(self):
        m = self.restart("nt")
        m.execve.assert_not_called()
        m.popen.assert_called_once()
        args, kwargs = m.popen.call_args
        self.assertTrue(args[0].startswith('cmd.exe /c start "" /b powershell.exe'))
        self.assertIs(kwargs["stdin"], bot.subprocess.DEVNULL)
        self.assertIn("restart requested by pid", m.restart_log)
        self.assertIn("windows scheduled task", m.logs[0])
        self.assertIn("abc1234", m.logs[0])
        m.timer.assert_called_once()
        self.assertEqual(m.timer.call_args.args[0], bot.RESTART_CHECK_S)

    def test_systemd_restarts_the_unit(self):
        m = self.restart("posix", unit="discord-agent.service")
        m.execve.assert_not_called()
        self.assertEqual(m.popen.call_args.args[0][-1], "discord-agent.service")
        m.timer.assert_called_once()

    def test_other_platforms_exec(self):
        m = self.restart("posix", script=False)
        m.popen.assert_not_called()
        m.execve.assert_called_once()
        self.assertIn("(exec)", m.logs[0])

    def test_failed_restart_logs_an_error(self):
        m = self.restart("nt")
        check = m.timer.call_args.args[1]
        with self.assertLogs("discord_agent", "ERROR") as logs:
            check()
        self.assertIn("did not replace pid", logs.output[0])


if __name__ == "__main__":
    unittest.main()
