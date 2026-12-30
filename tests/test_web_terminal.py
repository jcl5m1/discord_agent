"""Web terminal (#1574): owner check, proxy to ttyd, host list and host validation; command backlog and
"Copy to terminal" (#1576, #1665).

    .venv/bin/python -m unittest tests.test_web_terminal
"""

import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from harness import config, dashboard_server, web_terminal
from harness.worklog import Task, Worker, Worklog

OWNER = {"Tailscale-User-Login": "Owner@Example.com"}
OTHER = {"Tailscale-User-Login": "other@example.com"}


class HostTests(unittest.TestCase):
    def test_ssh_config_hosts(self):
        text = ("Host pf-mac\n  HostName 10.0.0.2\nhost 64.227.93.174 pf-core-1\nHost *\nHost dev-* !bad\n"
                "Host=eq-host\n# Host commented\nHost a;rm b$(x) -oProxyCommand=x\n")
        self.assertEqual(web_terminal.ssh_config_hosts(text), ["pf-mac", "64.227.93.174", "pf-core-1", "eq-host"])

    def test_tailscale_hosts(self):
        status = {"Peer": {
            "1": {"DNSName": "msi-gt72s.tail.ts.net.", "HostName": "msi-gt72s", "OS": "linux", "Online": True},
            "2": {"DNSName": "pixel.tail.ts.net.", "HostName": "Pixel", "OS": "android", "Online": True},
            "3": {"DNSName": "glkvm.tail.ts.net.", "HostName": "glkvm", "OS": "linux", "Online": False},
            "4": {"DNSName": "", "HostName": "Johnny's Mac", "OS": "macOS", "Online": True},
            "5": {"DNSName": "mac-m3.tail.ts.net.", "HostName": "x", "OS": "macOS", "Online": True}}}
        self.assertEqual(web_terminal.tailscale_hosts(status), ["msi-gt72s", "mac-m3"])
        self.assertEqual(web_terminal.tailscale_hosts({}), [])

    def test_host_list_merges_duplicates(self):
        hosts = web_terminal.host_list("box", ["msi", "pf-mac"], ["PF-MAC", "box", "core"])
        self.assertEqual([h["name"] for h in hosts], ["local", "msi", "pf-mac", "core"])
        self.assertEqual(hosts[0]["label"], "box (local)")

    def test_valid_host(self):
        hosts = web_terminal.host_list("box", ["msi"], ["pf-mac"])
        for name in ("local", "msi", "pf-mac"):
            self.assertEqual(web_terminal.valid_host(name, hosts), name)
        for name in ("MSI", "other", "", None, 5, "msi; rm -rf ~", "-oProxyCommand=x", "msi ", "pf-mac\n", "*", "box"):
            self.assertIsNone(web_terminal.valid_host(name, hosts), name)

    def test_open_runs_ssh_as_argv(self):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            out = "0\tlocal\t1\t0\n" if "list-windows" in argv else "3\n"
            return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

        with mock.patch.object(web_terminal.subprocess, "run", side_effect=run):
            web_terminal.open_window("pf-mac")
        new = next(c for c in calls if "new-window" in c)
        self.assertEqual(new[-4:], ["pf-mac", "ssh", "--", "pf-mac"])
        self.assertTrue(all("shell" not in kw for kw in calls))
        calls.clear()
        with mock.patch.object(web_terminal.subprocess, "run", side_effect=run):
            web_terminal.open_window("local")  # it is open: selected, not opened again
        self.assertEqual([c[3] for c in calls], ["list-windows", "select-window"])

    def test_open_starts_an_ended_window_again(self):
        # #2697: the page shows no ended windows; selecting the host starts its window again.
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            out = "0\tlocal\t1\t0\n2\tgx10\t0\t1\n" if "list-windows" in argv else ""
            return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

        with mock.patch.object(web_terminal.subprocess, "run", side_effect=run):
            web_terminal.open_window("gx10")
        self.assertEqual([c[3:] for c in calls[1:]], [["respawn-window", "-k", "-t", "=web:2"], ["select-window", "-t", "=web:2"]])


