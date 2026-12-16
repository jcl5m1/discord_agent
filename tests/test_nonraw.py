"""#1431: non-raw AI providers (kimi, muse) run as their own OS user, through sudo and the launcher.

The flag (NONRAW_USER) off: nothing changes. On: the CLI runs only through the launcher; when the user or the
launcher is not ready, the turn fails and nothing starts as the harness user. The launcher itself refuses to
start a CLI when its user can read a forbidden path.
"""

import asyncio
import importlib.machinery
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from harness import config, nonraw
from harness.providers import base, kimi, muse

ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = ROOT / "tools" / "nonraw" / "pfnonraw-launch"
SETUP = ROOT / "tools" / "nonraw" / "setup_nonraw_user.sh"


def load_launcher():
    loader = importlib.machinery.SourceFileLoader("pfnonraw_launch", str(LAUNCHER))
    spec = importlib.util.spec_from_loader("pfnonraw_launch", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class FakeProc:
    def __init__(self):
        self.pid = 4242
        self.returncode = None
        self.stdin = mock.MagicMock()
        self.stdin.drain = mock.AsyncMock()


class FlagTests(unittest.TestCase):
    def setUp(self):
        nonraw._ready = None
        self.addCleanup(setattr, nonraw, "_ready", None)

    def test_off_by_default_changes_nothing(self):
        with mock.patch.object(config, "NONRAW_USER", ""):
            self.assertFalse(nonraw.applies("kimi"))
            self.assertFalse(nonraw.applies("muse"))
            with mock.patch.object(base, "resolve_bin", lambda n: f"/bin/{n}"):
                self.assertEqual(base.cli_path("kimi"), "/bin/kimi")
                self.assertEqual(base.cli_cmd("muse", "usage"), ["/bin/muse", "usage"])

    def test_on_applies_to_nonraw_providers_only(self):
        with mock.patch.object(config, "NONRAW_USER", "pfnonraw"), \
                mock.patch.object(config, "NONRAW_PROVIDERS", ("kimi", "muse")):
            self.assertTrue(nonraw.applies("kimi"))
            self.assertTrue(nonraw.applies("muse"))
            self.assertFalse(nonraw.applies("claude"))
            self.assertEqual(base.cli_path("kimi"), "kimi")  # the launcher picks the user's own copy

    def test_missing_user_refuses_and_logs(self):
        with mock.patch.object(config, "NONRAW_USER", "pfnonraw-does-not-exist"), \
                self.assertLogs("discord_agent.nonraw", "WARNING") as logs:
            ok, why = nonraw.check()
            self.assertFalse(ok)
            self.assertIn("does not exist", why)
            with self.assertRaises(nonraw.NonrawRefused):
                nonraw.require("kimi")
            with self.assertRaises(nonraw.NonrawRefused):
                base.cli_cmd("kimi", "provider", "list")
        self.assertTrue(any("refused" in line for line in logs.output))

    def test_launcher_not_root_owned_refuses(self):
        with tempfile.NamedTemporaryFile() as f, \
                mock.patch.object(config, "NONRAW_USER", os.environ.get("USER") or "root"), \
                mock.patch.object(config, "NONRAW_LAUNCHER", f.name), \
                mock.patch.object(nonraw.pwd, "getpwnam", lambda n: NS()):
            ok, why = nonraw.check()
        self.assertFalse(ok)
        self.assertIn("not owned by root", why)

    def test_command_shape(self):
        with mock.patch.object(config, "NONRAW_USER", "pfnonraw"), \
                mock.patch.object(config, "NONRAW_LAUNCHER", "/usr/local/libexec/pfnonraw-launch"):
            cmd = nonraw.command("kimi", ["-p", "hi $HOME"], "/w", "rabc", stdin_json=True)
            self.assertEqual(cmd, ["sudo", "-n", "-u", "pfnonraw", "/usr/local/libexec/pfnonraw-launch", "run",
                                   "--cwd", "/w", "--run", "rabc", "--stdin-json", "--", "kimi"])
            self.assertEqual(nonraw.command("muse", ["usage"])[-4:], ["-", "--", "muse", "usage"])

    def test_payload_keeps_only_allowed_keys_and_never_the_main_token(self):
        def decode(b):
            head, body = b.split(b"\n", 1)
            self.assertEqual(int(head), len(body))
            return json.loads(body)

        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "DATA_DIR", Path(d)):
            (Path(d) / "worklog_token").write_text("MAIN\n")
            env = {"HARNESS_AGENT": "a", "WORKLOG_TOKEN": "MAIN", "DISCORD_TOKEN": "x", "AWS_SECRET": "y",
                   "WORKLOG_URL": "http://127.0.0.1:8091"}
            self.assertEqual(decode(nonraw.stdin_payload(["-p", "hi"], env)),
                             {"env": {"HARNESS_AGENT": "a", "WORKLOG_URL": "http://127.0.0.1:8091"},
                              "args": ["-p", "hi"]})
            env["WORKLOG_TOKEN"] = "WLONLY"
            self.assertEqual(decode(nonraw.stdin_payload([], env))["env"]["WORKLOG_TOKEN"], "WLONLY")

    def test_launcher_env_keys_match_config(self):
        self.assertEqual(load_launcher().ENV_KEYS, config.NONRAW_ENV_KEYS)


class SpawnTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        nonraw._ready = None
        self.addCleanup(setattr, nonraw, "_ready", None)

    async def test_spawn_through_launcher_when_ready(self):
        calls = []

        async def fake_exec(*cmd, **kw):
            calls.append((cmd, kw))
            return FakeProc()

        with mock.patch.object(config, "NONRAW_USER", "pfnonraw"), \
                mock.patch.object(nonraw, "check", lambda: (True, "ok")), \
                mock.patch.object(base, "scopes_available", lambda: False), \
                mock.patch.object(asyncio, "create_subprocess_exec", fake_exec), \
                mock.patch.dict(os.environ, {"DISCORD_TOKEN": "secret"}):
            proc = await base.spawn_agent(["kimi", "-p", "hi"], label="a", cli="kimi", cwd="/w",
                                          env={"HARNESS_AGENT": "a", "DISCORD_TOKEN": "secret"})
        cmd, kw = calls[0]
        self.assertEqual(cmd[:6], ("sudo", "-n", "-u", "pfnonraw", config.NONRAW_LAUNCHER, "run"))
        self.assertIn("--stdin-json", cmd)
        self.assertEqual(cmd[cmd.index("--cwd") + 1], "/w")
        self.assertEqual(cmd[-2:], ("--", "kimi"))  # the prompt is not on the command line
        self.assertEqual(kw["cwd"], "/")
        self.assertNotIn("DISCORD_TOKEN", kw["env"])
        written = proc.stdin.write.call_args[0][0]
        self.assertEqual(json.loads(written.split(b"\n", 1)[1]), {"env": {"HARNESS_AGENT": "a"}, "args": ["-p", "hi"]})
        self.assertTrue(proc.nonraw_run.startswith("r"))
        proc.stdin.close.assert_called_once()

    async def test_flag_off_spawn_unchanged(self):
        calls = []

        async def fake_exec(*cmd, **kw):
            calls.append((cmd, kw))
            return FakeProc()

        with mock.patch.object(config, "NONRAW_USER", ""), \
                mock.patch.object(base, "scopes_available", lambda: False), \
                mock.patch.object(asyncio, "create_subprocess_exec", fake_exec):
            proc = await base.spawn_agent(["/bin/kimi", "-p", "hi"], label="a", cli="kimi", cwd="/w",
                                          env={"HARNESS_AGENT": "a"})
        self.assertEqual(calls[0][0], ("/bin/kimi", "-p", "hi"))
        self.assertEqual(calls[0][1]["cwd"], "/w")
        self.assertFalse(hasattr(proc, "nonraw_run"))

    async def test_turn_refused_without_spawning(self):
        spawned = []

        async def fake_exec(*cmd, **kw):
            spawned.append(cmd)
            return FakeProc()

        for provider in (muse.MuseProvider(), kimi.KimiProvider()):
            with self.subTest(provider=provider.name), tempfile.TemporaryDirectory() as d, \
                    mock.patch.object(config, "NONRAW_USER", "pfnonraw-does-not-exist"), \
                    mock.patch.object(asyncio, "create_subprocess_exec", fake_exec), \
                    self.assertLogs("discord_agent.nonraw", "WARNING"):
                nonraw._ready = None
                events = [ev async for ev in provider.run_turn(d, "hello")]
            self.assertEqual([e.kind for e in events], ["error"])
            self.assertIn("non-raw provider", events[0].text)
        self.assertEqual(spawned, [])

    async def test_kill_and_interrupt_go_through_launcher(self):
        proc = FakeProc()
        proc.nonraw_run = "rabc"
        sent = []
        with mock.patch.object(nonraw, "signal_run", lambda run, sig, wait=True: sent.append((run, sig))):
            base.send_interrupt_signal(proc)
            self.assertEqual(sent, [("rabc", "INT")])
            proc.wait = mock.AsyncMock(return_value=0)
            with mock.patch.object(base.os, "killpg"), mock.patch.object(base, "_signal_all"), \
                    mock.patch.object(base, "_descendants", lambda pid: []):
                await base.kill_process_tree(proc)
            self.assertEqual(sent[1], ("rabc", "TERM"))


