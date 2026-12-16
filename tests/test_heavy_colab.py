"""heavy --class colab (#1573), with a fake `colab` executable (no real runtime, no credits).

    .venv/bin/python -m unittest tests.test_heavy_colab
"""

import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from harness import config, heavy, heavy_colab

# The fake CLI keeps its state in $FAKE_COLAB: sessions.json, calls.log, the runtime's files under root/ (the
# runtime's "/" : /content/... is root/content/...). `colab exec -f F` runs F with python after replacing /content.
FAKE = r'''#!/usr/bin/env python3
import json, os, shutil, subprocess, sys
d = os.environ["FAKE_COLAB"]
st_path = os.path.join(d, "sessions.json")
st = json.load(open(st_path)) if os.path.exists(st_path) else {}
args = sys.argv[1:]
with open(os.path.join(d, "calls.log"), "a") as f:
    f.write(" ".join(args) + "  KEYRING=" + os.environ.get("PYTHON_KEYRING_BACKEND", "") + "\n")
def opt(name):
    return args[args.index(name) + 1] if name in args else None
def save():
    json.dump(st, open(st_path, "w"))
cmd = args[0]
root = os.path.join(d, "root")
if os.path.exists(os.path.join(d, "signed_out")):
    print("To authorize colab-cli, visit this URL in any browser:")
    sys.exit(1)
if cmd == "usage":
    bal = 100.0 - 0.5 * len(st)
    print(f"Current balance: {bal:.2f} compute units\nUsage rate: {1.8 * len(st):.2f}/hr\nActive assignments: {len(st)}")
elif cmd == "sessions":
    for n, e in st.items():
        print(f"[{n}] {e} | Hardware: T4 | Shape: STANDARD | Variant: GPU")
elif cmd == "new":
    if os.path.exists(os.path.join(d, "no_capacity")):
        print("[colab] Allocation refused", file=sys.stderr); sys.exit(1)
    st[opt("-s")] = "ep-" + opt("-s"); save()
    os.makedirs(os.path.join(root, "content"), exist_ok=True)
    print("[colab] Session READY.")
elif cmd == "upload":
    if os.path.exists(os.path.join(d, "upload_ssl")):
        print("[colab] Upload failed: HTTPSConnectionPool(host='8080-gpu-t4-s-x.europe-west4.prod.r.colab.dev', port=443): "
              "Max retries exceeded with url: /api/contents/content/heavy-in.tgz?authuser=0&colab-runtime-proxy-token="
              "eyJhbGciOi.eyJhdWQiOi.SECRETSIG (Caused by SSLError(SSLError(1, '[SSL: WRONG_VERSION_NUMBER] wrong "
              "version number')))", file=sys.stderr); sys.exit(1)
    pos = [a for a in args[1:] if a not in ("-s", opt("-s"))]
    dst = os.path.join(root, pos[1]); os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copy(pos[0], dst)
elif cmd == "download":
    pos = [a for a in args[1:] if a not in ("-s", opt("-s"))]
    src = os.path.join(root, pos[0])
    if not os.path.exists(src):
        print("[colab] Download failed: not found"); sys.exit(1)
    shutil.copy(src, pos[1])
elif cmd == "exec":
    if opt("-s") not in st:
        print("[colab] no session"); sys.exit(1)
    code = open(opt("-f")).read().replace("/content", os.path.join(root, "content"))
    os.execv(sys.executable, [sys.executable, "-c", code])  # a SIGTERM to `colab exec` reaches the job
elif cmd == "stop":
    n = opt("-s")
    if n in st or n in st.values():
        st = {k: v for k, v in st.items() if k != n and v != n}; save()
        print("[colab] Session terminated.")
    else:
        print(f"[colab] Session '{n}' not found.", file=sys.stderr); sys.exit(1)
'''


def setUpModule():
    env = mock.patch.dict(os.environ)
    env.start()
    unittest.addModuleCleanup(env.stop)
    for k in [k for k in os.environ if k.startswith("HEAVY_")]:
        del os.environ[k]


class ColabTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.fake = self.tmp / "fake"
        self.fake.mkdir()
        exe = self.tmp / "colab"
        exe.write_text(FAKE)
        exe.chmod(0o755)
        self.work = self.tmp / "work"
        (self.work / "data").mkdir(parents=True)
        (self.work / "data" / "x.txt").write_text("21")
        (self.work / ".git").mkdir()
        (self.work / ".git" / "big").write_text("no")
        os.environ.update({"FAKE_COLAB": str(self.fake), "HEAVY_COLAB_BIN": str(exe)})
        os.environ.pop("PYTHON_KEYRING_BACKEND", None)
        for p in (mock.patch.object(heavy, "DIR", self.tmp / "data" / "heavy"),
                  mock.patch.object(heavy, "LOG", self.tmp / "data" / "heavy" / "jobs.jsonl"),
                  mock.patch.object(config, "DATA_DIR", self.tmp / "data"),
                  mock.patch.object(config, "HEAVY_SLOTS", "default=3"),
                  mock.patch.object(heavy, "POLL", 0.05),
                  mock.patch.object(heavy_colab, "BUDGET_POLL", 0.05),
                  mock.patch("harness.health.post_alert"),
                  mock.patch("time.sleep", side_effect=lambda s: threading.Event().wait(min(s, 0.05)))):
            self.addCleanup(p.stop)
            if p.attribute == "post_alert":
                self.alert = p.start()
            else:
                p.start()
        cwd = os.getcwd()
        os.chdir(self.work)
        self.addCleanup(os.chdir, cwd)

    def calls(self) -> list[str]:
        p = self.fake / "calls.log"
        return p.read_text().splitlines() if p.exists() else []

    def live(self) -> dict:
        p = self.fake / "sessions.json"
        return json.loads(p.read_text()) if p.exists() else {}

    def run_job(self, cmd, **kw):
        err = io.StringIO()
        with redirect_stderr(err):
            rc = heavy_colab.run(cmd, **kw)
        return rc, err.getvalue()

    def usage(self) -> list[dict]:
        p = heavy_colab.usage_log()
        return [json.loads(ln) for ln in p.read_text().splitlines()] if p.exists() else []

    JOB = ("import os; n = int(open('data/x.txt').read()); print('job sees', n, os.environ['HEAVY_CLASS']); "
           "open(os.path.join(os.environ['HEAVY_COLAB_OUT'], 'r.txt'), 'w').write(str(2 * n)); "
           "assert not os.path.exists('.git')")

    def test_job_uploads_runs_downloads_and_stops_the_runtime(self):
        rc, err = self.run_job([sys.executable, "-c", self.JOB], gpu="l4")
        self.assertEqual(rc, 0, err)
        self.assertEqual((self.work / "colab-out" / "r.txt").read_text(), "42")
        self.assertEqual(self.live(), {}, "the runtime must be stopped")
        calls = self.calls()
        self.assertTrue(any(c.startswith(f"new -s heavy-colab-{os.getpid()} --gpu L4") for c in calls), calls)
        self.assertTrue(any(c.startswith(f"stop -s heavy-colab-{os.getpid()}") for c in calls), calls)
        self.assertTrue(all("KEYRING=keyrings.alt.file.PlaintextKeyring" in c for c in calls), "headless token store")
        rec = self.usage()[-1]
        self.assertEqual((rec["gpu"], rec["rc"], rec["stopped"], rec["day"]), ("L4", 0, True, heavy_colab.today()))
        self.assertAlmostEqual(rec["rate"], 1.8)
        self.assertGreaterEqual(rec["cu"], rec["cu_est"])
        self.assertEqual(list(heavy_colab.sessions_dir().glob("*.json")), [])
        self.assertEqual(heavy.holders("colab"), [])
        self.assertEqual(json.loads(heavy.LOG.read_text().splitlines()[-1])["class"], "colab")

    def test_failing_job_keeps_its_exit_code_and_still_stops(self):
        cmd = "echo partial > $HEAVY_COLAB_OUT/p.txt; exit 3"
        rc, err = self.run_job([cmd], inputs=["data/x.txt"], out_dir="out")
        self.assertEqual(rc, 3, err)
        self.assertEqual((self.work / "out" / "p.txt").read_text().strip(), "partial")
        self.assertEqual(self.live(), {})
        self.assertEqual(self.usage()[-1]["rc"], 3)

    def test_big_gpus_need_flag_and_user_ok(self):
        for gpu, big, ok in (("A100", False, None), ("H100", True, None), ("A100", False, "1"), ("V100", True, "1")):
            with self.subTest(gpu=gpu, big=big, ok=ok):
                with mock.patch.dict(os.environ, {"HEAVY_COLAB_BIG_OK": ok} if ok else {}):
                    rc, err = self.run_job(["true"], gpu=gpu, allow_big=big)
                self.assertEqual(rc, 2)
                self.assertIn("T4", err)
        self.assertEqual(self.calls(), [], "a refused GPU starts nothing")
        self.assertIn("HEAVY_COLAB_BIG_OK=1", heavy_colab.gpu_policy("A100", False))
        with mock.patch.dict(os.environ, {"HEAVY_COLAB_BIG_OK": "1"}):
            self.assertIsNone(heavy_colab.gpu_policy("a100", True))
        self.assertIsNone(heavy_colab.gpu_policy("T4", False))

    def test_over_the_daily_budget_the_job_waits_and_alerts_once(self):
        heavy.DIR.mkdir(parents=True)
        heavy_colab.usage_log().write_text(json.dumps({"day": heavy_colab.today(), "cu": 25}) + "\n"
                                           + json.dumps({"day": "2000-01-01", "cu": 99}) + "\n")
        self.assertEqual(heavy_colab.used_today(), 25)
        for _ in range(2):
            rc, err = self.run_job(["true"], max_wait=0.2)
            self.assertEqual(rc, 75)
        self.assertIn("HEAVY_COLAB_DAILY_CU", err)
        self.assertEqual(self.alert.call_count, 1, "one alert a day")
        self.assertEqual(self.calls(), [], "no runtime over the budget")
        with mock.patch.dict(os.environ, {"HEAVY_COLAB_DAILY_CU": "30"}):
            rc, err = self.run_job(["true"])
        self.assertEqual(rc, 0, err)

    def test_running_job_over_the_budget_is_stopped(self):
        with mock.patch.dict(os.environ, {"HEAVY_COLAB_DAILY_CU": "0.0001"}):
            rc, err = self.run_job(["sleep 8"])
        self.assertEqual(rc, 75, err)
        self.assertIn("budget", err)
        self.assertEqual(self.live(), {})
        self.assertTrue(self.usage()[-1]["budget_stop"])

    def test_signal_stops_the_runtime(self):
        threading.Timer(1.5, os.kill, (os.getpid(), signal.SIGTERM)).start()
        t0 = time.time()
        rc, err = self.run_job(["sleep 8"])
        self.assertLess(time.time() - t0, 25)
        self.assertEqual(rc, 128 + signal.SIGTERM, err)
        self.assertEqual(self.live(), {}, "the runtime must be stopped on a signal")
        self.assertIn("stopped", err)

    def test_capacity_error_stops_an_unnamed_assignment(self):
        (self.fake / "no_capacity").touch()
        (self.fake / "sessions.json").write_text(json.dumps({"mine": "ep-mine"}))
        rc, err = self.run_job(["true"])
        self.assertEqual(rc, 1)
        self.assertIn("colab new failed", err)
        self.assertEqual(self.live(), {"mine": "ep-mine"}, "other sessions of the user are not touched")

    def test_failed_upload_hides_the_proxy_token_and_names_the_network_filter(self):
        (self.fake / "upload_ssl").touch()
        rc, err = self.run_job([sys.executable, "-c", "print(1)"])
        self.assertEqual(rc, 1)
        self.assertNotIn("SECRETSIG", err)
        self.assertNotIn("eyJ", err)
        self.assertIn("colab-runtime-proxy-token=<token>", err)
        self.assertIn("Allow *.colab.dev", err)
        self.assertEqual(self.live(), {}, "the runtime must be stopped")

    def test_not_signed_in_says_the_login_command(self):
        (self.fake / "signed_out").touch()
        rc, err = self.run_job(["true"])
        self.assertEqual(rc, 1)
        self.assertIn(heavy_colab.LOGIN_CMD, err)

    def test_upload_cap(self):
        (self.work / "data" / "big.bin").write_bytes(os.urandom(300_000))
        with mock.patch.dict(os.environ, {"HEAVY_COLAB_MAX_UPLOAD_MIB": "0.1"}):
            rc, err = self.run_job(["true"])
        self.assertEqual(rc, 1)
        self.assertIn("--colab-in", err)
        self.assertEqual(self.live(), {}, "the runtime started for the job is stopped")

    def test_sweep_stops_runtimes_of_dead_heavy_processes_only(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        (self.fake / "sessions.json").write_text(json.dumps({f"heavy-colab-{dead.pid}": "e1",
                                                             f"heavy-colab-{os.getpid()}": "e2", "user": "e3"}))
        heavy_colab.sessions_dir().mkdir(parents=True)
        for pid in (dead.pid, os.getpid()):
            (heavy_colab.sessions_dir() / f"heavy-colab-{pid}.json").write_text(json.dumps(
                {"name": f"heavy-colab-{pid}", "pid": pid, "gpu": "T4", "since": time.time() - 3600,
                 "day": heavy_colab.today(), "rate": 2.0}))
        with mock.patch.object(heavy, "_owner_alive", side_effect=lambda u: u.endswith(f"-{os.getpid()}")):
            out = heavy_colab.sweep()
        self.assertIn(f"colab:heavy-colab-{dead.pid}", out)
        self.assertEqual(set(self.live()), {f"heavy-colab-{os.getpid()}", "user"})
        rec = self.usage()[-1]
        self.assertTrue(rec["reaped"])
        self.assertGreaterEqual(rec["cu"], 1.9)

    def test_status_slots_and_main(self):
        self.assertEqual(heavy.slots()["colab"], 1)
        self.assertIn("colab: 0/1 slots in use", heavy.status())
        self.assertIn("colab budget: 0.0 of 20 CU", heavy.status())
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(heavy.main(["--class", "gpu", "--gpu", "T4", "--", "true"]), 2)
        with mock.patch.object(heavy_colab, "run", return_value=0) as run:
            self.assertEqual(heavy.main(["--class", "colab", "--gpu", "L4", "--colab-in", "a", "--colab-out",
                                         "o", "--", "python", "t.py"]), 0)
        self.assertEqual(run.call_args.args[:4], (["python", "t.py"], "L4", ["a"], "o"))

    def test_heavy_stop_sends_sigterm_to_the_colab_job(self):
        j = {"state": "running", "class": "colab", "unit": "heavy-colab-4242", "pid": 4242, "who": "a"}
        with mock.patch.object(heavy, "_is_heavy", return_value=True), mock.patch("os.kill") as kill, \
                mock.patch.object(heavy, "_stop_unit") as stop_unit:
            done = heavy.stop_job(j, "me", "demo")
        kill.assert_called_once_with(4242, signal.SIGTERM)
        stop_unit.assert_not_called()
        self.assertIn("Colab runtime", done)

    def test_forward_to_the_colab_host(self):
        with mock.patch.dict(os.environ, {"HEAVY_COLAB_HOST": "otherhost"}), \
                mock.patch.object(heavy_colab, "forward", return_value=7) as fwd:
            rc, _ = self.run_job(["true"])
        self.assertEqual(rc, 7)
        self.assertEqual(fwd.call_args.args[0], "otherhost")
        with mock.patch.dict(os.environ, {"HEAVY_COLAB_HOST": "otherhost", "HEAVY_COLAB_FORWARDED": "1"}), \
                mock.patch.object(heavy_colab, "forward") as fwd:
            rc, err = self.run_job(["true"])
        fwd.assert_not_called()
        self.assertEqual(rc, 0, err)

    def test_forward_sends_inputs_runs_remote_heavy_and_fetches_outputs(self):
        home = self.tmp / "remote_home"
        home.mkdir()
        bindir = self.tmp / "bin"
        bindir.mkdir()
        ssh = bindir / "ssh"  # a fake ssh: runs the remote command with bash in the "remote" home
        ssh.write_text("#!/bin/bash\nwhile [[ $1 == -o || $1 == -tt || $1 == -qtt ]]; do [[ $1 == -o ]] && shift; shift; done\n"
                       f"echo \"$1\" >> {self.fake}/ssh_hosts\nshift\ncd {home} && HOME={home} exec bash -c \"$1\"\n")
        ssh.chmod(0o755)
        remote = self.tmp / "remote_heavy"
        remote.write_text("#!/bin/bash\necho \"$@\" > args.txt\nmkdir -p colab-out\n"
                          "{ cat data/x.txt; echo; echo $HEAVY_COLAB_FORWARDED; } > colab-out/got.txt\n"
                          "cp args.txt colab-out/\nexit 5\n")
        remote.chmod(0o755)
        env = {"PATH": f"{bindir}:{os.environ['PATH']}", "HEAVY_COLAB_HOST": "colabhost",
               "HEAVY_COLAB_REMOTE_HEAVY": str(remote)}
        with mock.patch.dict(os.environ, env):
            rc, err = self.run_job(["python", "t.py"], gpu="L4", inputs=["data"])
        self.assertEqual(rc, 5, err)
        self.assertEqual((self.work / "colab-out" / "got.txt").read_text().split(), ["21", "1"])
        args = (self.work / "colab-out" / "args.txt").read_text()
        self.assertIn("--class colab --gpu L4 --colab-out colab-out", args)
        self.assertIn("-- python t.py", args)
        self.assertEqual(set((self.fake / "ssh_hosts").read_text().split()), {"colabhost"})
        self.assertEqual(list((home / "heavy-colab-remote").iterdir()), [], "the remote folder is removed")
        self.assertEqual(self.calls(), [], "no local colab call")

    def test_relay_runs_every_colab_call_over_ssh(self):
        # #1715: the home network blocks *.prod.r.colab.dev, so the colab CLI runs on a relay host over ssh; the
        # slot, budget and records stay here.
        home = self.tmp / "relay_home"
        (home / ".local" / "bin").mkdir(parents=True)
        (self.tmp / "colab").rename(home / ".local" / "bin" / "colab")
        bindir = self.tmp / "bin"
        bindir.mkdir()
        ssh = bindir / "ssh"
        ssh.write_text("#!/bin/bash\nwhile [[ $1 == -o || $1 == -tt || $1 == -qtt ]]; do [[ $1 == -o ]] && shift; shift; done\n"
                       f"echo \"$1\" >> {self.fake}/ssh_hosts\nshift\ncd {home} && HOME={home} exec bash -c \"$1\"\n")
        ssh.chmod(0o755)
        env = {"PATH": f"{bindir}:{os.environ['PATH']}", "HEAVY_COLAB_RELAY": "relayhost",
               "HEAVY_COLAB_BIN": str(self.tmp / "no-local-colab")}
        with mock.patch.dict(os.environ, env):
            rc, err = self.run_job([sys.executable, "-c", self.JOB], gpu="T4")
            self.assertEqual(rc, 0, err)
            self.assertIn("relay relayhost", " ".join(heavy_colab.status_lines()))
        self.assertIn("the colab CLI runs on the relay relayhost", err)
        self.assertEqual((self.work / "colab-out" / "r.txt").read_text(), "42")
        self.assertEqual(self.live(), {}, "the runtime must be stopped")
        calls = self.calls()
        self.assertTrue(any(c.startswith(f"exec -s heavy-colab-{os.getpid()} -f heavy-colab-relay/") for c in calls),
                        calls)
        self.assertTrue(all("KEYRING=keyrings.alt.file.PlaintextKeyring" in c for c in calls), calls)
        self.assertEqual(set((self.fake / "ssh_hosts").read_text().split()), {"relayhost"})
        self.assertEqual(list((home / "heavy-colab-relay").iterdir()), [], "the relay folder is removed")
        self.assertEqual(self.usage()[-1]["stopped"], True)
        self.assertEqual(heavy.holders("colab"), [])

    def test_relay_without_the_cli_says_so(self):
        bindir = self.tmp / "bin"
        bindir.mkdir()
        (bindir / "ssh").write_text("#!/bin/bash\necho 'bash: colab: No such file or directory' >&2\nexit 127\n")
        (bindir / "ssh").chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{bindir}:{os.environ['PATH']}", "HEAVY_COLAB_RELAY": "relayhost"}):
            rc, err = self.run_job(["true"])
        self.assertEqual(rc, 1)
        self.assertIn("not installed on the relay relayhost", err)


if __name__ == "__main__":
    unittest.main()