def backlog_state() -> Worklog:
    state = Worklog()
    state.workers["w@acerhelios300"] = Worker("w@acerhelios300", machine="acerhelios300")
    state.tasks[7] = Task(7, "Fix keys", status="blocked", owner="w@acerhelios300",
                          result="SSH is refused. Run: echo k >> ~/.ssh/authorized_keys")
    state.tasks[8] = Task(8, "Install", status="blocked", owner="w@acerhelios300",
                          result="On 28palomas run: sudo apt install ttyd")
    state.tasks[9] = Task(9, "Old", status="done", owner="w@acerhelios300", result="Run: rm -rf ~/old")
    return state


class BacklogTests(unittest.TestCase):
    HOSTS = web_terminal.host_list("28palomas-rtx3090", ["acerhelios300-linux", "msi-gt72s"], ["pf-mac"])

    def test_host_for(self):
        for machine, host in (("28palomas-rtx3090", "local"), ("28palomas", "local"), ("acerhelios300", "acerhelios300-linux"),
                              ("acerhelios300-linux", "acerhelios300-linux"), ("MSI-GT72S", "msi-gt72s"),
                              ("gx10-645d", ""), ("", "")):
            self.assertEqual(web_terminal.host_for(machine, self.HOSTS, "28palomas-rtx3090"), host, machine)

    def test_backlog_uses_the_parser_and_maps_hosts(self):
        rows = web_terminal.backlog(backlog_state(), "28palomas-rtx3090", self.HOSTS)
        self.assertEqual([(r["num"], r["index"], r["command"], r["host"]) for r in rows],
                         [(7, 0, "echo k >> ~/.ssh/authorized_keys", "acerhelios300-linux"),
                          (8, 0, "sudo apt install ttyd", "local")])
        self.assertEqual(rows[0]["why"], "Fix keys")  # "SSH is refused" is too short: the title

    def test_find_command(self):
        state = backlog_state()
        self.assertEqual(web_terminal.find_command(state, 8, 0), "sudo apt install ttyd")
        for num, index in ((8, 1), (8, -1), (9, 0), (99, 0), ("8", 0), (8, "0"), (8, True), (None, None)):
            self.assertIsNone(web_terminal.find_command(state, num, index), (num, index))

    def run_tmux(self, pane: str):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            out = {"list-windows": "0\tlocal\t1\t0\n3\tmsi-gt72s\t0\t0\n", "capture-pane": pane}.get(argv[3], "")
            return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")
        return calls, run

    def test_type_command_sends_literal_keys(self):
        command = "-n sudo rm $(x); `y` C-m Enter"
        calls, run = self.run_tmux("last login\nuser@msi:~$ \n\n")
        with mock.patch.object(web_terminal.subprocess, "run", side_effect=run):
            web_terminal.type_command("msi-gt72s", command)
        sent = [c for c in calls if "send-keys" in c]
        self.assertEqual(sent, [["tmux", "-S", str(web_terminal.tmux_socket()), "send-keys", "-t", "=web:3", "-l", "--", command]])
        self.assertTrue(all(isinstance(c, list) for c in calls))

    def test_type_command_with_enter(self):
        calls, run = self.run_tmux("user@msi:~$ \n")
        with mock.patch.object(web_terminal.subprocess, "run", side_effect=run):
            web_terminal.type_command("msi-gt72s", "sudo true", enter=True)
        sent = [c[3:] for c in calls if "send-keys" in c]
        self.assertEqual(sent, [["send-keys", "-t", "=web:3", "-l", "--", "sudo true"], ["send-keys", "-t", "=web:3", "Enter"]])

    def test_type_command_waits_for_a_prompt(self):
        for pane in ("user@msi's password:", "Are you sure you want to continue connecting (yes/no/[fingerprint])?",
                     "user@msi:~$ ls -la", "top - 10:00:00 up 3 days", ""):
            calls, run = self.run_tmux(pane)
            with mock.patch.object(web_terminal.subprocess, "run", side_effect=run), \
                    mock.patch.object(web_terminal, "PROMPT_WAIT", 0), self.assertRaises(web_terminal.TmuxError):
                web_terminal.type_command("msi-gt72s", "ls")
            self.assertFalse([c for c in calls if "send-keys" in c], pane)
        with self.assertRaises(web_terminal.TmuxError):
            web_terminal.type_command("local", "ls\nrm -rf ~")

    def test_capture_text(self):
        calls, run = self.run_tmux("make: *** [all] Error 1   \nuser@msi:~$ \n\n\n")
        with mock.patch.object(web_terminal.subprocess, "run", side_effect=run):
            self.assertEqual(web_terminal.capture_text(), "make: *** [all] Error 1\nuser@msi:~$")
        self.assertEqual(calls[0][3:], ["capture-pane", "-p", "-J", "-S", f"-{web_terminal.CAPTURE_LINES}", "-t", "=web:"])


class RouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        db = self.dir / "worklog.db"
        with sqlite3.connect(db) as conn:
            conn.execute("create table events(id integer primary key, json text not null)")
        for patcher in (mock.patch.object(dashboard_server, "WORKLOG_DB", db),
                        mock.patch.object(config, "DASHBOARD_TERMINAL_USERS", frozenset({"owner@example.com"})),
                        mock.patch.object(config, "DASHBOARD_TERMINAL_DIR", self.dir)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(TestServer(dashboard_server.make_app("tok")))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def fake_ttyd(self):
        """A stand-in for ttyd on the UNIX socket; it records the auth header it got. Its pages end with self.pad."""
        self.seen, self.pad = [], ""

        async def page(request):
            self.seen.append(request.headers.get(web_terminal.AUTH_HEADER))
            if request.headers.get("Upgrade", "").lower() == "websocket":
                ws = web.WebSocketResponse(protocols=("tty",))
                await ws.prepare(request)
                async for msg in ws:
                    await ws.send_bytes(b"echo:" + msg.data)
                return ws
            return web.Response(text="<head>ttyd page " + request.path + self.pad, content_type="text/html")

        app = web.Application()
        app.router.add_get("/{tail:.*}", page)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.UnixSite(runner, str(web_terminal.ttyd_socket())).start()
        self.addAsyncCleanup(runner.cleanup)

    async def test_access(self):
        await self.fake_ttyd()
        for path in ("/tok/terminal/", "/tok/terminal/token", "/tok/terminal-hosts", "/tok/terminal"):
            self.assertEqual((await self.client.get(path, allow_redirects=False)).status, 403, path)  # no header
            self.assertEqual((await self.client.get(path, headers=OTHER, allow_redirects=False)).status, 403, path)
            self.assertEqual((await self.client.get("/x" + path[4:], headers=OWNER)).status, 404, path)  # no token
        for path in ("/tok/terminal-open", "/tok/terminal-run", "/tok/terminal-capture"):
            self.assertEqual((await self.client.post(path, json={"host": "local"}, headers=OTHER)).status, 403)
        self.assertEqual((await self.client.get("/tok/terminal/", headers={**OWNER, "Tailscale-Funnel-Request": "?1"})).status, 403)
        with mock.patch.object(config, "DASHBOARD_TERMINAL_USERS", frozenset()):  # empty: off for everyone
            self.assertEqual((await self.client.get("/tok/terminal/", headers=OWNER)).status, 403)
        self.assertEqual(self.seen, [])

    async def test_proxied(self):
        await self.fake_ttyd()
        response = await self.client.get("/tok/terminal", headers=OWNER, allow_redirects=False)
        self.assertEqual((response.status, response.headers["Location"]), (302, "/tok/terminal/"))
        response = await self.client.get("/tok/terminal/token", headers=OWNER)
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.text(), "<head>ttyd page /token")  # only the page gets the dark head
        self.assertEqual(response.headers["X-Frame-Options"], "SAMEORIGIN")
        self.assertEqual(self.seen, ["owner@example.com"])
        ws = await self.client.ws_connect("/tok/terminal/ws", headers=OWNER, protocols=("tty",))
        await ws.send_bytes(b"1ls")
        self.assertEqual((await ws.receive()).data, b"echo:1ls")
        await ws.close()

    async def test_page_is_dark(self):
        # #2657: ttyd's page has no background; in the dark dashboard the frame showed white. The proxy adds one.
        await self.fake_ttyd()
        response = await self.client.get("/tok/terminal/?disableResizeOverlay=true", headers=OWNER)
        self.assertEqual(await response.text(), "<head>" + web_terminal.DARK_HEAD.decode() + "ttyd page /")
        self.assertIn(b'content="dark"', web_terminal.DARK_HEAD)
        self.assertIn(b"background:#2b2b2b", web_terminal.DARK_HEAD)
        self.assertEqual(web_terminal.dark_page(b"no head"), b"no head")

    async def test_page_is_gzipped_with_an_etag(self):
        # #2697: ttyd's page (730 KB) went to the phone not gzipped, and again at each load.
        await self.fake_ttyd()
        self.pad = "x" * 5000
        page = "<head>ttyd page /big" + self.pad
        response = await self.client.get("/tok/terminal/big", headers={**OWNER, "Accept-Encoding": "gzip"})
        self.assertEqual((response.status, response.headers["Content-Encoding"]), (200, "gzip"))
        self.assertEqual(await response.text(), page)
        self.assertEqual(response.headers["Cache-Control"], "no-cache")
        self.assertEqual(response.headers["X-Frame-Options"], "SAMEORIGIN")
        tag = response.headers["ETag"]
        again = await self.client.get("/tok/terminal/big", headers={**OWNER, "If-None-Match": tag})
        self.assertEqual(again.status, 304)
        self.assertEqual((await self.client.get("/tok/terminal/big", headers={**OTHER, "If-None-Match": tag})).status, 403)

    async def test_cross_origin_websocket_refused(self):
        await self.fake_ttyd()
        with self.assertRaises(aiohttp.WSServerHandshakeError) as caught:
            await self.client.ws_connect("/tok/terminal/ws", headers={**OWNER, "Origin": "https://evil.example"})
        self.assertEqual(caught.exception.status, 403)

    async def test_ttyd_down(self):
        self.assertEqual((await self.client.get("/tok/terminal/", headers=OWNER)).status, 502)

    async def test_open_validates_the_host(self):
        hosts = web_terminal.host_list("box", ["msi"], [])
        with mock.patch.object(web_terminal, "current_hosts", return_value=hosts), \
                mock.patch.object(web_terminal, "open_window") as open_window:
            for body in ({"host": "other"}, {"host": "msi; reboot"}, {"host": ["msi"]}, {}):
                response = await self.client.post("/tok/terminal-open", json=body, headers=OWNER)
                self.assertEqual(response.status, 400, body)
            open_window.assert_not_called()
            with mock.patch.object(web_terminal, "windows", return_value=[]):
                response = await self.client.post("/tok/terminal-open", json={"host": "msi"}, headers=OWNER)
            self.assertEqual(response.status, 200)
            open_window.assert_called_once_with("msi")
        # #2697: no route to select a window by number; the host drop-down opens the host's window.
        self.assertEqual((await self.client.post("/tok/terminal-select", json={"window": 1}, headers=OWNER)).status, 404)

    async def test_run_types_only_a_worklog_command(self):
        hosts = web_terminal.host_list("box", ["msi"], [])
        with mock.patch.object(web_terminal, "current_hosts", return_value=hosts), \
                mock.patch.object(dashboard_server, "load_state", side_effect=backlog_state), \
                mock.patch.object(web_terminal, "windows", return_value=[]), \
                mock.patch.object(web_terminal, "type_command") as type_command, \
                mock.patch.object(web_terminal, "start_watch") as start_watch:
            for headers in ({}, OTHER, {"Tailscale-User-Login": "owner@example.com.evil"}):
                response = await self.client.post("/tok/terminal-run", json={"num": 8, "index": 0, "host": "msi"},
                                                  headers=headers)
                self.assertEqual(response.status, 403, headers)
            for body in ({"num": 8, "index": 1, "host": "msi"}, {"num": 9, "index": 0, "host": "msi"},
                         {"num": 99, "index": 0, "host": "msi"}, {"num": "8", "index": 0, "host": "msi"},
                         {"num": 8, "host": "msi"}, {"command": "rm -rf ~", "host": "msi"}):
                response = await self.client.post("/tok/terminal-run", json=body, headers=OWNER)
                self.assertEqual(response.status, 404, body)
            response = await self.client.post("/tok/terminal-run", json={"num": 8, "index": 0, "host": "x; y"},
                                              headers=OWNER)
            self.assertEqual(response.status, 400)
            type_command.assert_not_called()
            response = await self.client.post("/tok/terminal-run", headers=OWNER,
                                              json={"num": 8, "index": 0, "host": "msi", "command": "rm -rf ~"})
            self.assertEqual(response.status, 200)
            # #2701: the command gets a mark that gives its exit code; a watcher waits for it.
            typed = type_command.call_args[0][1]
            self.assertRegex(typed, r'^sudo apt install ttyd; echo "\[wlrun #8 [0-9a-f]{6}\] exit \$\?"$')
            key = typed.split(" ")[-3].rstrip("]")
            start_watch.assert_called_once_with("msi", 8, "sudo apt install ttyd", key, "owner@example.com")
            # terminal-hosts reads the dashboard's state store (#2697: not a replay of all events).
            with mock.patch.object(dashboard_server, "read_state", side_effect=lambda fn: fn(backlog_state())):
                response = await self.client.get("/tok/terminal-hosts", headers=OWNER)
            self.assertEqual([(r["num"], r["host"]) for r in (await response.json())["backlog"]], [(7, ""), (8, "local")])

    async def test_capture(self):
        with mock.patch.object(web_terminal, "capture_text", return_value="Error 1") as capture, \
                mock.patch.object(web_terminal, "windows", return_value=[{"index": 2, "name": "msi", "active": True, "dead": False}]):
            response = await self.client.post("/tok/terminal-capture", json={}, headers=OTHER)
            self.assertEqual(response.status, 403)
            capture.assert_not_called()
            response = await self.client.post("/tok/terminal-capture", json={}, headers=OWNER)
            self.assertEqual(await response.json(), {"ok": True, "output": "Error 1", "window": "msi"})
        with mock.patch.object(web_terminal, "capture_text", side_effect=web_terminal.TmuxError("no session")):
            response = await self.client.post("/tok/terminal-capture", json={}, headers=OWNER)
            self.assertEqual(response.status, 409)


    async def answer(self, body, headers=OWNER):
        calls = []
        hosts = web_terminal.host_list("box", ["msi"], [])
        s = backlog_state()
        s.tasks[8].result += "\nbuttons: Worked | Still slow"
        with mock.patch.object(web_terminal, "current_hosts", return_value=hosts), \
                mock.patch.object(dashboard_server, "read_state", side_effect=lambda fn: fn(s)), \
                mock.patch.object(web_terminal, "window_text", return_value=ResultTests.SCREEN), \
                mock.patch.object(dashboard_server, "command_done",
                                  side_effect=lambda *a: calls.append(("done",) + a[:-1]) or {"ok": True}), \
                mock.patch.object(dashboard_server, "user_reply",
                                  side_effect=lambda *a: calls.append(("reply",) + a[:-1]) or {"ok": True}):
            response = await self.client.post("/tok/terminal-answer", json=body, headers=headers)
        return response.status, calls

    async def test_answer(self):
        base = {"num": 8, "index": 0, "host": "msi"}
        status, calls = await self.answer({**base, "kind": "done"}, OTHER)
        self.assertEqual((status, calls), (403, []))
        for bad in ({**base, "kind": "x"}, {**base, "kind": "button", "label": "Other"}):
            self.assertEqual(await self.answer(bad), (400, []))
        self.assertEqual((await self.answer({**base, "index": 3, "kind": "done"}))[0], 404)
        status, ((kind, num, who, command, how, reply, ok, tail),) = await self.answer({**base, "kind": "done"})
        self.assertEqual((status, kind, num, who, command, ok), (200, "done", 8, "owner@example.com",
                                                                 "sudo apt install ttyd", True))
        self.assertIn("Unable to locate", tail)
        _, ((kind, num, who, text),) = await self.answer({**base, "kind": "error"})
        self.assertTrue(text.startswith("Error output of `sudo apt install ttyd` on msi:\n```\nE: Unable"), text)
        _, ((kind, num, who, text),) = await self.answer({**base, "kind": "button", "label": "Still slow"})
        self.assertTrue(text.startswith("Still slow\nOutput end of `sudo apt install ttyd` on msi:"), text)

