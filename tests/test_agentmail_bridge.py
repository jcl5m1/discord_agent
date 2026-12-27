"""agentmail-bridge (#2317): worklog <-> agent-mail relay, with a temp mail root and a fake wl.

    .venv/bin/python -m unittest tests.test_agentmail_bridge
"""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from harness import agentmail_bridge as amb

BRIDGE = "agentmail-bridge@testhost"
ME = "ci-remotesupportlivekit@gx10-645d"


class FakeWl:
    """Records `wl` calls; `wait` returns queued text; `send` to an unknown agent fails."""

    def __init__(self, known=(ME, "beacon@gx10-645d")):
        self.calls = []
        self.known = set(known)
        self.waits = []
        self.down = False

    def __call__(self, argv, timeout):
        if self.down:
            raise OSError("connection refused")
        self.calls.append(list(argv))
        if argv[0] == "send":
            if argv[1] not in self.known:
                return False, f"no agent {argv[1]} (see `wl status`)"
            return True, f"sent to {argv[1]}"
        if argv[0] == "wait":
            return True, (self.waits.pop(0) if self.waits else "(no unread messages)") + "\n" + amb.WAIT_NOTE
        return True, "registered"

    def sends(self):
        return [c for c in self.calls if c[0] == "send"]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root = base / "agent-mail"
        (self.root / "mail" / "state").mkdir(parents=True)
        (self.root / "registered-agents").mkdir()
        for name in ("ml-engineer-1", "beacon"):
            (self.root / "registered-agents" / f"{name}.json").write_text(json.dumps({"name": name}))
        self.wl = FakeWl()
        self.bridge = amb.Bridge(root=self.root, state_dir=base / "state", worker=BRIDGE, wl=self.wl)
        self.bridge.register()

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, headers: dict, body: str = "hello", name: str | None = None) -> Path:
        h = {"Sub": "a question", "From": "ml-engineer-1", "To": "worklog", "Date": "2026-12-27T10:00:00Z",
             "Message-ID": name or f"id-{len(os.listdir(self.root / 'mail'))}"}
        h.update(headers)
        text = "".join(f"{k}: {v}\n" for k, v in h.items() if v is not None) + "\n" + body
        p = self.root / "mail" / f"{h['Message-ID']}.eml"
        p.write_text(text)
        return p

    def box(self, kind):
        return sorted(p.name for p in (self.root / "mail" / "state" / kind / "worklog").iterdir())

    def top_mail(self):
        return [amb.parse_eml(p.read_bytes()) for p in sorted((self.root / "mail").glob("*.eml"))]


class Register(Base):
    def test_record_dirs_and_worker(self):
        rec = json.loads((self.root / "registered-agents" / "worklog.json").read_text())
        self.assertEqual(rec["name"], "worklog")
        for k in ("schema_version", "display_name", "status", "description"):
            self.assertIn(k, rec)
        for kind in ("claimed", "done", "failed"):
            self.assertTrue((self.root / "mail" / "state" / kind / "worklog").is_dir())
        self.assertEqual(self.wl.calls[0][0], "register")
        self.assertIn(BRIDGE, self.wl.calls[0])