class CheckTests(unittest.TestCase):
    def setUp(self):
        nonraw._ready = None
        self.addCleanup(setattr, nonraw, "_ready", None)

    def test_ready_when_launcher_check_passes_and_cached(self):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return NS(returncode=0, stdout="ok user=pfnonraw", stderr="")

        with mock.patch.object(config, "NONRAW_USER", "pfnonraw"), \
                mock.patch.object(config, "NONRAW_LAUNCHER", "/bin/sh"), \
                mock.patch.object(nonraw.pwd, "getpwnam", lambda n: NS()), \
                mock.patch.object(nonraw.subprocess, "run", fake_run):
            self.assertEqual(nonraw.check(now=100.0), (True, "ok user=pfnonraw"))
            self.assertEqual(nonraw.check(now=200.0), (True, "ok user=pfnonraw"))
            with mock.patch.object(nonraw.time, "monotonic", lambda: 250.0):
                nonraw.require("kimi")
        self.assertEqual(calls, [["sudo", "-n", "-u", "pfnonraw", "/bin/sh", "check"]])

    def test_launcher_self_check_failure_refuses(self):
        with mock.patch.object(config, "NONRAW_USER", "pfnonraw"), \
                mock.patch.object(config, "NONRAW_LAUNCHER", "/bin/sh"), \
                mock.patch.object(nonraw.pwd, "getpwnam", lambda n: NS()), \
                mock.patch.object(nonraw.subprocess, "run",
                                  lambda cmd, **kw: NS(returncode=98, stdout="refused: can read /mnt", stderr="")), \
                self.assertLogs("discord_agent.nonraw", "WARNING"):
            ok, why = nonraw.check(now=1.0)
        self.assertFalse(ok)
        self.assertIn("can read /mnt", why)


class KimiStoreTests(unittest.TestCase):
    def test_sessions_and_models_through_launcher(self):
        items = [{"id": "s1", "cwd": "/w/", "title": "t", "updatedAt": 2000, "archived": False},
                 {"id": "s2", "cwd": "/w", "title": "", "updatedAt": 1000, "archived": True},
                 {"id": "s3", "cwd": "", "updatedAt": 3000}]
        answers = {"kimi-sessions": items, "kimi-models": ["kimi-code/k3", "kimi-code/k3.1-pro"]}
        with mock.patch.object(config, "NONRAW_USER", "pfnonraw"), \
                mock.patch.object(nonraw, "query", lambda name, default, ttl=0: answers[name]):
            sessions = kimi.KimiProvider().sessions()
            models = kimi.KimiProvider().models
        self.assertEqual([(s.id, s.workdir, s.updated) for s in sessions], [("s1", "/w", 2.0)])
        self.assertEqual(models, {"k3": "kimi-code/k3", "k3.1-pro": "kimi-code/k3.1-pro"})


