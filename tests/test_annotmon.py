"""Public check of Video Annotation and Tutor Eval (work items 2572, 2621): probes, rounds, alerts,
10-minute alert, combined alerts, outbox, restart, state migration.

Fake HTTP servers on 127.0.0.1 stand in for the tools. No real alert is sent.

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
TE_401 = '{"detail":"Sign in first."}'  # the live answer of Tutor Eval without sign-in (2026-12-29)
T0 = 1_800_000_000.0


class _Server:
    def __init__(self, answer):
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
                if fake.mode == "slow":
                    time.sleep(1.5)
                return answer(self, fake.mode)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _video_answer(h, m):
    """modes: good, cf1033, wait, login, redirect, api401, api_html, slow, 502."""
    api = h.path.startswith("/api/auth-config")
    if m == "cf1033":
        return h.send(530, CF_1033, headers=[("Server", "cloudflare")])
    if m == "wait":
        return h.send(403, WAIT)
    if m == "login":
        return h.send(200, LOGIN)
    if m == "redirect":
        return h.send(302, "", headers=[("Location", "https://login.example.com/x")])
    if m == "502":
        return h.send(502, "bad gateway")
    if api:
        if m == "api401":
            return h.send(401, '{"needs_login":true}', "application/json")
        if m == "api_html":
            return h.send(200, GOOD_PAGE)
        return h.send(200, '{"google_enabled":true}', "application/json")
    return h.send(200, GOOD_PAGE)


def _tutor_answer(h, m):
    """modes: good, 502, cf1033, slow, redirect (to another site), 401_other, 200, wait."""
    if m in ("good", "slow"):
        if "text/html" in h.headers.get("Accept", ""):  # as the live tool: a browser goes to sign-in
            return h.send(302, "", headers=[("Location", "/login?next=%2F")])
        return h.send(401, TE_401, "application/json")
    if m == "502":
        return h.send(502, "<html>502 Bad Gateway cloudflare</html>", headers=[("Server", "cloudflare")])
    if m == "cf1033":
        return h.send(530, CF_1033, headers=[("Server", "cloudflare")])
    if m == "redirect":
        return h.send(302, "", headers=[("Location", "https://login.example.com/x")])
    if m == "401_other":
        return h.send(401, '{"detail":"Not authenticated"}', "application/json")
    if m == "200":
        return h.send(200, "<html>hello</html>")
    if m == "wait":
        return h.send(403, WAIT)


class ProbeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tool = _Server(_video_answer)
        cls.tutor = _Server(_tutor_answer)

    @classmethod
    def tearDownClass(cls):
        cls.tool.close()
        cls.tutor.close()

    def kind(self, mode, timeout=5.0):
        self.tool.mode = mode
        return annotmon.probe(self.tool.base, timeout=timeout)[0]

    def te(self, mode, timeout=5.0):
        self.tutor.mode = mode
        return annotmon.probe_tutor(self.tutor.base, timeout=timeout)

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
        self.assertEqual(annotmon.probe_tutor("http://127.0.0.1:9", timeout=2)[0], "connect")

    def test_redirect_detail_has_no_address(self):
        self.tool.mode = "redirect"
        self.assertNotIn("example", annotmon.probe(self.tool.base, timeout=5)[1])

    def test_tutor_401_sign_in_first_is_good(self):
        self.assertEqual(self.te("good"), (annotmon.OK, ""))

    def test_tutor_failures(self):
        self.assertEqual(self.te("502"), ("cloudflare_error", "HTTP 502"))
        self.assertEqual(self.te("cf1033"), ("cloudflare_1033", "HTTP 530"))
        self.assertEqual(self.te("redirect"), ("redirect", "HTTP 302"))
        self.assertEqual(self.te("401_other")[0], "no_content")  # a 401 without the expected text
        self.assertEqual(self.te("200")[0], "http_status")
        self.assertEqual(self.te("wait")[0], "wait_page")

    def test_tutor_timeout(self):
        t = time.monotonic()
        self.assertEqual(self.te("slow", timeout=0.5)[0], "timeout")
        self.assertLess(time.monotonic() - t, 1.4)


def alerts(state):
    return [(m["to"], m["subject"]) for m in state["outbox"]]


def subjects(state):
    return [sub for to, sub in alerts(state) if to == "johnny"]


def va(kind, detail=""):
    """One round where Tutor Eval is good and Video Annotation gives kind."""
    return {"va": (kind, detail), "te": (annotmon.OK, "")}


GOOD = {"va": (annotmon.OK, ""), "te": (annotmon.OK, "")}


class StepTests(unittest.TestCase):
    def test_outage_and_recovery(self):
        s, t = annotmon.new_state(), T0
        annotmon.step(s, t, GOOD)
        annotmon.step(s, t + 60, va("cloudflare_1033", "HTTP 530"))
        self.assertEqual(s["outbox"], [])  # one bad round: no alert
        ev = annotmon.step(s, t + 120, va("cloudflare_1033", "HTTP 530"))
        self.assertEqual([e for e, _ in ev], ["annot_down"])
        self.assertEqual(ev[0][1]["tool"], "va")
        self.assertEqual(sorted(to for to, _ in alerts(s)), ["devops", "johnny"])
        incident = s["tools"]["va"]["incident"]
        self.assertEqual(incident, time.strftime("VA-%Y%m%d-%H%MZ", time.gmtime(t + 60)))
        text = s["outbox"][0]["text"]
        self.assertIn("First failure: " + annotmon.utc(t + 60), text)
        self.assertIn("Last success: " + annotmon.utc(t), text)
        self.assertIn("Cloudflare error 1033", text)
        self.assertLess(text.index("What the check saw:"), text.index("Possible causes:"))
        self.assertIn("gx10 may need a person", text)
        self.assertNotIn("Tutor Eval", text)
        s["outbox"] = []
        for i in range(3, 300):  # long outage: one 10-minute alert, then no repeat alert
            annotmon.step(s, t + 60 * i, va("timeout"))
        self.assertEqual(subjects(s), [f"Video Annotation still down after 10 min (incident {incident})"])
        s["outbox"] = []
        annotmon.step(s, t + 60 * 300, GOOD)  # one good round is not stable
        annotmon.step(s, t + 60 * 301, va("timeout"))
        annotmon.step(s, t + 60 * 302, GOOD)
        self.assertEqual(s["outbox"], [])
        ev = annotmon.step(s, t + 60 * 303, GOOD)
        self.assertEqual([e for e, _ in ev], ["annot_up"])
        self.assertEqual(len(s["outbox"]), 2)
        self.assertIn(incident, s["outbox"][0]["text"])
        self.assertIn("Down from " + annotmon.utc(t + 60), s["outbox"][0]["text"])
        self.assertEqual(s["tools"]["va"]["status"], "up")
        s["outbox"] = []
        annotmon.step(s, t + 60 * 304, GOOD)
        self.assertEqual(s["outbox"], [])

    def test_ten_minute_alert_once_from_first_bad_round(self):
        s, t = annotmon.new_state(), T0
        te = lambda kind: {"va": (annotmon.OK, ""), "te": (kind, "HTTP 502")}  # noqa: E731
        annotmon.step(s, t, te("cloudflare_error"))  # first bad round
        annotmon.step(s, t + 60, te("cloudflare_error"))
        self.assertEqual(subjects(s), [f"Tutor Eval down (incident {s['tools']['te']['incident']})"])
        self.assertTrue(s["tools"]["te"]["incident"].startswith("TE-"))
        s["outbox"] = []
        for i in range(2, 10):  # 9 min 0 s after the first bad round: not yet
            annotmon.step(s, t + 60 * i, te("cloudflare_error"))
        self.assertEqual(s["outbox"], [])
        ev = annotmon.step(s, t + 600, te("cloudflare_error"))
        self.assertEqual(ev, [("annot_long", {"tool": "te", "incident": s["tools"]["te"]["incident"],
                                              "kind": "cloudflare_error"})])
        text = s["outbox"][0]["text"]
        self.assertIn("still DOWN after 10 min", text)
        self.assertIn("What the check saw:", text)
        self.assertIn("Possible causes:", text)
        self.assertIn("gx10 may need a person", text)
        s["outbox"] = []
        for i in range(11, 200):
            annotmon.step(s, t + 60 * i, te("timeout"))
        self.assertEqual(s["outbox"], [])  # once per incident
        annotmon.step(s, t + 60 * 200, GOOD)
        annotmon.step(s, t + 60 * 201, GOOD)
        s["outbox"] = []
        for i in range(202, 215):  # a new incident gets its own 10-minute alert
            annotmon.step(s, t + 60 * i, te("timeout"))
        self.assertEqual([x.split(" (")[0] for x in subjects(s)],
                         ["Tutor Eval down", "Tutor Eval still down after 10 min"])

    def test_both_down_combined(self):
        s, t = annotmon.new_state(), T0
        both = {"va": ("cloudflare_1033", "HTTP 530"), "te": ("cloudflare_1033", "HTTP 530")}
        annotmon.step(s, t, both)
        ev = annotmon.step(s, t + 60, both)
        self.assertEqual(sorted(e[1]["tool"] for e in ev), ["te", "va"])
        self.assertEqual([e for e, _ in ev], ["annot_down", "annot_down"])
        self.assertEqual(len(s["outbox"]), 2)  # one message for Johnny, one for the devops-agent
        sub, text = s["outbox"][0]["subject"], s["outbox"][0]["text"]
        ids = f"{s['tools']['va']['incident']}, {s['tools']['te']['incident']}"
        self.assertEqual(sub, f"Video Annotation and Tutor Eval down (incidents {ids})")
        self.assertIn("Video Annotation and Tutor Eval are DOWN", text)
        self.assertIn(annotmon.COMMON_CAUSE, text)
        self.assertIn("gx10 may need a person", text)
        s["outbox"] = []
        for i in range(2, 11):
            annotmon.step(s, t + 60 * i, both)
        self.assertEqual(subjects(s), [f"Video Annotation and Tutor Eval still down after 10 min (incidents {ids})"])
        self.assertEqual(len(s["outbox"]), 2)
        s["outbox"] = []
        annotmon.step(s, t + 60 * 11, GOOD)
        annotmon.step(s, t + 60 * 12, GOOD)
        self.assertEqual(subjects(s), [f"Video Annotation and Tutor Eval up again (incidents {ids})"])

    def test_second_tool_down_later_names_the_other(self):
        s, t = annotmon.new_state(), T0
        annotmon.step(s, t, va("timeout"))
        annotmon.step(s, t + 60, va("timeout"))
        s["outbox"] = []
        bad = {"va": ("timeout", ""), "te": ("timeout", "")}
        annotmon.step(s, t + 120, bad)
        annotmon.step(s, t + 180, bad)
        self.assertEqual([x.split(" (")[0] for x in subjects(s)], ["Tutor Eval down"])
        text = s["outbox"][0]["text"]
        self.assertIn(f"Video Annotation is also down (incident {s['tools']['va']['incident']}", text)
        self.assertIn(annotmon.COMMON_CAUSE, text)

    def test_unknown_does_not_count(self):
        s, t = annotmon.new_state(), T0
        annotmon.step(s, t, va("timeout"))
        annotmon.step(s, t + 60, va(annotmon.UNKNOWN, "runner"))
        self.assertEqual(s["tools"]["va"]["status"], "up")
        self.assertEqual(s["tools"]["va"]["fails"], 1)  # unknown is not a success either
        annotmon.step(s, t + 120, va("timeout"))
        self.assertEqual(s["tools"]["va"]["status"], "down")

    def test_late_down_alert_is_the_only_one(self):
        """Unknown rounds delay the down alert past 10 min: no second alert in the same round."""
        s, t = annotmon.new_state(), T0
        annotmon.step(s, t, va("timeout"))
        annotmon.step(s, t + 60, va(annotmon.UNKNOWN, "runner"))
        annotmon.step(s, t + 700, va("timeout"))
        self.assertEqual([x.split(" (")[0] for x in subjects(s)], ["Video Annotation down"])

    def test_runner_problem_paused_once(self):
        s, t = annotmon.new_state(), T0
        unk = {"va": (annotmon.UNKNOWN, "runner"), "te": (annotmon.UNKNOWN, "runner")}
        for i in range(30):
            annotmon.step(s, t + 60 * i, unk)
        self.assertEqual([sub for _, sub in alerts(s)], ["Video Annotation and Tutor Eval checks paused"] * 2)
        self.assertEqual(s["tools"]["va"]["status"], "up")
        s["outbox"] = []
        annotmon.step(s, t + 60 * 30, GOOD)
        self.assertEqual([sub for _, sub in alerts(s)], ["Video Annotation and Tutor Eval checks run again"] * 2)

    def test_no_address_in_alert(self):
        s, t = annotmon.new_state(), T0
        hosts = [annotmon.URL.split("://")[1], annotmon.TE_URL.split("://")[1]]
        for i in range(2):
            annotmon.step(s, t + i, {k: ("tls", f"certificate is not valid for '{h}'")
                                     for k, h in zip(("va", "te"), hosts)})
        self.assertTrue(s["outbox"])
        for m in s["outbox"]:
            for h in hosts + ["lgitech", "http"]:
                self.assertNotIn(h, m["text"] + m["subject"])


class MigrationTests(unittest.TestCase):
    V1_UP = {"status": "up", "fails": 0, "goods": 5, "first_fail": None, "down_since": None,
             "last_success": T0, "last_check": T0, "kind": "timeout", "detail": "", "incident": "VA-old",
             "unknown_since": None, "paused_sent": False, "outbox": []}

    def test_v1_up_migrates_without_alert(self):
        s = annotmon.migrate(dict(self.V1_UP), now=T0 + 30)
        self.assertEqual(s["version"], 2)
        self.assertEqual(s["tools"]["va"]["goods"], 5)
        self.assertEqual(s["tools"]["te"], annotmon.new_tool_state())
        annotmon.step(s, T0 + 60, GOOD)
        self.assertEqual(s["outbox"], [])

    def test_v1_down_keeps_incident_and_outbox(self):
        old = dict(self.V1_UP, status="down", fails=40, goods=0, first_fail=T0 - 3600, down_since=T0 - 3600,
                   incident="VA-20270115-0700Z",
                   outbox=[{"to": "devops", "subject": "x", "text": "y", "ts": T0 - 3500}])
        s = annotmon.migrate(old, now=T0)
        self.assertEqual(s["outbox"], old["outbox"])  # an alert not yet delivered stays queued
        self.assertTrue(s["tools"]["va"]["long_sent"])  # an old incident: no late 10-minute alert
        s["outbox"] = []
        annotmon.step(s, T0 + 60, va("timeout"))
        self.assertEqual(s["outbox"], [])
        annotmon.step(s, T0 + 120, GOOD)
        annotmon.step(s, T0 + 180, GOOD)
        self.assertEqual(subjects(s), ["Video Annotation up again (incident VA-20270115-0700Z)"])

    def test_v1_young_incident_still_gets_ten_minute_alert(self):
        old = dict(self.V1_UP, status="down", fails=3, goods=0, first_fail=T0 - 180, down_since=T0 - 180,
                   incident="VA-x")
        s = annotmon.migrate(old, now=T0)
        self.assertFalse(s["tools"]["va"]["long_sent"])
        for i in range(1, 9):
            annotmon.step(s, T0 + 60 * i, va("timeout"))
        self.assertEqual(subjects(s), ["Video Annotation still down after 10 min (incident VA-x)"])

    def test_read_state_file(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as d:
            p = Path(d) / "annotmon_state.json"
            p.write_text(json.dumps(self.V1_UP))
            s = annotmon.read_state(p)
            self.assertEqual(s["tools"]["va"]["incident"], "VA-old")
            annotmon.write_state(s, p)
            self.assertEqual(annotmon.read_state(p), s)  # version 2 reads back the same
            p.write_text("not json")
            self.assertEqual(annotmon.read_state(p), annotmon.new_state())


class OutboxTests(unittest.TestCase):
    def test_failed_agent_mail_does_not_block_discord(self):
        s, t = annotmon.new_state(), T0
        annotmon.step(s, t, va("timeout"))
        annotmon.step(s, t + 60, va("timeout"))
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
            self.assertTrue(annotmon.send_devops("Tutor Eval down (incident X)", "body"))
        worker, text = sw.call_args.args
        self.assertEqual(worker, "agentmail-bridge@gx10-645d")
        self.assertEqual(text, "mail:devops-agent Tutor Eval down (incident X)\nbody")


class RunTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dir = tempfile.TemporaryDirectory(dir=Path.home())
        self.path = Path(self.dir.name) / "annotmon_state.json"
        annotmon._inflight.clear()

    async def asyncTearDown(self):
        self.dir.cleanup()

    async def rounds(self, results, net=True, te=None):
        """Run the loop for len(results) rounds (Video Annotation results; Tutor Eval gives te or OK);
        returns the sent alerts and the uptime events."""
        results, sent, events = list(results), [], []
        te = list(te) if te else [annotmon.OK] * len(results)
        stop = asyncio.Event()

        def probe_va():
            kind = results.pop(0)
            if not results:
                stop.set()
            return kind, ""

        async def net_ok():
            return net

        senders = {to: (lambda to: lambda sub, txt: sent.append((to, sub)) or True)(to)
                   for to in ("johnny", "devops")}
        with mock.patch.object(annotmon, "ENABLED", True):
            await annotmon.run(stop, lambda e, **kw: events.append((e, kw.get("tool"))),
                               {"va": probe_va, "te": lambda: (te.pop(0), "")}, net_ok, senders,
                               self.path, interval=0)
        return sent, events

    async def test_restart_keeps_incident(self):
        sent, events = await self.rounds(["timeout", "timeout", "timeout"])
        self.assertEqual(events, [("annot_down", "va")])
        self.assertEqual(len(sent), 2)
        state = json.loads(self.path.read_text())
        self.assertEqual(state["tools"]["va"]["status"], "down")
        # A restart: the new process reads the state file and sends no new down alert.
        sent, events = await self.rounds(["timeout", annotmon.OK, annotmon.OK])
        self.assertEqual(events, [("annot_up", "va")])
        self.assertEqual(sorted(to for to, _ in sent), ["devops", "johnny"])
        self.assertTrue(all("up again" in sub for _, sub in sent))

    async def test_restart_keeps_ten_minute_alert_sent(self):
        sent, _ = await self.rounds(["timeout"] * 3, te=["timeout"] * 3)
        s = json.loads(self.path.read_text())
        for ts in s["tools"].values():  # as if the outage began 11 min ago
            ts["first_fail"] = ts["down_since"] = time.time() - 660
        self.path.write_text(json.dumps(s))
        sent, events = await self.rounds(["timeout"], te=["timeout"])
        self.assertEqual(sorted(events), [("annot_long", "te"), ("annot_long", "va")])
        self.assertEqual(len(sent), 2)  # combined
        sent, events = await self.rounds(["timeout"] * 2, te=["timeout"] * 2)
        self.assertEqual((sent, events), ([], []))

    async def test_v1_state_file_on_start(self):
        self.path.write_text(json.dumps(MigrationTests.V1_UP))
        sent, events = await self.rounds([annotmon.OK, annotmon.OK])
        self.assertEqual((sent, events), ([], []))
        self.assertEqual(json.loads(self.path.read_text())["version"], 2)

    async def test_runner_down_is_unknown(self):
        sent, events = await self.rounds(["timeout"] * 3, net=False, te=["timeout"] * 3)
        self.assertEqual((sent, events), ([], []))
        self.assertEqual(json.loads(self.path.read_text())["tools"]["va"]["status"], "up")

    async def test_no_overlap(self):
        release = threading.Event()
        state = annotmon.new_state()

        def hang():
            release.wait(5)
            return annotmon.OK, ""

        async def net_ok():
            return True

        good = lambda: (annotmon.OK, "")  # noqa: E731
        with mock.patch.object(annotmon, "DEADLINE", 0.1):
            await annotmon.check_once(state, 1.0, {"va": hang, "te": good}, net_ok)
            calls = mock.Mock(return_value=(annotmon.OK, ""))
            await annotmon.check_once(state, 2.0, {"va": calls, "te": good}, net_ok)
        calls.assert_not_called()  # the earlier probe still ran: no second request
        self.assertEqual(state["tools"]["va"]["status"], "down")
        self.assertEqual(state["tools"]["te"]["status"], "up")
        release.set()


if __name__ == "__main__":
    unittest.main()
