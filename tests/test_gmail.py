"""The gmail drafts tool: MIME, PKCE and state, token refresh, setup checks, no send path.

No network: urllib and rclone are replaced by fakes.

    .venv/bin/python -m unittest tests.test_gmail
"""

import base64
import email
import email.policy
import io
import json
import os
import re
import stat
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

from harness import gmail

ROOT = Path(__file__).resolve().parent.parent
CID = "123456789012-abc.apps.googleusercontent.com"


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Net:
    """Records requests; answers by URL."""

    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def __call__(self, req, timeout=None):
        self.calls.append(req)
        for key, ans in self.answers.items():
            if key in req.full_url:
                if isinstance(ans, Exception):
                    raise ans
                return FakeResp(json.dumps(ans).encode())
        raise AssertionError(f"unexpected request {req.get_method()} {req.full_url}")


def http_error(code, body):
    return urllib.error.HTTPError("u", code, "err", {}, io.BytesIO(json.dumps(body).encode()))


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for name, val in {"TOKEN_FILE": self.dir / "gmail_token.json",
                          "PENDING_FILE": self.dir / "gmail_pending.json"}.items():
            p = mock.patch.object(gmail, name, val)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(gmail, "_rclone_client", return_value=(CID, "sekret"))
        p.start()
        self.addCleanup(p.stop)

    def net(self, answers):
        n = Net(answers)
        p = mock.patch.object(gmail.urllib.request, "urlopen", n)
        p.start()
        self.addCleanup(p.stop)
        return n

    def token_file(self, **kw):
        data = {"client_id": CID, "client_secret": "sekret", "refresh_token": "R", "access_token": "A",
                "expiry": time.time() + 3600, "scope": gmail.SCOPE, "email": "me@example.com", **kw}
        gmail._save(gmail.TOKEN_FILE, data)


class MimeTests(Base):
    def parse(self, msg):
        return email.message_from_bytes(msg.as_bytes(), policy=email.policy.default)

    def test_utf8_subject_body_and_headers(self):
        msg = gmail.build_message(["a@b.com", "c@d.com"], "Grüße – 日本", "Héllo\n", cc=["e@f.com"], bcc=["g@h.com"])
        raw = msg.as_bytes()
        self.assertTrue(raw.isascii() or b"=?utf-8?" in raw)
        self.assertIn(b"=?utf-8?", raw.split(b"\n\n")[0])  # the subject is encoded in the header
        m = self.parse(msg)
        self.assertEqual(m["Subject"], "Grüße – 日本")
        self.assertEqual(m["To"], "a@b.com, c@d.com")
        self.assertEqual(m["Cc"], "e@f.com")
        self.assertEqual(m["Bcc"], "g@h.com")
        self.assertEqual(m.get_content(), "Héllo\n")

    def test_html_has_text_copy_and_attachments(self):
        f = self.dir / "chart.png"
        f.write_bytes(b"\x89PNG data")
        g = self.dir / "notes.bin"
        g.write_bytes(b"\x00\x01")
        m = self.parse(gmail.build_message(["a@b.com"], "S", "<p>Hi <b>you</b></p>", html=True, attach=[f, g]))
        self.assertEqual(m.get_content_type(), "multipart/mixed")
        alt = m.get_body(("plain",))
        self.assertIn("Hi you", alt.get_content())
        self.assertIn("<b>you</b>", m.get_body(("html",)).get_content())
        atts = {a.get_filename(): a for a in m.iter_attachments()}
        self.assertEqual(atts["chart.png"].get_content_type(), "image/png")
        self.assertEqual(atts["chart.png"].get_content(), b"\x89PNG data")
        self.assertEqual(atts["notes.bin"].get_content_type(), "application/octet-stream")

    def test_reply_headers(self):
        m = self.parse(gmail.build_message(["a@b.com"], "Re: x", "ok", in_reply_to="<id1@mail>"))
        self.assertEqual(m["In-Reply-To"], "<id1@mail>")
        self.assertEqual(m["References"], "<id1@mail>")


