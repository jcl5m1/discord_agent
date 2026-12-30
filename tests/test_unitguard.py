"""The harness guard hook: agents can't freeze, stop or kill the harness's own units (placeframe #1069).

    .venv/bin/python -m unittest tests.test_unitguard
"""

import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from harness import unitguard
from harness.providers import claude

UNITS = ["discord-agent.service", "discord-agent-watchdog.service", "discord-agent-uptime.service",
         "worklog-dashboard-preview.service"]
BOT_PID = 514315
PIDS = {BOT_PID: "discord-agent.service", 514316: "discord-agent-watchdog.service"}


COMMS = {BOT_PID: "python", 514316: "python"}  # the harness units run as `python` (comm of their main process)


def check(cmd):
    # The fake pids are not in /proc: give their comm, so `killall <name>` is checked as on the host (#1246).
    with mock.patch.object(unitguard, "_comm", side_effect=lambda pid: COMMS.get(pid, "")):
        return unitguard.check(cmd, UNITS, PIDS)


class RefuseTests(unittest.TestCase):
    def test_refused(self):
        for cmd in [
            # The incident of 2026-12-08.
            "systemctl --user freeze $(systemctl --user status 1694781 | head -1 | awk '{print $2}')",
            "systemctl --user freeze discord-agent.service",
            "systemctl --user stop discord-agent",
            "systemctl --user kill -s STOP discord-agent.service",
            "systemctl --user kill --signal=SIGSTOP discord-agent.service",
            "systemctl --user restart discord-agent.service",
            "systemctl --user stop discord-agent-watchdog.service",
            "systemctl --user disable --now discord-agent-uptime.service",
            "systemctl --user mask discord-agent.service",
            "systemctl --user stop 'discord*'",
            "systemctl --user stop app.slice",
            "sudo systemctl stop user@1000.service",
            "systemctl --user exit",
            "systemctl --user stop $UNIT",
            "systemctl --user freeze `systemctl --user status 123 | head -1`",
            "echo discord-agent.service | xargs systemctl --user freeze",
            "bash -c 'systemctl --user stop discord-agent'",
            "ssh gx10 'systemctl --user stop discord-agent.service'",
            "cd /x && timeout 30 /usr/bin/systemctl --user freeze discord-agent.service",
            "for u in a b; do systemctl --user stop discord-agent; done",
            "echo 1 > /sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/"
            "discord-agent.service/cgroup.freeze",
            "echo 1 | tee /sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/"
            "discord-agent.service/cgroup.kill",
            f"kill -STOP {BOT_PID}", f"kill -9 {BOT_PID}", f"kill {BOT_PID}", f"kill -s TERM {BOT_PID}",
            f"kill -- -{BOT_PID}", "kill -9 -1",
            "kill $(systemctl --user show -p MainPID --value discord-agent)",
            "killall python", "loginctl terminate-user jcl5m1",
        ]:
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(check(cmd))

    def test_allowed(self):
        for cmd in [
            "systemctl --user status discord-agent.service",
            "systemctl --user show -p FreezerState --value discord-agent.service",
            "systemctl --user restart discord-agent-watchdog.service",  # how the aux units are deployed
            "systemctl --user stop heavy-gpu-123.scope",
            "systemctl --user freeze build-job.service",
            "systemctl --user thaw discord-agent.service",
            "journalctl --user -u discord-agent.service -n 50",
            "git commit -m 'guard: refuse systemctl --user freeze discord-agent.service'",
            "wl note 1069 \"refuses kill -9 -1 and systemctl --user stop discord-agent\"",
            "kill 1234", "kill -STOP 1234", "kill -TERM -- -1234", "kill %1", "killall ffmpeg",
            "ls; echo done",
        ]:
            with self.subTest(cmd=cmd):
                self.assertIsNone(check(cmd))

    def test_pkill_asks_pgrep(self):
        out = mock.Mock(stdout=f"{BOT_PID}\n")
        with mock.patch.object(unitguard.subprocess, "run", return_value=out) as run:
            self.assertIsNotNone(check("pkill -9 -f 'harness.bot'"))
        self.assertEqual(run.call_args[0][0], ["pgrep", "-f", "harness.bot"])
        with mock.patch.object(unitguard.subprocess, "run", return_value=mock.Mock(stdout="4242\n")):
            self.assertIsNone(check("pkill -f build_job.py"))

    def test_restart_refused_only_for_bot(self):
        self.assertIn("restart", check("systemctl --user try-restart discord-agent"))
        self.assertIsNone(check("systemctl --user restart worklog-dashboard-preview.service"))


class HookTests(unittest.TestCase):
    def run_hook(self, command, tool="Bash"):
        event = json.dumps({"tool_name": tool, "tool_input": {"command": command}})
        return subprocess.run([sys.executable, "-I", str(Path(unitguard.__file__)), "--units", ",".join(UNITS)],
                              input=event, capture_output=True, text=True, timeout=30)

    def test_refuses_with_exit_2_and_alternatives(self):
        r = self.run_hook("systemctl --user freeze discord-agent.service")
        self.assertEqual(r.returncode, 2)
        self.assertIn("heavy", r.stderr)
        self.assertIn("/restart", r.stderr)

    def test_allows(self):
        self.assertEqual(self.run_hook("ls").returncode, 0)
        self.assertEqual(self.run_hook("systemctl --user stop discord-agent", tool="Read").returncode, 0)

    def test_bad_input_allows(self):
        r = subprocess.run([sys.executable, "-I", str(Path(unitguard.__file__))], input="not json",
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0)

    def test_main_errors_allow(self):
        with mock.patch.object(unitguard, "check", side_effect=RuntimeError), \
                mock.patch.object(sys, "stdin", io.StringIO('{"tool_name": "Bash", "tool_input": {"command": "x"}}')):
            self.assertEqual(unitguard.main(["--units", "a.service"]), 0)


class ProviderTests(unittest.TestCase):
    def test_claude_sessions_get_the_hook(self):
        with mock.patch.object(claude.sys, "platform", "linux"), mock.patch.object(claude.config, "UNIT_GUARD", True):
            cmd = claude.ClaudeProvider()._build_cmd(None, None)
        settings = json.loads(cmd[cmd.index("--settings") + 1])
        hook = settings["hooks"]["PreToolUse"][0]
        self.assertEqual(hook["matcher"], "Bash")
        self.assertIn("unitguard.py", hook["hooks"][0]["command"])
        self.assertIn("discord-agent.service,", hook["hooks"][0]["command"])

    def test_off(self):
        with mock.patch.object(claude.config, "UNIT_GUARD", False), \
                mock.patch.object(claude.config, "RAW_GUARD", False):
            self.assertNotIn("--settings", claude.ClaudeProvider()._build_cmd(None, None))
        with mock.patch.object(claude.sys, "platform", "win32"):
            self.assertIsNone(claude.guard_settings())


if __name__ == "__main__":
    unittest.main()
