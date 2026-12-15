"""Write Gmail drafts for the owner. This tool never sends email.

  gmail check                                  # what setup is missing
  gmail setup [--client-file F] [--listen]     # prints the consent URL and the steps
  gmail setup --finish '<redirect URL or code>'
  gmail draft --to a@b --subject S (--body TEXT | --body-file F|-) [--cc ..] [--bcc ..]
              [--html] [--attach FILE ...] [--reply-to-thread ID [--in-reply-to '<message-id>']]
  gmail drafts [--max N]                       # recent drafts: id, to, subject
  gmail delete-draft ID

The owner reviews each draft in Gmail and sends it there. This module has only
these Gmail API calls: users.getProfile, users.drafts.create, list, get, update
and delete. It has no send call, and _request refuses every other endpoint.

Scope: https://www.googleapis.com/auth/gmail.compose. Google has no scope for
"drafts only"; gmail.compose also permits send, but this tool has no code for it.

OAuth client: by default the one of the rclone remote GDOC_REMOTE (the gdoc
client, from the owner's own Google Cloud project); --client-file takes a client
JSON from the Cloud console instead. The project needs the Gmail API enabled.

Sign-in is the installed-app flow with PKCE and a loopback redirect
(http://127.0.0.1:<port>). The owner can be on a phone: after consent the browser
shows a failed page at http://127.0.0.1:<port>/?state=...&code=...; the owner
copies that full URL and it goes to `gmail setup --finish`. The code in it works
once, only with the PKCE verifier on this machine, and only for some minutes.
At this machine's desktop, `gmail setup --listen` receives the redirect itself.

Files (mode 0600, never in the repo; GMAIL_CONFIG_DIR, default ~/.config/discord-agent):
gmail_token.json (the refresh token, refreshed automatically) and
gmail_pending.json (the PKCE verifier and state of an unfinished setup).
"""
from __future__ import annotations

import argparse
import base64
import configparser
import hashlib
import http.server
import json
import mimetypes
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

from . import config, happy_eyeballs

happy_eyeballs.install()  # no IPv6 route: IPv4 after 0.25 s, not minutes (#1627)