class SetupTests(Base):
    def test_start_saves_pkce_and_state_private(self):
        url = gmail.start(port=8765)
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        pend = json.loads(gmail.PENDING_FILE.read_text())
        self.assertEqual(stat.S_IMODE(os.stat(gmail.PENDING_FILE).st_mode), 0o600)
        self.assertEqual(q["client_id"], [CID])
        self.assertEqual(q["redirect_uri"], ["http://127.0.0.1:8765/"])
        self.assertEqual(q["scope"], [gmail.SCOPE])
        self.assertEqual(q["code_challenge_method"], ["S256"])
        self.assertEqual(q["state"], [pend["state"]])
        self.assertEqual(q["code_challenge"], [gmail._challenge(pend["verifier"])])
        self.assertNotIn(pend["verifier"], url)
        self.assertNotIn("sekret", url)
        self.assertTrue(43 <= len(pend["verifier"]) <= 128)

    def test_default_redirect_is_rclones(self):
        url = gmail.start()
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        self.assertEqual(q["redirect_uri"], ["http://127.0.0.1:53682/"])
        self.assertIn("project=123456789012", gmail._steps(url, CID))

    def test_challenge_is_rfc7636_s256(self):
        # The example of RFC 7636, appendix B.
        self.assertEqual(gmail._challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"),
                         "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM")

    def test_finish_with_url_exchanges_code_and_saves_token(self):
        gmail.start(port=8765)
        pend = json.loads(gmail.PENDING_FILE.read_text())
        n = self.net({gmail.TOKEN_URL: {"access_token": "A", "refresh_token": "R", "expires_in": 3599,
                                        "scope": gmail.SCOPE},
                      "/profile": {"emailAddress": "me@example.com"}})
        email_addr = gmail.finish(f"http://127.0.0.1:8765/?state={pend['state']}&code=4/abc&scope={gmail.SCOPE}")
        self.assertEqual(email_addr, "me@example.com")
        form = urllib.parse.parse_qs(n.calls[0].data.decode())
        self.assertEqual(form["code"], ["4/abc"])
        self.assertEqual(form["code_verifier"], [pend["verifier"]])
        self.assertEqual(form["redirect_uri"], ["http://127.0.0.1:8765/"])
        tok = json.loads(gmail.TOKEN_FILE.read_text())
        self.assertEqual(tok["refresh_token"], "R")
        self.assertEqual(tok["email"], "me@example.com")
        self.assertEqual(stat.S_IMODE(os.stat(gmail.TOKEN_FILE).st_mode), 0o600)
        self.assertFalse(gmail.PENDING_FILE.exists())

    def test_finish_refuses_wrong_state(self):
        gmail.start(port=8765)
        n = self.net({})
        with self.assertRaisesRegex(SystemExit, "state"):
            gmail.finish("http://127.0.0.1:8765/?state=forged&code=4/abc")
        self.assertEqual(n.calls, [])
        self.assertFalse(gmail.TOKEN_FILE.exists())

    def test_finish_refuses_without_setup_and_on_error(self):
        with self.assertRaisesRegex(SystemExit, "gmail setup"):
            gmail.finish("http://127.0.0.1:1/?state=x&code=y")
        gmail.start(port=8765)
        with self.assertRaisesRegex(SystemExit, "access_denied"):
            gmail.finish("http://127.0.0.1:8765/?error=access_denied&state=x")

    def test_finish_refuses_token_without_compose_scope(self):
        gmail.start(port=8765)
        state = json.loads(gmail.PENDING_FILE.read_text())["state"]
        self.net({gmail.TOKEN_URL: {"access_token": "A", "refresh_token": "R", "scope": "openid"}})
        with self.assertRaisesRegex(SystemExit, "scope"):
            gmail.finish(f"http://127.0.0.1:8765/?state={state}&code=c")
        self.assertFalse(gmail.TOKEN_FILE.exists())

    def test_client_file(self):
        f = self.dir / "client.json"
        f.write_text(json.dumps({"installed": {"client_id": "9-x.apps", "client_secret": "s2"}}))
        self.assertEqual(gmail.client(f), ("9-x.apps", "s2"))
        self.assertEqual(gmail.client(), (CID, "sekret"))


class TokenTests(Base):
    def test_valid_token_needs_no_request(self):
        self.token_file()
        self.net({})
        self.assertEqual(gmail.token(), "A")

    def test_refresh_when_expired_and_save(self):
        self.token_file(expiry=time.time() - 10)
        n = self.net({gmail.TOKEN_URL: {"access_token": "A2", "expires_in": 3600}})
        self.assertEqual(gmail.token(), "A2")
        form = urllib.parse.parse_qs(n.calls[0].data.decode())
        self.assertEqual(form["grant_type"], ["refresh_token"])
        self.assertEqual(form["refresh_token"], ["R"])
        tok = json.loads(gmail.TOKEN_FILE.read_text())
        self.assertEqual(tok["access_token"], "A2")
        self.assertEqual(tok["refresh_token"], "R")
        self.assertGreater(tok["expiry"], time.time() + 3000)

    def test_revoked_token_says_run_setup(self):
        self.token_file(expiry=0)
        self.net({gmail.TOKEN_URL: http_error(400, {"error": "invalid_grant"})})
        with self.assertRaisesRegex(SystemExit, "gmail setup.*7 days"):
            gmail.token()

    def test_no_token_refuses(self):
        n = self.net({})
        with self.assertRaisesRegex(SystemExit, "not set up"):
            gmail.create_draft(gmail.build_message(["a@b.com"], "S", "b"))
        self.assertEqual(n.calls, [])