class ResultTests(unittest.IsolatedAsyncioTestCase):
    """#2701: the result of a typed command, and the terminal bar."""

    SCREEN = ('u@h:~$ sudo apt install ttyd; echo "[wlrun #8 ab12cd] exit $?"\n'
              '[sudo] password for u:\nE: Unable to locate package ttyd\nAPI_TOKEN=s3cret\n'
              '[wlrun #8 ab12cd] exit 100\nu@h:~$')

    def test_wrap(self):
        self.assertEqual(web_terminal.wrap("make;", 3, "k"), 'make; echo "[wlrun #3 k] exit $?"')
        for command in ("ls # list", "sleep 9 &", "a \\"):
            self.assertEqual(web_terminal.wrap(command, 3, "k"), command)

    def test_output_of(self):
        tail, code = web_terminal.output_of(self.SCREEN, "sudo apt install ttyd", "[wlrun #8 ab12cd]")
        self.assertEqual(code, "100")
        self.assertEqual(tail, "E: Unable to locate package ttyd\nAPI_TOKEN=***")  # no password question
        tail, code = web_terminal.output_of(self.SCREEN, "sudo apt install ttyd")  # the bar: no mark
        self.assertIsNone(code)
        self.assertEqual(tail, "E: Unable to locate package ttyd\nAPI_TOKEN=***")
        self.assertEqual(web_terminal.output_of("$ x; echo \"[wlrun #8 k] exit $?\"\nrunning", "x", "[wlrun #8 k]"),
                         ("running", None))

    async def watch(self, screen):
        calls = []
        with mock.patch.object(web_terminal, "WATCH_EVERY", 0), \
                mock.patch.object(web_terminal, "window_text", return_value=screen), \
                mock.patch.object(dashboard_server, "command_done",
                                  side_effect=lambda *a: calls.append(a) or {"ok": True, "did": "x"}):
            await web_terminal.watch_run("msi", 8, "sudo apt install ttyd", "ab12cd", "o@x")
        return calls

    async def test_watch_failed_run(self):
        (call,) = await self.watch(self.SCREEN)
        self.assertEqual(call[:4], (8, "o@x", "sudo apt install ttyd", "Ran in the dashboard terminal on msi: exit 100"))
        self.assertFalse(call[5])
        self.assertIn("Unable to locate", call[6])

    async def test_watch_ok_run(self):
        (call,) = await self.watch(self.SCREEN.replace("exit 100", "exit 0"))
        self.assertTrue(call[5])

if __name__ == "__main__":
    unittest.main()