class LauncherTests(unittest.TestCase):
    """The launcher as this test's own user (in production: the non-raw user, through sudo)."""

    def setUp(self):
        self.launch = load_launcher()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.secret = self.dir / "secret"
        self.secret.mkdir()
        self.work = self.dir / "work"
        self.work.mkdir()
        self.home = self.dir / "home"
        self.home.mkdir()
        import pwd

        self.user = pwd.getpwuid(os.geteuid()).pw_name
        self.conf = {"user": self.user, "forbidden": [str(self.secret)], "forbidden_gids": [],
                     "clis": {"echo": "/bin/echo", "sleep": "/bin/sleep", "sh": "/bin/sh"}}
        self.conf_path = self.dir / "launch.json"

    def run_launcher(self, *args, stdin=b"", conf=None):
        self.conf_path.write_text(json.dumps(conf or self.conf))
        code = (f"import sys; sys.argv=['x', *sys.argv[1:]]\n"
                f"from importlib.machinery import SourceFileLoader as L\n"
                f"import importlib.util as u, pathlib, pwd\n"
                f"l=L('m', {str(LAUNCHER)!r}); s=u.spec_from_loader('m', l); m=u.module_from_spec(s); l.exec_module(m)\n"
                f"m.CONF=pathlib.Path({str(self.conf_path)!r})\n"
                f"m.home=lambda: pathlib.Path({str(self.home)!r})\n"
                f"sys.exit(m.main(sys.argv[1:]))\n")
        return subprocess.run([sys.executable, "-I", "-c", code, *args], input=stdin, capture_output=True,
                              timeout=30)

    def test_refuses_when_a_forbidden_path_is_readable(self):
        r = self.run_launcher("check")
        self.assertEqual(r.returncode, 98, r.stdout)
        self.assertIn(b"can read", r.stdout)
        r = self.run_launcher("run", "--cwd", str(self.work), "--", "echo", "hi")
        self.assertEqual(r.returncode, 98)
        self.assertEqual(r.stdout, b"")  # nothing ran

    def test_refuses_another_user(self):
        conf = dict(self.conf, user="someone-else", forbidden=[str(self.dir / "missing")])
        r = self.run_launcher("check", conf=conf)
        self.assertEqual(r.returncode, 98)
        self.assertIn(b"not as someone-else", r.stdout)

    def test_check_fails_when_a_cli_cannot_run(self):
        conf = dict(self.conf, forbidden=[str(self.dir / "missing")],
                    clis={"echo": "/bin/echo", "kimi": str(self.dir / "locked" / "kimi")})
        r = self.run_launcher("check", conf=conf)
        self.assertEqual(r.returncode, 98, r.stdout + r.stderr)
        self.assertIn(b"cannot run kimi", r.stdout)

    def test_runs_allowed_cli_with_filtered_env(self):
        conf = dict(self.conf, forbidden=[str(self.dir / "missing")])
        r = self.run_launcher("check", conf=conf)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        body = json.dumps({"env": {"HARNESS_AGENT": "a", "DISCORD_TOKEN": "x"},
                           "args": ["-c", 'echo "$HARNESS_AGENT|${DISCORD_TOKEN:-none}|$PF_NONRAW|$(pwd)"; cat']})
        stdin = f"{len(body)}\n{body}rest\n".encode()
        r = self.run_launcher("run", "--cwd", str(self.work), "--stdin-json", "--", "sh", stdin=stdin, conf=conf)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.decode(), f"a|none|1|{self.work}\nrest\n")

    def test_refuses_unknown_cli_and_bad_workdir(self):
        conf = dict(self.conf, forbidden=[str(self.dir / "missing")])
        r = self.run_launcher("run", "--cwd", str(self.work), "--", "python3", "-c", "1", conf=conf)
        self.assertEqual(r.returncode, 2)
        r = self.run_launcher("run", "--cwd", str(self.dir / "nowhere"), "--", "echo", "x", conf=conf)
        self.assertEqual(r.returncode, 97)
        self.assertIn(b"cannot use the workdir", r.stderr)

    def test_signal_stops_a_run(self):
        conf = dict(self.conf, forbidden=[str(self.dir / "missing")])
        self.conf_path.write_text(json.dumps(conf))
        code = (f"from importlib.machinery import SourceFileLoader as L\n"
                f"import importlib.util as u, pathlib, sys\n"
                f"l=L('m', {str(LAUNCHER)!r}); s=u.spec_from_loader('m', l); m=u.module_from_spec(s); l.exec_module(m)\n"
                f"m.CONF=pathlib.Path({str(self.conf_path)!r})\n"
                f"m.home=lambda: pathlib.Path({str(self.home)!r})\n"
                f"sys.exit(m.main(sys.argv[1:]))\n")
        proc = subprocess.Popen([sys.executable, "-I", "-c", code, "run", "--cwd", str(self.work), "--run",
                                 "rtest1", "--", "sleep", "60"], stdin=subprocess.DEVNULL)
        pidfile = self.home / ".cache" / "pfnonraw-runs" / "rtest1.pid"
        for _ in range(100):
            if pidfile.exists():
                break
            time.sleep(0.05)
        self.assertTrue(pidfile.exists())
        r = subprocess.run([sys.executable, "-I", "-c", code, "signal", "rtest1", "TERM"], timeout=10)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(proc.wait(timeout=10), 128 + signal.SIGTERM)
        self.assertFalse(pidfile.exists())
        r = subprocess.run([sys.executable, "-I", "-c", code, "signal", "rtest1", "TERM"], timeout=10)
        self.assertEqual(r.returncode, 1)  # the run has ended


