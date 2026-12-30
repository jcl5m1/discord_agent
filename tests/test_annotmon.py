"""Public check of the Video Annotation tool (work item 2572): probe, rounds, alerts, outbox, restart.

A fake HTTP server on 127.0.0.1 stands in for the tool. No real alert is sent.

    .venv/bin/python -m unittest tests.test_annotmon
"""

import asyncio
import http.server
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from harness import annotmon

GOOD_PAGE = ('<!doctype html><html><head><title>Video Annotator</title></head>'
             '<body><div id="root"></div></body></html>')
CF_1033 = '<html><title>Cloudflare Tunnel error</title><body>Error 1033 Ray ID: x cloudflare</body></html>'
WAIT = '<html><title>Just a moment...</title><body>cf-challenge</body></html>'
LOGIN = '<html><title>Sign in</title><body><form>Login with password</form></body></html>'


class FakeTool:
    """A fake tool server. mode: good, cf1033, wait, login, redirect, api401, api_html, slow, 502."""

    def __init__(self):
        self.mode = "good"
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def send(self, code, body, ctype="text/html", headers=()):
                data = body.encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                for k, v in headers:
                    self.send_header(k, v)
                self.end_headers()
                try:
                    self.wfile.write(data)
                except OSError:  # the probe gave up (deadline test)
                    pass

            def do_GET(self):
                m, api = fake.mode, self.path.startswith("/api/auth-config")
                if m == "slow":
                    time.sleep(1.5)
                if m == "cf1033":
                    return self.send(530, CF_1033, headers=[("Server", "cloudflare")])
                if m == "wait":
                    return self.send(403, WAIT)
                if m == "login":
                    return self.send(200, LOGIN)
                if m == "redirect":
                    return self.send(302, "", headers=[("Location", "https://login.example.com/x")])
                if m == "502":
                    return self.send(502, "bad gateway")
                if api:
                    if m == "api401":
                        return self.send(401, '{"needs_login":true}', "application/json")
                    if m == "api_html":
                        return self.send(200, GOOD_PAGE)
                    return self.send(200, '{"google_enabled":true}', "application/json")
                return self.send(200, GOOD_PAGE)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class ProbeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tool = FakeTool()

    @classmethod
    def tearDownClass(cls):
        cls.tool.close()

    def kind(self, mode, timeout=5.0):
        self.tool.mode = mode
        return annotmon.probe(self.tool.base, timeout=timeout)[0]

    def test_good_round(self):
        self.assertEqual(self.kind("good"), annotmon.OK)

    def test_failures(self):
        self.assertEqual(self.kind("cf1033"), "cloudflare_1033")
        self.assertEqual(self.kind("wait"), "wait_page")
        self.assertEqual(self.kind("login"), "login_page")
        self.assertEqual(self.kind("redirect"), "redirect")
        self.assertEqual(self.kind("502"), "http_status")
        self.assertEqual(self.kind("api401"), "api_error")
        self.assertEqual(self.kind("api_html"), "api_error")  # a page instead of the JSON answer

    def test_deadline(self):
        t = time.monotonic()
        self.assertEqual(self.kind("slow", timeout=0.5), "timeout")
        self.assertLess(time.monotonic() - t, 1.4)

    def test_no_server(self):
        self.assertEqual(annotmon.probe("http://127.0.0.1:9", timeout=2)[0], "connect")

    def test_redirect_detail_has_no_address(self):
        self.tool.mode = "redirect"
        self.assertNotIn("example", annotmon.probe(self.tool.base, timeout=5)[1])


def alerts(state):
    return [(m["to"], m["subject"]) for m in state["outbox"]]


class StepTests(unittest.TestCase):
    def test_outage_and_recovery(self):
        s, t = annotmon.new_state(), 1_800_000_000.0
        annotmon.step(s, t, annotmon.OK)
        annotmon.step(s, t + 60, "cloudflare_1033", "HTTP 530")
        self.assertEqual(s["outbox"], [])  # one bad round: no alert
        ev = annotmon.step(s, t + 120, "cloudflare_1033", "HTTP 530")
        self.assertEqual([e for e, _ in ev], ["annot_down"])
        self.assertEqual(sorted(to for to, _ in alerts(s)), ["devops", "johnny"])
        incident = s["incident"]
        self.assertEqual(incident, time.strftime("VA-%Y%m%d-%H%MZ", time.gmtime(t + 60)))
        text = s["outbox"][0]["text"]
        self.assertIn("First failure: " + annotmon.utc(t + 60), text)
        self.assertIn("Last success: " + annotmon.utc(t), text)
        self.assertIn("Cloudflare error 1033", text)
        s["outbox"] = []
        for i in range(3, 300):  # long outage: no repeat alert
            annotmon.step(s, t + 60 * i, "timeout")
        annotmon.step(s, t + 60 * 300, annotmon.OK)  # one good round is not stable
        annotmon.step(s, t + 60 * 301, "timeout")
        annotmon.step(s, t + 60 * 302, annotmon.OK)
        self.assertEqual(s["outbox"], [])
        ev = annotmon.step(s, t + 60 * 303, annotmon.OK)
        self.assertEqual([e for e, _ in ev], ["annot_up"])
        self.assertEqual(len(s["outbox"]), 2)
        self.assertIn(incident, s["outbox"][0]["text"])
        self.assertIn("Down from " + annotmon.utc(t + 60), s["outbox"][0]["text"])
        self.assertEqual(s["status"], "up")
        s["outbox"] = []
        annotmon.step(s, t + 60 * 304, annotmon.OK)
        self.assertEqual(s["outbox"], [])

    def test_unknown_does_not_count(self):
        s, t = annotmon.new_state(), 1_800_000_000.0
        annotmon.step(s, t, "timeout")
        annotmon.step(s, t + 60, annotmon.UNKNOWN, "runner")
        self.assertEqual(s["status"], "up")
        self.assertEqual(s["fails"], 1)  # unknown is not a success either
        annotmon.step(s, t + 120, "timeout")
        self.assertEqual(s["status"], "down")

    def test_runner_problem_paused_once(self):
        s, t = annotmon.new_state(), 1_800_000_000.0
        for i in range(30):
            annotmon.step(s, t + 60 * i, annotmon.UNKNOWN, "runner")
        self.assertEqual([sub for _, sub in alerts(s)], ["Video Annotation checks paused"] * 2)
        self.assertEqual(s["status"], "up")
        s["outbox"] = []
        annotmon.step(s, t + 60 * 30, annotmon.OK)
        self.assertEqual([sub for _, sub in alerts(s)], ["Video Annotation checks run again"] * 2)

    def test_no_address_in_alert(self):
        s, t = annotmon.new_state(), 1_800_000_000.0
        host = annotmon.URL.split("://")[1]
        for i in range(2):
            annotmon.step(s, t + i, "tls", f"certificate is not valid for '{host}'")
        self.assertTrue(all(host not in m["text"] for m in s["outbox"]))


