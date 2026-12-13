"""Web terminal (#1574): owner check, proxy to ttyd, host list and host validation.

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
        """A stand-in for ttyd on the UNIX socket; it records the auth header it got."""
        self.seen = []

        async def page(request):
            self.seen.append(request.headers.get(web_terminal.AUTH_HEADER))
            if request.headers.get("Upgrade", "").lower() == "websocket":
                ws = web.WebSocketResponse(protocols=("tty",))
                await ws.prepare(request)
                async for msg in ws:
                    await ws.send_bytes(b"echo:" + msg.data)
                return ws
            return web.Response(text="ttyd page " + request.path, content_type="text/html")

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
        for path in ("/tok/terminal-open", "/tok/terminal-select"):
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
        self.assertEqual(await response.text(), "ttyd page /token")
        self.assertEqual(response.headers["X-Frame-Options"], "SAMEORIGIN")
        self.assertEqual(self.seen, ["owner@example.com"])
        ws = await self.client.ws_connect("/tok/terminal/ws", headers=OWNER, protocols=("tty",))
        await ws.send_bytes(b"1ls")
        self.assertEqual((await ws.receive()).data, b"echo:1ls")
        await ws.close()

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
        for body in ({"window": "1"}, {"window": -1}, {"window": True}):
            response = await self.client.post("/tok/terminal-select", json=body, headers=OWNER)
            self.assertEqual(response.status, 400, body)


if __name__ == "__main__":
    unittest.main()