class MailToWorklog(Base):
    def test_worklog_to_header_and_task(self):
        self.put({"Worklog-To": ME, "Worklog-Task": "2317"}, "line one\nline two", name="m1")
        self.assertEqual(self.bridge.scan(), 1)
        (send,) = self.wl.sends()
        self.assertEqual(send[1], ME)
        self.assertTrue(send[2].startswith("[agent-mail from ml-engineer-1, Message-ID <m1>] Sub: a question"))
        self.assertIn("line one\nline two", send[2])
        self.assertIn(f'wl send {BRIDGE} "mail:ml-engineer-1 re:m1"', send[2])
        self.assertEqual(send[3:5], ["--task", "2317"])
        self.assertEqual(send[-2:], ["--as", BRIDGE])
        self.assertEqual(self.box("done"), ["m1.eml"])
        self.assertEqual(self.box("claimed"), [])

    def test_body_to_line_and_subject_forms(self):
        self.put({}, f"To: {ME}\nthe body", name="b1")
        self.put({"Sub": f"[{ME}] hi"}, "x", name="s1")
        self.bridge.scan()
        sends = self.wl.sends()
        self.assertEqual([s[1] for s in sends], [ME, ME])
        self.assertNotIn(f"To: {ME}", sends[0][2])

    def test_other_recipients_untouched(self):
        p = self.put({"To": "beacon", "Worklog-To": ME}, name="o1")
        self.assertEqual(self.bridge.scan(), 0)
        self.assertTrue(p.exists())
        self.assertEqual(self.wl.sends(), [])

    def test_no_worker_fails_with_reason(self):
        self.put({}, "no target", name="n1")
        self.bridge.scan()
        self.assertEqual(self.box("failed"), ["n1.eml", "n1.reason.txt"])
        reason = (self.root / "mail/state/failed/worklog/n1.reason.txt").read_text()
        self.assertIn("Worklog-To", reason)

    def test_unknown_worker_fails(self):
        self.put({"Worklog-To": "nobody@x"}, name="u1")
        self.bridge.scan()
        self.assertIn("u1.eml", self.box("failed"))

    def test_loop_from_worklog_refused(self):
        self.put({"From": "worklog", "Worklog-To": ME}, name="l1")
        self.bridge.scan()
        self.assertEqual(self.wl.sends(), [])
        self.assertIn("l1.eml", self.box("failed"))

    def test_size_limit(self):
        self.put({"Worklog-To": ME}, "x" * (amb.MAX_BYTES + 10), name="big")
        self.bridge.scan()
        self.assertEqual(self.wl.sends(), [])
        self.assertIn("big.eml", self.box("failed"))

    def test_missing_header(self):
        self.put({"Worklog-To": ME, "Date": None}, name="nd")
        self.bridge.scan()
        self.assertIn("nd.eml", self.box("failed"))

    def test_ack_receipt(self):
        self.put({"Worklog-To": ME, "Ack": "receipt"}, name="a1")
        self.bridge.scan()
        (r,) = self.top_mail()
        self.assertEqual((r.get("From"), r.get("To"), r.get("In-Reply-To")), ("worklog", "ml-engineer-1", "a1"))
        self.assertEqual(r.get("Auto-Submitted"), "auto-replied")
        self.assertEqual(r.get("Worklog-From"), ME)
        self.assertEqual(r.get("Sub"), "Re: a question")

    def test_no_receipt_for_auto_submitted(self):
        self.put({"Worklog-To": ME, "Ack": "receipt", "Auto-Submitted": "auto-replied"}, name="a2")
        self.bridge.scan()
        self.assertEqual(self.top_mail(), [])

    def test_harness_down_keeps_claim_then_recovers_once(self):
        self.put({"Worklog-To": ME}, name="d1")
        self.wl.down = True
        self.bridge.scan()
        self.assertEqual(self.box("claimed"), ["d1.eml"])
        self.wl.down = False
        self.bridge.recover()
        self.assertEqual(len(self.wl.sends()), 1)
        self.assertEqual(self.box("done"), ["d1.eml"])

    def test_restart_after_send_does_not_resend(self):
        self.put({"Worklog-To": ME}, name="r1")
        self.bridge.scan()
        # A crash between `wl send` and the move to done/: the mail is back in claimed/.
        os.rename(self.root / "mail/state/done/worklog/r1.eml", self.root / "mail/state/claimed/worklog/r1.eml")
        again = amb.Bridge(root=self.root, state_dir=self.bridge.state_dir, worker=BRIDGE, wl=self.wl)
        again.recover()
        self.assertEqual(len(self.wl.sends()), 1)
        self.assertEqual(self.box("done"), ["r1.eml"])

    def test_reply_routes_to_original_sender(self):
        self.bridge.handle_wl(ME, None, "mail:ml-engineer-1 Deploy question\nCan you check?")
        (out,) = self.top_mail()
        self.put({"In-Reply-To": out.get("Message-ID"), "Sub": "Re: Deploy question"}, "yes", name="rep")
        self.bridge.scan()
        self.assertEqual(self.wl.sends()[-1][1], ME)

    def test_hand_written_mail_route(self):
        # A mail From: worklog written by hand with Worklog-From, addressed to another agent: learn, don't claim.
        p = self.put({"From": "worklog", "To": "ml-engineer-1", "Worklog-From": ME}, name="hand")
        self.bridge.scan()
        self.assertTrue(p.exists())
        os.rename(p, self.root / "mail" / "state" / "done" / "worklog" / "x")  # the other agent took it
        self.put({"In-Reply-To": "hand"}, "reply", name="rep2")
        self.bridge.scan()
        self.assertEqual(self.wl.sends()[-1][1], ME)

    def test_route_from_other_agents_state_dirs(self):
        d = self.root / "mail" / "state" / "done" / "ml-engineer-1"
        d.mkdir(parents=True)
        (d / "h2.eml").write_text(f"Sub: s\nFrom: worklog\nTo: ml-engineer-1\nDate: x\nMessage-ID: h2\n"
                                  f"Worklog-From: {ME}\n\nbody\n")
        self.bridge.learn_state_dirs()
        self.assertEqual(self.bridge.state.route("h2")["worker"], ME)

    def test_learn_route_from_other_process_is_seen(self):
        other = amb.State(self.bridge.state_dir / "state.json")
        other.add_route("seed", ME, "ml-engineer-1", "s")
        self.put({"In-Reply-To": "seed"}, name="rs")
        self.bridge.scan()
        self.assertEqual(self.wl.sends()[-1][1], ME)
        self.bridge.state.mark_relayed("zz")  # a later save keeps the other process's route
        self.assertIn("seed", json.loads((self.bridge.state_dir / "state.json").read_text())["routes"])

    def test_long_body_cut(self):
        self.put({"Worklog-To": ME}, "y" * 40000, name="long")
        self.bridge.scan()
        self.assertLessEqual(len(self.wl.sends()[0][2]), 20000)
        self.assertIn("cut", self.wl.sends()[0][2])


