"""The public agent proxy reaches only agent page ports, never private harness ports, and never
forwards identity headers (#2664). Page ports open only with the port token, not the files token (#2665)."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from harness import config, proxy
from harness.instances import Instance, InstanceManager

BASE = "/agents/livekit/tok123"  # the port token
FILES_TOKEN = "filetok9"


def _upstream_app(hits: list) -> web.Application:
    async def echo(request: web.Request) -> web.Response:
        hits.append(request.method)
        if request.path.endswith(".html"):
            return web.Response(text="<html><body>hi</body></html>", content_type="text/html")
        return web.json_response({"method": request.method, "headers": dict(request.headers)})

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", echo)
    return app


class ProxyPorts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = InstanceManager(Path(self.tmp.name) / "inst.json")
        self.store.put(Instance(channel_id=1, name="LiveKit", provider="claude", workdir=self.tmp.name,
                                web_token=FILES_TOKEN, port_token="tok123"))

    def tearDown(self):
        self.tmp.cleanup()

    def run_case(self, requests, *, in_range=True, dashboard=False, base=BASE, html=False):
        """Start an upstream server, set the agent range to include it or not, send the requests
        through the proxy. Return the (status, body) list and the methods the upstream received."""
        hits: list = []

        async def go():
            async with TestServer(_upstream_app(hits)) as up:
                port = up.port
                lo, hi = (port, port) if in_range else (port + 1, port + 10)
                patches = [mock.patch.object(config, "AGENT_PORT_START", lo),
                           mock.patch.object(config, "AGENT_PORT_END", hi),
                           mock.patch.object(config, "DASHBOARD_PORT", port if dashboard else 1)]
                for p in patches:
                    p.start()
                try:
                    async with TestClient(TestServer(proxy.build_app(self.store))) as c:
                        out = []
                        for method, headers in requests:
                            r = await c.request(method, f"{base}/{port}/{'page.html' if html else 'x'}",
                                                headers=headers,
                                                data=b"body" if method == "POST" else None)
                            out.append((r.status, await r.read()))
                        return out
                finally:
                    for p in patches:
                        p.stop()

        return asyncio.run(go()), hits

    WS = {"Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13",
          "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="}

    def test_port_outside_range_refused_for_every_method(self):
        res, hits = self.run_case([("GET", {}), ("POST", {}), ("PUT", {}), ("GET", self.WS)], in_range=False)
        self.assertEqual([s for s, _ in res], [403, 403, 403, 403])
        self.assertEqual(hits, [])

    def test_dashboard_port_refused(self):
        res, hits = self.run_case([("GET", {}), ("POST", {}), ("GET", self.WS)], dashboard=True)
        self.assertEqual([s for s, _ in res], [403, 403, 403])
        self.assertEqual(hits, [])

    def test_port_in_range_works(self):
        res, hits = self.run_case([("GET", {}), ("POST", {})])
        self.assertEqual([s for s, _ in res], [200, 200])
        self.assertEqual(hits, ["GET", "POST"])

    def test_files_token_refused_on_port_path(self):
        # #2665: a files link must not open the agent pages: GET, POST and WebSocket upgrades get 403.
        with self.assertLogs("discord_agent.proxy", "WARNING") as logs:
            res, hits = self.run_case([("GET", {}), ("POST", {}), ("GET", self.WS)],
                                      base=f"/agents/livekit/{FILES_TOKEN}")
        self.assertEqual([s for s, _ in res], [403, 403, 403])
        self.assertEqual(hits, [])
        self.assertIn("refused the files token on a page port: livekit", logs.output[0])
        self.assertNotIn(FILES_TOKEN, "".join(logs.output))

    def test_wrong_token_refused_on_port_path(self):
        res, hits = self.run_case([("GET", {}), ("POST", {}), ("GET", self.WS)], base="/agents/livekit/nope")
        self.assertEqual([s for s, _ in res], [403, 403, 403])
        self.assertEqual(hits, [])

    def test_no_port_token_refuses_port_path(self):
        # An instance from before #2665 has no port token until the harness announces a page.
        inst = self.store.all()[0]
        inst.port_token = None
        self.store.put(inst)
        res, hits = self.run_case([("GET", {})], base=f"/agents/livekit/{FILES_TOKEN}")
        self.assertEqual([s for s, _ in res], [403])
        self.assertEqual(hits, [])

    def test_port_token_websocket_upgrade_passes_token_check(self):
        res, hits = self.run_case([("GET", self.WS)])
        self.assertNotEqual(res[0][0], 403)
        self.assertEqual(hits, ["GET"])

    def test_page_shim_uses_port_token_and_blob_accepts_both(self):
        res, _ = self.run_case([("GET", {})], html=True)
        self.assertEqual(res[0][0], 200)
        page = res[0][1].decode()
        self.assertIn("/agents/livekit/tok123/__annotate_blob", page)
        self.assertNotIn(FILES_TOKEN, page)

        async def go():
            with mock.patch.object(proxy, "_annotate_file", return_value=Path(self.tmp.name) / "a.json"):
                async with TestClient(TestServer(proxy.build_app(self.store))) as c:
                    out = []
                    for tok in ("tok123", FILES_TOKEN, "nope"):
                        r = await c.post(f"/agents/livekit/{tok}/__annotate_blob", data=b"{}")
                        out.append(r.status)
                    return out

        self.assertEqual(asyncio.run(go()), [200, 200, 403])

    def test_ensure_port_token_is_separate_and_stable(self):
        inst = Instance(channel_id=2, name="New", provider="claude", workdir=self.tmp.name)
        web_tok, port_tok = inst.ensure_web_token(), inst.ensure_port_token()
        self.assertNotEqual(web_tok, port_tok)
        self.assertEqual(inst.ensure_port_token(), port_tok)
        self.store.put(inst)
        self.assertEqual(InstanceManager(self.store.path).by_name("New").port_token, port_tok)

    def test_identity_headers_not_forwarded(self):
        forged = {"Tailscale-User-Login": "owner@example.com", "Tailscale-User-Name": "Owner",
                  "Tailscale-Funnel-Request": "?0", "X-Web-Terminal-User": "owner@example.com",
                  "X-Worklog-Token": "forged", "X-Kept": "yes"}
        res, _ = self.run_case([("GET", forged)])
        self.assertEqual(res[0][0], 200)
        got = {k.lower() for k in json.loads(res[0][1])["headers"]}
        self.assertIn("x-kept", got)
        for name in forged:
            if name != "X-Kept":
                self.assertNotIn(name.lower(), got)

    def test_port_allowed_excludes_private_ports(self):
        with mock.patch.object(config, "AGENT_PORT_START", 8100), \
                mock.patch.object(config, "AGENT_PORT_END", 8999), \
                mock.patch.object(config, "DASHBOARD_PORT", 8100), \
                mock.patch.object(config, "PROXY_PORT", 8471):
            self.assertFalse(proxy.port_allowed(8100))
            self.assertFalse(proxy.port_allowed(8471))
            self.assertFalse(proxy.port_allowed(8099))
            self.assertFalse(proxy.port_allowed(9000))
            self.assertFalse(proxy.port_allowed(7391))
            self.assertTrue(proxy.port_allowed(8101))
            self.assertTrue(proxy.port_allowed(8999))

    def test_access_log_hides_token(self):
        logger = mock.Mock()
        request = mock.Mock(remote="127.0.0.1", method="GET", path="/agents/livekit/0123456789abcdef/8101/x")
        proxy._ProxyAccessLogger(logger, "").log(request, mock.Mock(status=403), 0.0)
        line = logger.info.call_args[0][0] % logger.info.call_args[0][1:]
        self.assertNotIn("0123456789abcdef", line)
        self.assertIn("/agents/livekit/<redacted>/8101/x", line)


if __name__ == "__main__":
    unittest.main()