class SetupScriptTests(unittest.TestCase):
    def test_bash_syntax(self):
        r = subprocess.run(["bash", "-n", str(SETUP)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_dry_run_as_non_root(self):
        r = subprocess.run(["bash", str(SETUP), "--dry-run"], capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        self.assertIn("DRY RUN", r.stdout)
        self.assertIn("visudo", r.stdout)


class WorklogTokenTests(unittest.IsolatedAsyncioTestCase):
    async def test_nonraw_token_opens_wl_only(self):
        from aiohttp.test_utils import make_mocked_request

        from harness import worklog_service as svc

        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "DATA_DIR", Path(d)):
            s = svc.WorklogService(NS(user=NS(id=1)), mock.AsyncMock(), mock.AsyncMock())
            env = s.env_for("kimi@m", nonraw=True)
            self.assertNotEqual(env["WORKLOG_TOKEN"], s.token)
            self.assertNotIn("PATH", env)
            self.assertEqual(oct((Path(d) / "worklog_token_nonraw").stat().st_mode & 0o777), "0o600")
            self.assertEqual(s.env_for("claude@m")["WORKLOG_TOKEN"], s.token)
            req = make_mocked_request("GET", "/state", headers={"X-Worklog-Token": env["WORKLOG_TOKEN"]})
            self.assertFalse(s._dashboard_authorized(req))
            req = make_mocked_request("GET", "/state", headers={"X-Worklog-Token": s.token})
            self.assertTrue(s._dashboard_authorized(req))
            s.ready.set()
            s.run = mock.AsyncMock(return_value=(True, "ok"))

            async def body():
                return {"argv": ["list"], "worker": "kimi@m"}

            for token, status in ((env["WORKLOG_TOKEN"], 200), ("wrong", 403)):
                req = make_mocked_request("POST", "/wl", headers={"X-Worklog-Token": token})
                req.json = body
                self.assertEqual((await s._handle(req)).status, status)


if __name__ == "__main__":
    unittest.main()