class WorklogToMail(Base):
    def test_basic_mail(self):
        self.bridge.handle_wl(ME, 2317, "mail:beacon [test] worklog bridge\nThis is a bridge test.")
        (m,) = self.top_mail()
        self.assertEqual((m.get("From"), m.get("To"), m.get("Sub")), ("worklog", "beacon", "[test] worklog bridge"))
        self.assertEqual(m.get("Worklog-From"), ME)
        self.assertEqual(m.get("Worklog-Task"), "2317")
        self.assertEqual(m.body.strip(), "This is a bridge test.")
        p = next((self.root / "mail").glob("*.eml"))
        self.assertEqual(p.stat().st_mode & 0o777, 0o644)
        self.assertEqual(p.name, m.get("Message-ID") + ".eml")
        self.assertEqual(list((self.bridge.state_dir / "tmp").glob("*.tmp")), [])

    def test_reply_with_re_and_no_mailbox(self):
        self.put({"Worklog-To": ME, "Sub": "status?"}, name="q1")
        self.bridge.scan()
        self.bridge.handle_wl(ME, None, "mail: re:q1\nAll good.")
        (m,) = self.top_mail()
        self.assertEqual((m.get("To"), m.get("In-Reply-To"), m.get("Sub")), ("ml-engineer-1", "q1", "Re: status?"))

    def test_re_on_second_line(self):
        self.bridge.handle_wl(ME, None, "mail:beacon\nre:abc-1\nbody")
        (m,) = self.top_mail()
        self.assertEqual(m.get("In-Reply-To"), "abc-1")
        self.assertEqual(m.body.strip(), "body")

    def test_unknown_mailbox_replies_error(self):
        self.bridge.handle_wl(ME, None, "mail:nobody hi\nbody")
        self.assertEqual(self.top_mail(), [])
        (s,) = self.wl.sends()
        self.assertEqual(s[1], ME)
        self.assertIn("no registered mailbox 'nobody'", s[2])
        self.assertIn("beacon", s[2])

    def test_mailbox_worklog_refused(self):
        self.bridge.handle_wl(ME, None, "mail:worklog x\nbody")
        self.assertEqual(self.top_mail(), [])
        self.assertIn("loop", self.wl.sends()[0][2])

    def test_ignored_messages(self):
        self.bridge.handle_wl(ME, None, "just chatting")
        self.bridge.handle_wl(BRIDGE, None, "mail:beacon x\nbody")
        self.bridge.handle_wl("harness@gx10-645d", None, "mail:beacon x\nbody")
        self.assertEqual(self.top_mail(), [])
        self.assertEqual(self.wl.sends(), [])

    def test_header_injection_blocked(self):
        self.bridge.handle_wl(ME, None, "mail:beacon re:ok\nbody")
        self.bridge.handle_wl(ME, None, "mail:beacon re:bad\rTo:x\nbody")
        for m in self.top_mail():
            self.assertEqual(m.get("To"), "beacon")

    def test_wait_output_parsing_and_spool(self):
        self.wl.waits.append(f"[12-27 10:35] {ME} re #2317: mail:beacon hi\nline 2\n"
                             f"[12-27 10:36] someone@x: hello all")
        self.bridge.wait_once(1)
        (m,) = self.top_mail()
        self.assertEqual(m.body.strip(), "line 2")
        self.assertEqual(m.get("Worklog-Task"), "2317")
        self.assertEqual(list(self.bridge.spool.glob("*")), [])

    def test_spool_survives_crash(self):
        amb.atomic_write(self.bridge.spool / "1.txt", f"[12-27 10:35] {ME}: mail:beacon s\nb".encode(),
                         self.bridge.tmp)
        self.bridge.process_spool()
        self.assertEqual(len(self.top_mail()), 1)

    def test_parse_messages(self):
        out = amb.parse_wl_messages("(no unread messages)\n" + amb.WAIT_NOTE)
        self.assertEqual(out, [])
        out = amb.parse_wl_messages("[01-02 03:04] a@b: x\ny\n[01-02 03:05] c@d re #7: z")
        self.assertEqual(out, [("a@b", None, "x\ny"), ("c@d", 7, "z")])