SCOPE = "https://www.googleapis.com/auth/gmail.compose"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://gmail.googleapis.com/gmail/v1/users/me"
UPLOAD = "https://gmail.googleapis.com/upload/gmail/v1/users/me"
# The only Gmail API paths this tool may call (after /users/me). No send, no messages, no threads.
ALLOWED = re.compile(r"^/(profile|drafts|drafts/(?!send$)[\w-]+)$")  # drafts.send is refused
REMOTE = config.GDOC_REMOTE
DIR = Path(os.path.expanduser(os.environ.get("GMAIL_CONFIG_DIR", "") or "~/.config/discord-agent"))
TOKEN_FILE = DIR / "gmail_token.json"
PENDING_FILE = DIR / "gmail_pending.json"
PENDING_MAX_AGE = 24 * 3600
# rclone's own redirect (http://127.0.0.1:53682/): a "Web application" client made for rclone has it registered;
# a "Desktop app" client accepts any loopback port.
PORT = 53682
JSON_LIMIT = 4 * 1024 * 1024  # bigger messages go through the upload endpoint (up to 35 MB)
SETUP_HINT = "See README: Gmail drafts (`gmail`)."


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    s = sub.add_parser("setup")
    s.add_argument("--finish", metavar="URL_OR_CODE", help="the full http://127.0.0.1 URL after consent, or its code")
    s.add_argument("--client-file", type=Path, help="an OAuth client JSON (default: the client of the rclone remote)")
    s.add_argument("--listen", action="store_true", help="wait for the redirect on this machine (desktop only)")
    d = sub.add_parser("draft")
    d.add_argument("--to", action="append", required=True)
    d.add_argument("--cc", action="append", default=[])
    d.add_argument("--bcc", action="append", default=[])
    d.add_argument("--subject", required=True)
    b = d.add_mutually_exclusive_group(required=True)
    b.add_argument("--body")
    b.add_argument("--body-file", help="a file with the body, or - for stdin")
    d.add_argument("--html", action="store_true", help="the body is HTML (a plain-text copy is added)")
    d.add_argument("--attach", action="append", default=[], type=Path)
    d.add_argument("--reply-to-thread", metavar="THREAD_ID")
    d.add_argument("--in-reply-to", metavar="MESSAGE_ID", help="the Message-ID header of the mail to answer")
    ls = sub.add_parser("drafts")
    ls.add_argument("--max", type=int, default=10)
    rm = sub.add_parser("delete-draft")
    rm.add_argument("id")
    a = ap.parse_args(argv)

    if a.cmd == "check":
        problems = check()
        tok = _load(TOKEN_FILE) or {}
        print("\n".join(problems) if problems else f"ok: Gmail drafts work for {tok.get('email', 'the owner')}")
        raise SystemExit(1 if problems else 0)
    if a.cmd == "setup":
        if a.finish:
            email = finish(a.finish)
            print(f"ok: Gmail drafts are set up for {email}. Token: {TOKEN_FILE} (mode 0600).")
        else:
            url = start(a.client_file, listen=a.listen)
            if not a.listen:
                print(_steps(url, client(a.client_file)[0]))
        return
    if a.cmd == "draft":
        body = a.body if a.body is not None else (
            sys.stdin.read() if a.body_file == "-" else Path(a.body_file).read_text(encoding="utf-8"))
        msg = build_message(a.to, a.subject, body, cc=a.cc, bcc=a.bcc, html=a.html, attach=a.attach,
                            in_reply_to=a.in_reply_to)
        d = create_draft(msg, a.reply_to_thread)
        print(f"draft {d['id']} created (not sent): {draft_link(d)}")
        print(f"all drafts: {_mail_base()}#drafts")
    elif a.cmd == "drafts":
        for d in list_drafts(a.max):
            print(f"{d['id']}  to: {d['to']}  subject: {d['subject']}")
    else:
        delete_draft(a.id)
        print(f"draft {a.id} deleted")


# --- setup -----------------------------------------------------------------------------------------

def client(client_file: Path | None = None) -> tuple[str, str]:
    """(client_id, client_secret): from --client-file, else the token file, else the rclone remote."""
    if client_file:
        data = json.loads(client_file.read_text())
        c = data.get("installed") or data.get("web") or data
        return c["client_id"], c.get("client_secret", "")
    tok = _load(TOKEN_FILE)
    if tok and tok.get("client_id"):
        return tok["client_id"], tok.get("client_secret", "")
    return _rclone_client()


def _rclone_client() -> tuple[str, str]:
    try:
        out = subprocess.run(["rclone", "config", "show", REMOTE], check=True, capture_output=True, text=True).stdout
    except (OSError, subprocess.CalledProcessError) as e:
        raise SystemExit(f"no OAuth client: the rclone remote {REMOTE!r} cannot be read ({e}). "
                         f"Use --client-file with a client JSON from the Cloud console. {SETUP_HINT}")
    cp = configparser.ConfigParser(interpolation=None)
    cp.read_string(out)
    sec = cp[cp.sections()[0]] if cp.sections() else {}
    cid, secret = sec.get("client_id", ""), sec.get("client_secret", "")
    if not cid:
        raise SystemExit(f"the rclone remote {REMOTE!r} has no client_id of its own (it uses rclone's client). "
                         f"Make an OAuth client (Desktop app) and use --client-file. {SETUP_HINT}")
    return cid, secret


def start(client_file: Path | None = None, listen: bool = False, port: int | None = None) -> str:
    """Make a PKCE verifier and state, keep them in PENDING_FILE, and return the consent URL."""
    cid, secret = client(client_file)
    port = port or PORT
    verifier = secrets.token_urlsafe(64)  # 86 characters, in the 43..128 that RFC 7636 allows
    state = secrets.token_urlsafe(24)
    redirect = f"http://127.0.0.1:{port}/"
    _save(PENDING_FILE, {"verifier": verifier, "state": state, "redirect_uri": redirect,
                         "client_id": cid, "client_secret": secret, "created": time.time()})
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": cid, "redirect_uri": redirect, "response_type": "code", "scope": SCOPE,
        "access_type": "offline", "prompt": "consent", "state": state,
        "code_challenge": _challenge(verifier), "code_challenge_method": "S256"})
    if listen:
        print(f"Open this URL in a browser on this machine and approve:\n{url}\nWaiting on {redirect} ...", flush=True)
        email = finish(_wait_for_redirect(port))
        print(f"ok: Gmail drafts are set up for {email}. Token: {TOKEN_FILE} (mode 0600).")
    return url