class OutboxTests(unittest.TestCase):
    def test_failed_agent_mail_does_not_block_discord(self):
        s, t = annotmon.new_state(), 1_800_000_000.0
        annotmon.step(s, t, "timeout")
        annotmon.step(s, t + 60, "timeout")
        sent = []
        senders = {"johnny": lambda sub, txt: sent.append(("johnny", txt)) or True,
                   "devops": mock.Mock(side_effect=OSError("worklog API down"))}
        annotmon.flush(s, t + 61, senders)
        self.assertEqual([to for to, _ in sent], ["johnny"])
        self.assertEqual([m["to"] for m in s["outbox"]], ["devops"])  # queued with its original time
        self.assertEqual(s["outbox"][0]["ts"], t + 60)
        senders["devops"] = lambda sub, txt: sent.append(("devops", txt)) or True
        annotmon.flush(s, t + 3600, senders)
        self.assertEqual(s["outbox"], [])
        self.assertIn("Alert time: " + annotmon.utc(t + 60), sent[-1][1])
        self.assertEqual(sent[0][1], sent[-1][1])

    def test_devops_message_format(self):
        with mock.patch("harness.agentmail_bridge.send_worklog", return_value=(True, "sent")) as sw:
            self.assertTrue(annotmon.send_devops("Video Annotation down (incident X)", "body"))
        worker, text = sw.call_args.args
        self.assertEqual(worker, "agentmail-bridge@gx10-645d")
        self.assertEqual(text, "mail:devops-agent Video Annotation down (incident X)\nbody")


class RunTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dir = tempfile.TemporaryDirectory(dir=Path.home())
        self.path = Path(self.dir.name) / "annotmon_state.json"
        annotmon._inflight.clear()

    async def asyncTearDown(self):
        self.dir.cleanup()

    async def rounds(self, results, net=True):
        """Run the loop for len(results) rounds; returns the sent alerts and the uptime events."""
        results, sent, events = list(results), [], []
        stop = asyncio.Event()

        def probe_fn():
            kind = results.pop(0)
            if not results:
                stop.set()
            return kind, ""

        async def net_ok():
            return net

        senders = {to: (lambda to: lambda sub, txt: sent.append((to, sub)) or True)(to)
                   for to in ("johnny", "devops")}
        with mock.patch.object(annotmon, "ENABLED", True):
            await annotmon.run(stop, lambda e, **kw: events.append(e), probe_fn, net_ok, senders,
                               self.path, interval=0)
        return sent, events

    async def test_restart_keeps_incident(self):
        sent, events = await self.rounds(["timeout", "timeout", "timeout"])
        self.assertEqual(events, ["annot_down"])
        self.assertEqual(len(sent), 2)
        state = json.loads(self.path.read_text())
        self.assertEqual(state["status"], "down")
        # A restart: the new process reads the state file and sends no new down alert.
        sent, events = await self.rounds(["timeout", annotmon.OK, annotmon.OK])
        self.assertEqual(events, ["annot_up"])
        self.assertEqual(sorted(to for to, _ in sent), ["devops", "johnny"])
        self.assertTrue(all("up again" in sub for _, sub in sent))

    async def test_runner_down_is_unknown(self):
        sent, events = await self.rounds(["timeout", "timeout", "timeout"], net=False)
        self.assertEqual((sent, events), ([], []))
        self.assertEqual(json.loads(self.path.read_text())["status"], "up")

    async def test_no_overlap(self):
        release = threading.Event()
        state = annotmon.new_state()

        def hang():
            release.wait(5)
            return annotmon.OK, ""

        async def net_ok():
            return True

        with mock.patch.object(annotmon, "DEADLINE", 0.1):
            await annotmon.check_once(state, 1.0, hang, net_ok)
            calls = mock.Mock(return_value=(annotmon.OK, ""))
            await annotmon.check_once(state, 2.0, calls, net_ok)
        calls.assert_not_called()  # the earlier probe still ran: no second request
        self.assertEqual(state["status"], "down")
        release.set()


if __name__ == "__main__":
    unittest.main()