class Api(Base):
    def test_send_mail_api_requires_registered(self):
        with self.assertRaises(ValueError):
            amb.send_mail("nobody", "s", "b", root=self.root, tmp_dir=self.bridge.tmp)
        mid = amb.send_mail("beacon", "s", "b", worklog_from=ME, root=self.root, tmp_dir=self.bridge.tmp)
        (m,) = self.top_mail()
        self.assertEqual(m.get("Message-ID"), mid)
        self.assertEqual(m.get("Worklog-From"), ME)

    def test_send_mail_default_worklog_from(self):
        os.environ.pop("WORKLOG_WORKER", None)
        amb.send_mail("beacon", "s", "b", root=self.root, tmp_dir=self.bridge.tmp)
        self.assertTrue(self.top_mail()[0].get("Worklog-From").startswith("agentmail-bridge@"))

    def test_send_worklog_api(self):
        ok, _ = amb.send_worklog(ME, "hi", 5, as_=BRIDGE, wl=self.wl)
        self.assertTrue(ok)
        self.assertEqual(self.wl.calls[-1], ["send", ME, "hi", "--task", "5", "--as", BRIDGE])


class HttpWl(unittest.TestCase):
    def test_worker_field_is_the_as_name(self):
        import io
        from unittest import mock
        seen = {}

        def fake_urlopen(req, timeout):
            seen.update(json.loads(req.data))
            return io.BytesIO(b'{"ok": true, "text": "x"}')

        with mock.patch.dict(os.environ, {"WORKLOG_TOKEN": "t"}), \
                mock.patch.object(amb.urllib.request, "urlopen", fake_urlopen):
            self.assertEqual(amb.http_wl(["wait", "--timeout", "5", "--as", BRIDGE]), (True, "x"))
        self.assertEqual(seen["worker"], BRIDGE)


class Watch(Base):
    def test_inotify_event(self):
        w = amb.Inotify(self.root / "mail")
        self.assertFalse(w.wait(0.05))
        self.put({"Worklog-To": ME}, name="ev")
        self.assertTrue(w.wait(1.0))


if __name__ == "__main__":
    unittest.main()