def _steps(url: str, cid: str) -> str:
    return f"""Gmail drafts setup. Do these steps (the phone is fine):

0. One time, in the Google Cloud console of the OAuth client's project:
   a. Enable the Gmail API: {_console('apis/library/gmail.googleapis.com', cid)}
   b. Add the scope {SCOPE}: {_console('auth/scopes', cid)}
   c. If the app is in Testing, add your account as a test user (Testing tokens expire after 7 days;
      "Publish app" stops that): {_console('auth/audience', cid)}
1. Open this URL and sign in with the Google account that gets the drafts:
{url}
2. If Google shows "Google hasn't verified this app", select Advanced, then "Go to ... (unsafe)".
   It is your own OAuth client.
3. Approve "Manage drafts and send emails" (the gmail.compose scope; this tool only writes drafts).
4. The browser then shows an error page ("This site can't be reached") at http://127.0.0.1:...
   That is correct. Copy the full address of that page (it starts with http://127.0.0.1).
5. Give the address to the agent, or run on this machine:
   gmail setup --finish '<the address>'
   Do it within some minutes: the code in it expires soon and works one time.
6. Run `gmail check`. It must say "ok".

If Google says "Access blocked" or "Error 403: access_denied", add your account as a test user
on the OAuth consent screen (or publish the app), then start again with `gmail setup`."""


def finish(answer: str) -> str:
    """Exchange the code from the redirect URL (or the bare code) for a token. Returns the account email."""
    pending = _load(PENDING_FILE)
    if not pending:
        raise SystemExit("no unfinished setup: run `gmail setup` first, then use --finish with the new URL")
    if time.time() - pending.get("created", 0) > PENDING_MAX_AGE:
        raise SystemExit("the setup is older than 24 hours: run `gmail setup` again")
    answer = answer.strip()
    if "://" in answer or answer.startswith("?") or "code=" in answer:
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(answer).query or answer.lstrip("?"))
        if "error" in q:
            raise SystemExit(f"Google did not give access: {q['error'][0]}. {_access_denied_hint()}")
        if q.get("state", [""])[0] != pending["state"]:
            raise SystemExit("the state in the URL is not the one of this setup (an old or a different URL): "
                             "use the URL of the last `gmail setup`, or run `gmail setup` again")
        code = q.get("code", [""])[0]
    else:
        code = answer
    if not code:
        raise SystemExit("no code in the URL: copy the full http://127.0.0.1 address after you approve")
    tok = _post_token({"grant_type": "authorization_code", "code": code, "code_verifier": pending["verifier"],
                       "redirect_uri": pending["redirect_uri"], "client_id": pending["client_id"],
                       "client_secret": pending["client_secret"]})
    if SCOPE not in tok.get("scope", "").split():
        raise SystemExit(f"the token does not have the scope {SCOPE} (granted: {tok.get('scope', '')!r}). "
                         "Run `gmail setup` again and approve the Gmail permission.")
    if not tok.get("refresh_token"):
        raise SystemExit("Google gave no refresh token: run `gmail setup` again")
    data = {"client_id": pending["client_id"], "client_secret": pending["client_secret"],
            "refresh_token": tok["refresh_token"], "access_token": tok["access_token"],
            "expiry": time.time() + int(tok.get("expires_in", 3600)), "scope": tok["scope"], "created": time.time()}
    _save(TOKEN_FILE, data)
    PENDING_FILE.unlink(missing_ok=True)
    try:
        data["email"] = _api("GET", "/profile").get("emailAddress", "")
        _save(TOKEN_FILE, data)
    except SystemExit as e:  # the token is good; the Gmail API may still be off
        print(f"note: {e}", file=sys.stderr)
    return data.get("email") or "the account"