class DraftTests(Base):
    def test_create_draft_posts_raw_to_drafts(self):
        self.token_file()
        n = self.net({"/drafts": {"id": "r-1", "message": {"id": "m1", "threadId": "t1"}}})
        d = gmail.create_draft(gmail.build_message(["a@b.com"], "Hi", "body"), thread_id="t1")
        req = n.calls[0]
        self.assertEqual((req.get_method(), req.full_url), ("POST", gmail.API + "/drafts"))
        self.assertEqual(req.get_header("Authorization"), "Bearer A")
        sent = json.loads(req.data)
        self.assertEqual(sent["message"]["threadId"], "t1")
        self.assertIn(b"Subject: Hi", base64.urlsafe_b64decode(sent["message"]["raw"]))
        self.assertEqual(gmail.draft_link(d), "https://mail.google.com/mail/u/me@example.com/#drafts?compose=m1")

    def test_big_draft_uses_upload(self):
        self.token_file()
        n = self.net({"/drafts": {"id": "r-2", "message": {"id": "m2"}}})
        with mock.patch.object(gmail, "JSON_LIMIT", 10):
            gmail.create_draft(gmail.build_message(["a@b.com"], "Hi", "body"))
        self.assertEqual(n.calls[0].full_url, gmail.UPLOAD + "/drafts?uploadType=multipart")
        self.assertIn(b"message/rfc822", n.calls[0].data)

    def test_list_and_delete(self):
        self.token_file()
        n = self.net({"/drafts?maxResults": {"drafts": [{"id": "r-1"}]},
                      "/drafts/r-1?format": {"message": {"payload": {"headers": [
                          {"name": "To", "value": "a@b.com"}, {"name": "Subject", "value": "Hi"}]}}},
                      "/drafts/r-9": {}})
        self.assertEqual(gmail.list_drafts(5), [{"id": "r-1", "to": "a@b.com", "subject": "Hi"}])
        gmail.delete_draft("r-9")
        self.assertEqual(n.calls[-1].get_method(), "DELETE")

    def test_other_endpoints_refused(self):
        self.token_file()
        n = self.net({})
        for path in ["/messages/send", "/drafts/send", "/drafts/../messages/send", "/messages", "/threads/x"]:
            with self.assertRaisesRegex(SystemExit, "refused"):
                gmail._api("POST", path, {})
        self.assertEqual(n.calls, [])

    def test_drafts_send_refused(self):
        self.token_file()
        n = self.net({})
        with self.assertRaisesRegex(SystemExit, "refused"):
            gmail._api("POST", "/drafts/send", {"id": "r-1"})
        self.assertEqual(n.calls, [])

    def test_service_disabled_gives_console_link(self):
        self.token_file()
        self.net({"/profile": http_error(403, {"error": {"status": "PERMISSION_DENIED",
                                                         "details": [{"reason": "SERVICE_DISABLED"}]}})})
        with self.assertRaisesRegex(SystemExit, "gmail.googleapis.com\\?project=123456789012"):
            gmail._api("GET", "/profile")


class CheckTests(Base):
    def test_missing_token_lists_steps(self):
        (p,) = gmail.check()
        self.assertIn("token: missing", p)
        self.assertIn("apis/library/gmail.googleapis.com?project=123456789012", p)
        self.assertIn("gmail setup", p)

    def test_missing_client(self):
        with mock.patch.object(gmail, "_rclone_client", side_effect=SystemExit("no OAuth client")):
            self.assertEqual(gmail.check(), ["no OAuth client"])

    def test_wrong_scope(self):
        self.token_file(scope="openid")
        self.assertIn("scope", gmail.check()[0])

    def test_ok(self):
        self.token_file()
        self.net({"/profile": {"emailAddress": "me@example.com"}})
        self.assertEqual(gmail.check(), [])


class NoSendTests(unittest.TestCase):
    def test_no_send_endpoint_in_code(self):
        src = (ROOT / "harness" / "gmail.py").read_text()
        code = src.split('"""', 2)[2]  # without the module docstring
        self.assertIsNone(re.search(r"/send\b", code), "a send endpoint in harness/gmail.py")
        self.assertIsNone(re.search(r"/messages\b", code), "a messages endpoint in harness/gmail.py")
        self.assertNotIn("gmail.send", code)
        self.assertNotIn("smtp", code.lower().replace("email.policy", ""))
        self.assertTrue(gmail.ALLOWED.match("/drafts/r-1"))
        self.assertFalse(gmail.ALLOWED.match("/messages/send"))


if __name__ == "__main__":
    unittest.main()
