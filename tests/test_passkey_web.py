"""Passkey approval routes of the dashboard (harness/passkey_web.py, #2649): access, host routing over ssh
(a fake ssh runner), only worklog sudo commands, the approval goes only to the host of its request, wl note.

    .venv/bin/python -m unittest tests.test_passkey_web
"""

import asyncio
import base64
import json
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from harness import config, dashboard_server, passkey_sudo, passkey_web, web_terminal
from harness.worklog import Task, Worker, Worklog

OWNER = {"Tailscale-User-Login": "owner@example.com"}
OTHER = {"Tailscale-User-Login": "other@example.com"}
ID = "0123456789abcdef0123456789abcdef"


def state() -> Worklog:
    s = Worklog()
    s.workers["w@msi"] = Worker("w@msi", machine="msi")
    s.tasks[8] = Task(8, "Install", status="blocked", owner="w@msi",
                      result="On msi run: sudo bash /home/u/install.sh --yes. Then reply done.")
    s.tasks[9] = Task(9, "Keys", status="blocked", owner="w@msi", result="Run: echo k >> ~/.ssh/authorized_keys")
    return s


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class TransportTests(unittest.TestCase):
    def test_remote_host_goes_over_ssh_with_stdin(self):
        calls = []

        def run(argv, **kwargs):
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, 0, stdout='{"ok": true, "host": "msi"}\n', stderr="")

        with mock.patch.object(passkey_web.subprocess, "run", side_effect=run):
            reply = passkey_web.transport("msi", {"op": "info"})
        self.assertEqual(reply, {"ok": True, "host": "msi"})
        argv, kwargs = calls[0]
        self.assertEqual(argv, ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", "msi", passkey_web.CLIENT])
        self.assertEqual(json.loads(kwargs["input"]), {"op": "info"})
        self.assertNotIn("shell", kwargs)

    def test_remote_host_without_helper(self):
        def run(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 127, stdout="", stderr="sh: passkey-sudo-client: not found")

        with mock.patch.object(passkey_web.subprocess, "run", side_effect=run):
            reply = passkey_web.transport("msi", {"op": "info"})
        self.assertFalse(reply["ok"])
        self.assertIn("deploy.sh msi", reply["text"])

    def test_bad_host_name_never_reaches_ssh(self):
        with mock.patch.object(passkey_web.subprocess, "run") as run:
            self.assertFalse(passkey_web.transport("-oProxyCommand=x", {})["ok"])
            run.assert_not_called()

    def test_local_uses_the_socket(self):
        with mock.patch.object(passkey_web.passkey_sudo, "call_socket", return_value={"ok": True}) as call, \
                mock.patch.object(passkey_web.subprocess, "run") as run:
            self.assertEqual(passkey_web.transport("local", {"op": "info"}), {"ok": True})
        call.assert_called_once()
        run.assert_not_called()
        with mock.patch.object(passkey_web.passkey_sudo, "call_socket", side_effect=FileNotFoundError()):
            reply = passkey_web.transport("local", {"op": "info"})
        self.assertIn("install.sh", reply["text"])


class RouteBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path.home() / ".cache") if (Path.home() / ".cache").is_dir() \
            else tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        db = self.dir / "worklog.db"
        with sqlite3.connect(db) as conn:
            conn.execute("create table events(id integer primary key, json text not null)")
        self.calls = []
        self.notes = []
        self.wl = []
        self.replies = {}
        self.state = state
        hosts = web_terminal.host_list("box", ["msi", "pf-linux"], [])

        def fake_transport(host, msg):
            self.calls.append((host, msg))
            reply = self.replies.get(msg["op"])
            return dict(reply(host, msg) if callable(reply) else reply or {"ok": False, "text": "no reply"})

        for patcher in (mock.patch.object(dashboard_server, "WORKLOG_DB", db),
                        mock.patch.object(dashboard_server, "load_state", side_effect=lambda: self.state()),
                        mock.patch.object(config, "DASHBOARD_TERMINAL_USERS", frozenset({"owner@example.com"})),
                        mock.patch.object(web_terminal, "current_hosts", return_value=hosts),
                        mock.patch.object(passkey_web, "TRANSPORT", fake_transport),
                        mock.patch.object(passkey_web, "NOTE_WRITER", lambda *a: self.notes.append(a)),
                        mock.patch.object(passkey_web, "WL_RUNNER", lambda who, argv: self.wl.append((who, argv)) or True),
                        mock.patch.object(passkey_web, "WATCH_EVERY", 0.01),
                        mock.patch.object(passkey_web, "KEYS_FILE", self.dir / "keys.json"),
                        mock.patch.dict(passkey_web.ISSUED, clear=True),
                        mock.patch.dict(passkey_web.GROUPS, clear=True),
                        mock.patch.object(passkey_web, "HOME", self.dir)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(TestServer(dashboard_server.make_app("tok")))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.replies["request"] = lambda host, msg: {"ok": True, "id": ID, "host": host + "-real", "hash": "h",
                                                     "challenge": "c", "command": msg["command"]}

    async def post(self, path, body, headers=OWNER):
        response = await self.client.post(f"/tok/{path}", json=body, headers=headers)
        return response.status, await response.json(content_type=None) if response.status != 403 else None


class RouteTests(RouteBase):
    async def test_access(self):
        for path in ("passkey-request", "passkey-approve", "passkey-result", "passkey-enroll",
                     "passkey-enroll-terminal", "passkey-multi-request", "passkey-multi-approve"):
            status, _ = await self.post(path, {}, OTHER)
            self.assertEqual(status, 403, path)
        response = await self.client.get("/tok/passkey-info", headers=OTHER)
        self.assertEqual(response.status, 403)
        status, _ = await self.post("passkey-request", {"num": 8, "index": 0, "host": "msi"},
                                    {**OWNER, "Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(self.calls, [])

    async def test_request_routes_worklog_command_to_host(self):
        status, data = await self.post("passkey-request", {"num": 8, "index": 0, "host": "pf-linux",
                                                           "command": "sudo rm -rf /"})
        self.assertEqual(status, 200, data)
        self.assertEqual(self.calls, [("pf-linux", {"op": "request", "num": 8, "command": "sudo bash /home/u/install.sh --yes"})])
        self.assertEqual((data["host"], data["helper_host"]), ("pf-linux", "pf-linux-real"))

    async def test_request_refusals(self):
        for body, code in (({"num": 9, "index": 0, "host": "msi"}, 400),  # not sudo
                           ({"num": 8, "index": 1, "host": "msi"}, 404),
                           ({"num": 99, "index": 0, "host": "msi"}, 404),
                           ({"num": 8, "index": 0, "host": "evil; x"}, 400),
                           ({"num": 8, "index": 0, "host": "other"}, 400)):
            status, _ = await self.post("passkey-request", body)
            self.assertEqual(status, code, body)
        self.assertEqual(self.calls, [])

    async def test_approve_only_on_the_host_of_the_request(self):
        await self.post("passkey-request", {"num": 8, "index": 0, "host": "msi"})
        self.calls.clear()
        self.replies["approve"] = {"ok": True, "state": "running"}
        status, data = await self.post("passkey-approve", {"id": ID, "host": "pf-linux", "hash": "h", "credential": {}})
        self.assertEqual(status, 409)
        self.assertIn("for msi", data["text"])
        status, _ = await self.post("passkey-approve", {"id": "f" * 32, "host": "msi", "hash": "h", "credential": {}})
        self.assertEqual(status, 404)
        self.assertEqual(self.calls, [])

    async def test_approve_forwards_and_writes_a_note(self):
        await self.post("passkey-request", {"num": 8, "index": 0, "host": "msi"})
        self.replies["approve"] = {"ok": True, "state": "running"}
        self.replies["result"] = {"ok": True, "state": "done", "exit_code": 0, "timed_out": False,
                                  "output_tail": "installed\n", "num": 8, "host": "msi-real"}
        cred = {"id": "x", "client_data_json": "y", "authenticator_data": "z", "signature": "s"}
        status, data = await self.post("passkey-approve", {"id": ID, "host": "msi", "hash": "h", "credential": cred})
        self.assertEqual(status, 200, data)
        self.assertEqual(self.calls[-1], ("msi", {"op": "approve", "id": ID, "host": "msi-real", "hash": "h",
                                                  "credential": cred}))
        for _ in range(100):
            if self.notes:
                break
            await asyncio.sleep(0.01)
        who, num, text = self.notes[0]
        self.assertEqual((who, num), ("owner@example.com", 8))
        self.assertIn("exit code 0", text)
        self.assertIn("installed", text)
        status, data = await self.post("passkey-result", {"id": ID})
        self.assertEqual(data["exit_code"], 0)

    async def test_refused_approval_is_passed_on(self):
        await self.post("passkey-request", {"num": 8, "index": 0, "host": "msi"})
        self.replies["approve"] = {"ok": False, "text": "wrong challenge"}
        status, data = await self.post("passkey-approve", {"id": ID, "host": "msi", "hash": "h", "credential": {}})
        self.assertEqual((status, data["text"]), (409, "wrong challenge"))
        await asyncio.sleep(0.05)
        self.assertEqual(self.notes, [])

    async def test_enroll_saves_public_key_only(self):
        client = json.dumps({"type": "webauthn.create", "origin": passkey_sudo.DEFAULT_ORIGIN, "challenge": "x"})
        body = {"id": b64u(b"cred"), "spki": b64u(b"spki-bytes"), "client_data_json": b64u(client.encode()),
                "authenticator_data": b64u(b"a" * 40), "label": "Pixel"}
        status, data = await self.post("passkey-enroll", body)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["fingerprint"], passkey_sudo.fingerprint(b"spki-bytes"))
        self.assertIn("install.sh --enroll " + data["fingerprint"], data["install"])
        saved = json.loads((self.dir / "keys.json").read_text())
        self.assertEqual([e["label"] for e in saved], ["Pixel"])
        self.assertEqual(saved[0]["login"], "owner@example.com")
        for bad in ({**body, "spki": "not base64!"}, {**body, "client_data_json": b64u(b'{"type": "webauthn.get"}')}):
            status, _ = await self.post("passkey-enroll", bad)
            self.assertEqual(status, 400)
        self.replies["info"] = {"ok": False, "text": "not running"}
        response = await self.client.get("/tok/passkey-info", headers=OWNER)
        info = await response.json()
        self.assertEqual([k["label"] for k in info["keys"]], ["Pixel"])
        self.assertIn("install.sh", info["install"])


    async def test_enroll_terminal_types_the_server_command_with_enter(self):
        # #2696: the first passkey of this machine: the enroll command runs in the local terminal window.
        (self.dir / "keys.json").write_text(json.dumps([{"spki": b64u(b"spki-bytes"), "label": "Pixel"}]))
        fp = passkey_sudo.fingerprint(b"spki-bytes")
        typed = []
        with mock.patch.object(web_terminal, "type_command", side_effect=lambda *a: typed.append(a)), \
                mock.patch.object(web_terminal, "windows", return_value=[]):
            status, data = await self.post("passkey-enroll-terminal", {"fingerprint": fp})
            self.assertEqual(status, 200, data)
            self.assertEqual(typed, [("local", passkey_web.install_command(fp), True)])
            self.assertTrue(data["install"].endswith("install.sh --enroll " + fp))
            for body, code in (({"fingerprint": "0000-0000-0000-0000"}, 404), ({"fingerprint": "x; reboot"}, 400), ({}, 400)):
                status, _ = await self.post("passkey-enroll-terminal", body)
                self.assertEqual(status, code, body)
            self.assertEqual(len(typed), 1)
        with mock.patch.object(web_terminal, "type_command", side_effect=web_terminal.TmuxError("no prompt")):
            status, data = await self.post("passkey-enroll-terminal", {"fingerprint": fp})
        self.assertEqual((status, data["text"]), (409, "no prompt"))


class MultiRouteTests(RouteBase):
    """The "Run as root" form: one command, several hosts, one assertion (#2674)."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.ids = iter(f"{i:032x}" for i in range(1, 100))

        def request(host, msg):
            if "ops/" in msg["command"] and not msg.get("cwd"):
                return {"ok": False, "text": "relative", "need_cwd": "ops/x.sh"}
            real = {"pf-linux": "pf", "msi": "msi", "local": "box"}[host]
            return {"ok": True, "id": next(self.ids), "host": real, "hash": "a" * 64, "challenge": "Y2g",
                    "rp_id": "rp", "allow_credentials": ["k1", "k2"] if host != "msi" else ["k1"],
                    "command": msg["command"], "cwd": msg.get("cwd")}

        self.replies["request"] = request
        self.replies["approve"] = lambda host, msg: {"ok": True, "state": "running", "host": msg["host"]}
        self.replies["result"] = lambda host, msg: {"ok": True, "state": "done", "exit_code": 0, "timed_out": False,
                                                    "output_tail": "ok\n", "host": host}

    async def test_multi_request_builds_one_challenge(self):
        status, data = await self.post("passkey-multi-request", {"command": "sudo apt-get update",
                                                                 "hosts": ["local", "msi", "pf-linux", "msi"]})
        self.assertEqual(status, 200, data)
        self.assertEqual([h for h, _ in self.calls], ["local", "msi", "pf-linux"])
        self.assertTrue(all(m == {"op": "request", "num": None, "command": "sudo apt-get update", "cwd": None}
                            for _, m in self.calls))
        self.assertEqual([e["host"] for e in data["batch"]], ["box", "msi", "pf"])
        self.assertEqual(data["challenge"], passkey_sudo.b64u(passkey_sudo.batch_challenge(data["batch"])))
        self.assertEqual(data["allow_credentials"], ["k1"])  # a passkey that every chosen host has
        self.assertEqual(passkey_web.GROUPS[data["group"]]["ids"], [e["id"] for e in data["batch"]])

    async def test_multi_approve_sends_the_batch_to_each_host_once(self):
        _, data = await self.post("passkey-multi-request", {"command": "sudo apt-get update", "num": 8,
                                                            "hosts": ["msi", "pf-linux"]})
        self.calls.clear()
        cred = {"id": "x", "client_data_json": "y", "authenticator_data": "z", "signature": "s"}
        status, out = await self.post("passkey-multi-approve", {"group": data["group"], "credential": cred})
        self.assertEqual(status, 200, out)
        approves = [(h, m) for h, m in self.calls if m["op"] == "approve"]
        self.assertEqual([h for h, _ in approves], ["msi", "pf-linux"])
        for (host, msg), entry in zip(approves, data["batch"]):
            self.assertEqual((msg["id"], msg["host"], msg["hash"], msg["batch"], msg["credential"]),
                             (entry["id"], entry["host"], entry["hash"], data["batch"], cred))
        self.assertEqual([r["ok"] for r in out["results"]], [True, True])
        status, again = await self.post("passkey-multi-approve", {"group": data["group"], "credential": cred})
        self.assertEqual(status, 404)  # one attempt for each group
        for _ in range(200):
            if self.notes:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        # #2696: one note for the run on both hosts.
        self.assertEqual(len(self.notes), 1)
        self.assertTrue(self.notes[0][2].startswith("[passkey ok] Ran with passkey on msi, pf at "), self.notes[0][2])
        self.assertIn("Command: `sudo apt-get update`.", self.notes[0][2].split("\n")[0])
        self.assertEqual(self.wl, [])  # not a command of the block of #8: the block stays

    async def run_block_command(self, results, approve=None):
        """Approve the block command of #8 on msi with the passkey; wait for the run to finish."""
        _, data = await self.post("passkey-multi-request", {"command": "sudo bash /home/u/install.sh --yes", "num": 8,
                                                            "hosts": ["msi"]})
        self.replies["result"] = results
        if approve is not None:
            self.replies["approve"] = approve
        await self.post("passkey-multi-approve", {"group": data["group"], "credential": {}})
        for _ in range(200):
            if self.notes and (self.wl or not self.notes[0][2].startswith("[passkey ok]")):
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.03)

    def live_owner_state(self):
        s = state()
        s.workers["w@msi"].seen = time.time()
        return s

    async def test_ok_run_of_the_block_command_unblocks_to_the_owner(self):
        self.state = self.live_owner_state
        await self.run_block_command({"ok": True, "state": "done", "exit_code": 0, "output_tail": "installed\n"})
        who, num, text = self.notes[0]
        self.assertEqual((who, num), ("owner@example.com", 8))
        self.assertTrue(text.startswith("[passkey ok] Ran with passkey on msi at "), text)
        self.assertIn("installed", text)
        self.assertEqual(self.wl[0], ("w@msi", ["claim", "8", "passkey ran the blocked command"]))
        who, argv = self.wl[1]
        self.assertEqual((who, argv[:2], argv[3:]), ("owner@example.com", ["send", "w@msi"], ["--task", "8"]))
        self.assertIn("exit 0", argv[2])
        self.assertEqual(len(self.wl), 2)

    async def test_ok_run_with_the_owner_gone_opens_the_item(self):
        await self.run_block_command({"ok": True, "state": "done", "exit_code": 0, "output_tail": ""})
        self.assertEqual(len(self.wl), 2)
        who, argv = self.wl[0]
        self.assertEqual((argv[0], argv[1], argv[-1]), ("release", "8", "--force"))
        # The owner still gets one message (#2701), for when it comes back.
        who, argv = self.wl[1]
        self.assertEqual(argv[:2], ["send", "w@msi"])
        self.assertIn("#8 is open again", argv[2])

    async def test_failed_run_keeps_the_block_with_a_note(self):
        self.state = self.live_owner_state
        await self.run_block_command({"ok": True, "state": "done", "exit_code": 2, "output_tail": "E: boom"})
        text = self.notes[0][2]
        self.assertTrue(text.startswith("[passkey failed] Passkey sudo at "), text)
        self.assertIn("msi: exit code 2", text)
        self.assertIn("E: boom", text)
        # The block stays; the owner gets the note in one message (#2701).
        self.assertEqual(len(self.wl), 1)
        who, argv = self.wl[0]
        self.assertEqual((who, argv[:2], argv[3:]), ("owner@example.com", ["send", "w@msi"], ["--task", "8"]))
        self.assertIn("E: boom", argv[2])
        self.assertIn("#8 stays blocked", argv[2])

    async def test_failed_run_of_a_dead_owner_goes_to_a_live_agent(self):
        """#2709: the owner is gone: the creator's main agent gets the error and the block."""
        from harness.worklog import Worker
        s = state()
        s.workers["w@msi"].seen = 0
        s.workers["boss@msi"] = Worker("boss@msi", seen=time.time(), bot=1)
        s.tasks[8].created_by = "boss@msi/monitor"
        self.state = lambda: s
        await self.run_block_command({"ok": True, "state": "done", "exit_code": 2, "output_tail": "E: boom"})
        self.assertEqual([(who, argv[0]) for who, argv in self.wl][-1], ("owner@example.com", "send"))
        self.assertEqual(self.wl[-1][1][1], "boss@msi")
        self.assertIn(("boss@msi", "claim"), [(who, argv[0]) for who, argv in self.wl])

    async def test_refused_approval_keeps_the_block_with_a_note(self):
        self.state = self.live_owner_state
        await self.run_block_command({}, approve={"ok": False, "text": "bad signature"})
        self.assertEqual(len(self.notes), 1)
        self.assertIn("msi: refused (bad signature)", self.notes[0][2])
        self.assertEqual([argv[:2] for _, argv in self.wl], [["send", "w@msi"]])

    def test_after_ok_run_waits_for_each_command_of_the_block(self):
        s = self.live_owner_state()
        s.tasks[8].result = "Run: `sudo apt-get update` and run: `sudo reboot`"
        s.tasks[8].blocked_at = s.tasks[8].result_at = 100.0
        self.state = lambda: s
        self.assertEqual(passkey_web.after_ok_run(8, "sudo apt-get update", "o", "msi", "now"), "1 command(s) left")
        self.assertEqual(self.wl, [])
        s.tasks[8].notes.append((200.0, "o", "[passkey ok] Ran with passkey on msi at now: exit 0. Approved by o. "
                                             "Command: `sudo apt-get update`.\nOutput end (msi):\n```\n\n```"))
        self.assertEqual(passkey_web.after_ok_run(8, "sudo reboot", "o", "msi", "now"), "claimed by w@msi")
        self.assertEqual(passkey_web.after_ok_run(9, "sudo reboot", "o", "msi", "now"), "not a command of the block")

    async def test_no_note_without_work_item(self):
        _, data = await self.post("passkey-multi-request", {"command": "sudo true", "hosts": ["msi"]})
        await self.post("passkey-multi-approve", {"group": data["group"], "credential": {}})
        for _ in range(50):
            await asyncio.sleep(0.01)
        rid = data["batch"][0]["id"]
        self.assertEqual(passkey_web.ISSUED[rid]["result"]["exit_code"], 0)
        self.assertEqual(self.notes, [])

    async def test_one_refusal_does_not_stop_the_others(self):
        _, data = await self.post("passkey-multi-request", {"command": "sudo true", "hosts": ["msi", "pf-linux"]})
        self.replies["approve"] = lambda host, msg: ({"ok": False, "text": "wrong challenge"} if host == "msi"
                                                     else {"ok": True, "state": "running"})
        status, out = await self.post("passkey-multi-approve", {"group": data["group"], "credential": {}})
        self.assertEqual(status, 200)
        self.assertEqual([(r["host"], r["ok"]) for r in out["results"]], [("msi", False), ("pf-linux", True)])

    async def settle(self):
        await asyncio.sleep(0)
        while passkey_web.WATCHERS:
            await asyncio.gather(*list(passkey_web.WATCHERS), return_exceptions=True)

    async def test_request_failure_of_a_work_item_writes_a_note(self):
        """#2704: no host gave a request (helper not reachable): one "[passkey failed]" note; the agent is told."""
        self.state = self.live_owner_state
        self.replies["request"] = {"ok": False, "text": "ssh msi failed: timed out"}
        status, data = await self.post("passkey-multi-request", {"command": "sudo true", "num": 8, "hosts": ["msi"]})
        self.assertEqual((status, data["noted"]), (409, True))
        await self.settle()
        (note,) = self.notes
        self.assertTrue(note[2].startswith("[passkey failed] Passkey sudo at "), note[2])
        self.assertIn("msi: ssh msi failed: timed out. Nothing ran.", note[2])
        self.assertEqual([argv[:2] for _, argv in self.wl], [["send", "w@msi"]])
        # A working folder to pick is no failure; no work item: no note.
        self.notes.clear()
        status, data = await self.post("passkey-multi-request", {"command": "sudo true", "hosts": ["msi"]})
        self.assertFalse(data["noted"])
        self.replies["request"] = {"ok": False, "text": "relative", "need_cwd": "ops/x.sh"}
        status, data = await self.post("passkey-multi-request", {"command": "sudo sh ops/x.sh", "num": 8,
                                                                 "hosts": ["msi"], "cwd": "/nope"})
        self.assertFalse(data["noted"])
        await self.settle()
        self.assertEqual(self.notes, [])

    async def test_request_time_refusal_goes_into_the_run_note(self):
        self.state = self.live_owner_state
        base = self.replies["request"]
        self.replies["request"] = lambda host, msg: ({"ok": False, "text": "not enrolled"} if host == "pf-linux"
                                                     else base(host, msg))
        _, data = await self.post("passkey-multi-request", {"command": "sudo true", "num": 8, "hosts": ["msi", "pf-linux"]})
        await self.post("passkey-multi-approve", {"group": data["group"], "credential": {}})
        for _ in range(200):
            if self.notes:
                break
            await asyncio.sleep(0.01)
        await self.settle()
        (note,) = self.notes
        self.assertTrue(note[2].startswith("[passkey failed]"), note[2])
        self.assertIn("pf-linux: refused (not enrolled)", note[2])

    async def test_report_route(self):
        self.state = self.live_owner_state
        body = {"num": 8, "command": "sudo true", "hosts": ["msi"], "reason": "the passkey prompt failed: x"}
        status, _ = await self.post("passkey-report", body, headers=OTHER)
        self.assertEqual(status, 403)
        for bad in ({**body, "num": "8"}, {**body, "reason": " "}, {**body, "hosts": [1]}, {**body, "num": 12345}):
            status, _ = await self.post("passkey-report", bad)
            self.assertEqual(status, 400, bad)
        status, data = await self.post("passkey-report", body)
        self.assertEqual((status, data), (200, {"ok": True}))
        await self.settle()
        (note,) = self.notes
        self.assertEqual(note[:2], ("owner@example.com", 8))
        self.assertIn("msi: the passkey prompt failed: x. Nothing ran. The block stays.", note[2])
        self.assertEqual([argv[:2] for _, argv in self.wl], [["send", "w@msi"]])

    async def test_multi_request_refusals(self):
        for body in ({"command": "", "hosts": ["msi"]}, {"command": "sudo true", "hosts": []},
                     {"command": "sudo true", "hosts": ["evil; x"]}, {"command": "sudo true", "hosts": ["other"]},
                     {"command": "sudo true", "hosts": ["msi"], "num": 12345},
                     {"command": "sudo true", "hosts": ["msi"] * 40}):
            status, _ = await self.post("passkey-multi-request", body)
            self.assertEqual(status, 400, body)
        self.assertEqual(self.calls, [])

    async def test_relative_script_uses_the_repo_of_the_work_item(self):
        for name in ("pfnav", "other"):
            repo = self.dir / "github" / name
            (repo / "ops").mkdir(parents=True)
            (repo / ".git").mkdir()
            (repo / "ops" / "x.sh").write_text("echo")
        with mock.patch.object(passkey_web.config, "WORKLOG_TOPIC_ALIASES", {"pfnav": "legal"}):
            with mock.patch.object(dashboard_server, "load_state", side_effect=lambda: self.topic_state("legal")):
                status, data = await self.post("passkey-multi-request", {"command": "sudo sh ops/x.sh", "num": 8,
                                                                         "hosts": ["msi"]})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["cwd_guess"], str(self.dir / "github" / "pfnav"))
        self.assertEqual(self.calls[-1][1]["cwd"], str(self.dir / "github" / "pfnav"))
        # no work item: the user picks one of the folders that have the file
        status, data = await self.post("passkey-multi-request", {"command": "sudo sh ops/x.sh", "hosts": ["msi"]})
        self.assertEqual(status, 409)
        self.assertEqual(data["requests"][0]["choices"], [str(self.dir / "github" / n) for n in ("other", "pfnav")])
        status, data = await self.post("passkey-multi-request", {"command": "sudo sh ops/x.sh", "hosts": ["msi"],
                                                                 "cwd": str(self.dir / "github" / "other")})
        self.assertEqual(status, 200)

    @staticmethod
    def topic_state(topic):
        s = state()
        s.tasks[8].topic = topic
        return s


if __name__ == "__main__":
    unittest.main()