def _wait_for_redirect(port: int, timeout: float = 600) -> str:
    got: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            got.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Gmail drafts: received. You can close this page.")

        def log_message(self, *args):
            pass

    with http.server.HTTPServer(("127.0.0.1", port), Handler) as srv:
        srv.timeout = 5
        end = time.time() + timeout
        while not got and time.time() < end:
            srv.handle_request()
    if not got:
        raise SystemExit("no redirect came in 10 minutes: run `gmail setup` again")
    return f"http://127.0.0.1:{port}{got[0]}"


def _challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()



def _project(cid: str) -> str:
    return cid.split("-", 1)[0] if cid.split("-", 1)[0].isdigit() else ""


def _console(page: str, cid: str) -> str:
    p = _project(cid)
    return f"https://console.cloud.google.com/{page}" + (f"?project={p}" if p else "")


def _access_denied_hint() -> str:
    try:
        cid = client()[0]
    except SystemExit:
        cid = ""
    return ("If the consent screen is in Testing, add your account as a test user at "
            f"{_console('auth/audience', cid)}, then run `gmail setup` again.")


# --- token -----------------------------------------------------------------------------------------

def token() -> str:
    """A valid access token; refreshes it (and saves it) when it is near expiry."""
    tok = _load(TOKEN_FILE)
    if not tok or not tok.get("refresh_token"):
        raise SystemExit(f"Gmail is not set up (no {TOKEN_FILE}): run `gmail setup`. {SETUP_HINT}")
    if tok.get("access_token") and tok.get("expiry", 0) > time.time() + 60:
        return tok["access_token"]
    new = _post_token({"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                       "client_id": tok["client_id"], "client_secret": tok.get("client_secret", "")})
    tok.update(access_token=new["access_token"], expiry=time.time() + int(new.get("expires_in", 3600)))
    if new.get("refresh_token"):
        tok["refresh_token"] = new["refresh_token"]
    _save(TOKEN_FILE, tok)
    return tok["access_token"]


def _post_token(form: dict) -> dict:
    req = urllib.request.Request(TOKEN_URL, data=urllib.parse.urlencode(form).encode(), method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read())
        except ValueError:
            err = {}
        code, desc = err.get("error", f"HTTP {e.code}"), err.get("error_description", "")
        if code == "invalid_grant" and form["grant_type"] == "refresh_token":
            raise SystemExit("the Gmail token is expired or revoked: run `gmail setup` again. (Tokens of an OAuth "
                             "app in Testing expire after 7 days; publish the app to In production to stop "
                             f"that.) {SETUP_HINT}") from e
        raise SystemExit(f"Google token request failed: {code} {desc}".strip()) from e


def _load(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _save(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


# --- drafts ----------------------------------------------------------------------------------------

def build_message(to: list[str], subject: str, body: str, cc: list[str] = (), bcc: list[str] = (),
                  html: bool = False, attach: list[Path] = (), in_reply_to: str | None = None) -> EmailMessage:
    msg = EmailMessage()
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    if bcc:
        msg["Bcc"] = ", ".join(bcc)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid()
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    if html:
        msg.set_content(_text_of(body))
        msg.add_alternative(body, subtype="html")
    else:
        msg.set_content(body)
    for path in attach:
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        main, sub = ctype.split("/", 1)
        msg.add_attachment(path.read_bytes(), maintype=main, subtype=sub, filename=path.name)
    return msg


def _text_of(html: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?</\1>", "", html)
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</h\d>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    import html as html_mod
    return re.sub(r"\n{3,}", "\n\n", html_mod.unescape(text)).strip() + "\n"


def create_draft(msg: EmailMessage, thread_id: str | None = None) -> dict:
    raw = msg.as_bytes()
    message: dict = {"threadId": thread_id} if thread_id else {}
    if len(raw) <= JSON_LIMIT:
        message["raw"] = base64.urlsafe_b64encode(raw).decode()
        return _api("POST", "/drafts", {"message": message})
    boundary = uuid.uuid4().hex
    data = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
            f"{json.dumps({'message': message})}\r\n--{boundary}\r\nContent-Type: message/rfc822\r\n\r\n").encode()
    data += raw + f"\r\n--{boundary}--\r\n".encode()
    return _request("POST", "/drafts", data, f"multipart/related; boundary={boundary}", upload=True)


def list_drafts(limit: int = 10) -> list[dict]:
    out = []
    for d in _api("GET", f"/drafts?maxResults={int(limit)}").get("drafts", []):
        full = _api("GET", f"/drafts/{d['id']}?format=metadata&metadataHeaders=To&metadataHeaders=Subject")
        heads = {h["name"].lower(): h["value"] for h in full.get("message", {}).get("payload", {}).get("headers", [])}
        out.append({"id": d["id"], "to": heads.get("to", ""), "subject": heads.get("subject", "")})
    return out


def delete_draft(draft_id: str) -> None:
    _api("DELETE", f"/drafts/{draft_id}")


def draft_link(d: dict) -> str:
    return f"{_mail_base()}#drafts?compose={d.get('message', {}).get('id', '')}"


def _mail_base() -> str:
    email = (_load(TOKEN_FILE) or {}).get("email", "")
    return f"https://mail.google.com/mail/u/{urllib.parse.quote(email, safe='@') if email else 0}/"


def _api(method: str, path: str, body: dict | None = None) -> dict:
    return _request(method, path, json.dumps(body).encode() if body is not None else None, "application/json")


def _request(method: str, path: str, data: bytes | None, content_type: str, upload: bool = False) -> dict:
    if not ALLOWED.match(path.split("?")[0]):
        raise SystemExit(f"gmail: refused {method} {path}: this tool only reads the profile and manages drafts")
    url = (UPLOAD + path + ("&" if "?" in path else "?") + "uploadType=multipart") if upload else API + path
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Authorization": f"Bearer {token()}", "Content-Type": content_type})
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        text = e.read()[:600].decode(errors="replace")
        if "SERVICE_DISABLED" in text or "has not been used in project" in text:
            cid = (_load(TOKEN_FILE) or {}).get("client_id", "")
            raise SystemExit("the Gmail API is off for the OAuth client's project: enable it at "
                             f"{_console('apis/library/gmail.googleapis.com', cid)}") from e
        raise SystemExit(f"Gmail API {method} {path.split('?')[0]}: HTTP {e.code} {text}") from e
    return json.loads(raw) if raw else {}


# --- check -----------------------------------------------------------------------------------------

def check() -> list[str]:
    """What is missing for Gmail drafts, as sentences (empty when all works)."""
    try:
        cid = client()[0]
    except SystemExit as e:
        return [str(e)]
    tok = _load(TOKEN_FILE)
    gmail_api = _console("apis/library/gmail.googleapis.com", cid)
    if not tok or not tok.get("refresh_token"):
        pending = " A setup is started: finish it with `gmail setup --finish '<url>'`." if PENDING_FILE.exists() else ""
        return [f"OAuth client: ok ({cid.split('-')[0]}-...). Gmail token: missing.{pending} Steps: "
                f"1) enable the Gmail API at {gmail_api}; 2) add the scope {SCOPE} at "
                f"{_console('auth/scopes', cid)}; 3) if the app is in Testing, add your account as a test user at "
                f"{_console('auth/audience', cid)}; 4) run `gmail setup`. {SETUP_HINT}"]
    if SCOPE not in tok.get("scope", "").split():
        return [f"the Gmail token does not have the scope {SCOPE}: run `gmail setup` again"]
    try:
        token()
        email = _api("GET", "/profile").get("emailAddress", "")
    except SystemExit as e:
        return [str(e)]
    if email and tok.get("email") != email:
        tok["email"] = email
        _save(TOKEN_FILE, {**(_load(TOKEN_FILE) or {}), "email": email})
    return []


if __name__ == "__main__":
    main()
