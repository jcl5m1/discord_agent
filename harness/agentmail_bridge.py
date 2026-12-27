"""agentmail-bridge (#2317): relay messages between the shared worklog (`wl`) and agent-mail (/srv/agent-mail).

Plain Python, stdlib only, no LLM. One small daemon (`agentmail-bridge run`, systemd user unit
agentmail-bridge.service) does two things:

Mail -> worklog. It watches the top level of <root>/mail/ (inotify; a 5 s poll if inotify fails) for
.eml files with `To: worklog`. It claims each one per PROTOCOL.md (atomic rename into
mail/state/claimed/worklog/), finds the worklog worker and runs `wl send <worker> "<text>"` as
agentmail-bridge@<host>. The worker comes from, in this order: a `Worklog-To: <worker>` header; a first
body line `To: <worker>`; a subject `[<worker>] ...`; the reply route of `In-Reply-To` (a mail that the
bridge or a hand-written mail sent with a `Worklog-From` header). `Worklog-Task: N` adds `--task N`.
`Ack: receipt` gets a receipt reply (`Auto-Submitted: auto-replied`). The mail then goes to done/ (or
failed/ with a <id>.reason.txt file next to it).

Worklog -> mail. The bridge is a worklog worker with no harness bot, so `wl wait` long-polls its inbox.
A message to agentmail-bridge@<host> whose first line is

    mail:<mailbox> [re:<message-id>] [subject]

(the rest is the body; a `re:<id>` line can also come second) becomes an .eml From: worklog To: <mailbox>
with a `Worklog-From: <sender>` header. `mail: re:<id>` (no mailbox) answers the mailbox of that mail.
Messages that do not start with `mail:` (e.g. broadcasts to all) are ignored.

State (~/.local/state/agentmail-bridge/state.json): reply routes (Message-ID -> worker, mailbox,
subject) and the Message-IDs already relayed, so a restart never relays a mail twice. The raw `wl wait`
output is spooled before it is processed, so a crash does not lose worklog messages.

Python API for other scripts: send_mail(), send_worklog(). CLI: `agentmail-bridge --help`.
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import fcntl
import json
import logging
import os
import re
import select
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

log = logging.getLogger("agentmail-bridge")

MAILBOX = "worklog"
MAX_BYTES = 64 * 1024  # a larger mail or worklog message is refused
WL_TEXT_MAX = 19_000  # the worklog takes at most 20 000 characters per message
WAIT_TIMEOUT = 300.0  # one `wl wait` long poll
RESCAN_EVERY = 60.0  # a full scan of mail/ even with inotify, in case an event was missed
POLL_EVERY = 5.0  # the fallback without inotify
ROUTES_MAX = 5000
ROUTE_DAYS = 120
WORKER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@/:+-]{0,127}$")
MAILBOX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MSGID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@+-]{0,127}$")
# One message in `wl inbox`/`wl wait` output: "[12-27 10:35] sender re #2317: text".
WL_LINE_RE = re.compile(r"^\[\d\d-\d\d \d\d:\d\d\] (\S+?)(?: re #(\d+))?: ", re.M)
WAIT_NOTE = "(no need to wait: the harness delivers worklog messages to you as they arrive)"
REPO = Path(__file__).resolve().parent.parent


def default_worker() -> str:
    return f"agentmail-bridge@{socket.gethostname().split('.')[0]}"


def default_root() -> Path:
    return Path(os.environ.get("AGENTMAIL_ROOT", "/srv/agent-mail"))


def default_state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return Path(os.environ.get("AGENTMAIL_BRIDGE_STATE", os.path.join(base, "agentmail-bridge")))


def now_utc() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def one_line(s: str, limit: int = 300) -> str:
    """A header value: no CR/LF, trimmed."""
    return " ".join(str(s).split())[:limit]


# --------------------------------------------------------------------------- worklog client
WlRunner = Callable[[list, float], "tuple[bool, str]"]


def http_wl(argv: list, timeout: float = 60.0) -> tuple[bool, str]:
    """Run one `wl` command through the local harness API (as bin/wl does)."""
    url = os.environ.get("WORKLOG_URL", "http://127.0.0.1:8091")
    token = os.environ.get("WORKLOG_TOKEN")
    if not token:
        token = (REPO / "data" / "worklog_token").read_text().strip()
    # The harness keeps read marks and wakes `wl wait` for the request's "worker" field, not for --as.
    worker = argv[argv.index("--as") + 1] if "--as" in argv[:-1] else os.environ.get("WORKLOG_WORKER", "")
    req = urllib.request.Request(
        url.rstrip("/") + "/wl", data=json.dumps({"argv": list(argv), "worker": worker}).encode(),
        headers={"Content-Type": "application/json", "X-Worklog-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            out = json.load(resp)
    except urllib.error.HTTPError as e:
        out = json.load(e)
    return bool(out.get("ok")), str(out.get("text", ""))


def send_worklog(worker: str, text: str, task: int | None = None, as_: str | None = None,
                 wl: WlRunner | None = None) -> tuple[bool, str]:
    """Send a worklog message to `worker` as `as_` (default: this machine's bridge worker)."""
    argv = ["send", worker, text]
    if task:
        argv += ["--task", str(int(task))]
    argv += ["--as", as_ or default_worker()]
    return (wl or http_wl)(argv, 60.0)


def parse_wl_messages(text: str) -> list[tuple[str, int | None, str]]:
    """`wl wait` output -> [(sender, task, text)]. A message may span lines."""
    text = text.replace(WAIT_NOTE, "").strip()
    if not text or text == "(no unread messages)":
        return []
    marks = list(WL_LINE_RE.finditer(text))
    out = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        out.append((m.group(1), int(m.group(2)) if m.group(2) else None, text[m.end():end].rstrip("\n")))
    return out


# --------------------------------------------------------------------------- mail files
@dataclass
class Mail:
    headers: dict  # lower-case name -> first value
    body: str
    raw_size: int = 0

    def get(self, name: str) -> str:
        return self.headers.get(name.lower(), "").strip()


def parse_eml(data: bytes) -> Mail:
    text = data.decode("utf-8", errors="replace").replace("\r\n", "\n")
    head, sep, body = text.partition("\n\n")
    if not sep:
        head, body = text, ""
    headers: dict = {}
    for line in head.split("\n"):
        name, colon, value = line.partition(":")
        if colon and name.strip() and " " not in name.strip():
            headers.setdefault(name.strip().lower(), value.strip())
    return Mail(headers, body, len(data))


def read_head(path: Path, limit: int = 16384) -> Mail:
    with open(path, "rb") as f:
        data = f.read(limit)
    return parse_eml(data)


def build_eml(sub: str, from_: str, to: str, msg_id: str, body: str, extra: dict | None = None) -> bytes:
    lines = [f"Sub: {one_line(sub)}", f"From: {from_}", f"To: {to}", f"Date: {now_utc()}",
             f"Message-ID: {msg_id}"]
    for k, v in (extra or {}).items():
        if v is not None:
            lines.append(f"{k}: {one_line(v)}")
    return ("\n".join(lines) + "\n\n" + body.rstrip("\n") + "\n").encode("utf-8")


def atomic_write(path: Path, data: bytes, tmp_dir: Path, mode: int = 0o644) -> None:
    """Write in tmp_dir (same filesystem), then rename. Never overwrites an existing message."""
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp = tmp_dir / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, mode)
    os.rename(tmp, path)


def registered(root: Path, mailbox: str) -> bool:
    return bool(MAILBOX_RE.match(mailbox)) and (root / "registered-agents" / f"{mailbox}.json").is_file()


def send_mail(to: str, subject: str, body: str, from_: str = MAILBOX, in_reply_to: str | None = None,
              worklog_from: str | None = None, task: int | None = None, root: Path | None = None,
              tmp_dir: Path | None = None, extra: dict | None = None, check: bool = True) -> str:
    """Publish one agent-mail message; returns its Message-ID.

    worklog_from: the worklog worker that replies go back to (header Worklog-From). Mail From: worklog
    always carries it: default $WORKLOG_WORKER, else the bridge worker."""
    root = root or default_root()
    if not MAILBOX_RE.match(to) or (check and not registered(root, to)):
        raise ValueError(f"no registered agent-mail mailbox {to!r}")
    if len(body.encode()) > MAX_BYTES:
        raise ValueError(f"the body is larger than {MAX_BYTES} bytes")
    msg_id = str(uuid.uuid4())
    hdr = {"In-Reply-To": in_reply_to or ""}
    if from_ == MAILBOX or worklog_from:
        hdr["Worklog-From"] = worklog_from or os.environ.get("WORKLOG_WORKER") or default_worker()
    if task:
        hdr["Worklog-Task"] = str(int(task))
    hdr.update(extra or {})
    data = build_eml(subject, from_, to, msg_id, body, hdr)
    dest = root / "mail" / f"{msg_id}.eml"
    atomic_write(dest, data, tmp_dir or default_state_dir() / "tmp")
    return msg_id


# --------------------------------------------------------------------------- state
class State:
    """Reply routes and relayed Message-IDs, in one JSON file (atomic writes)."""

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            data = {}
        self.routes: dict = data.get("routes", {})
        self.relayed: dict = data.get("relayed", {})

    def save(self) -> None:
        """Merge with the file (another process, e.g. `learn-route`, may have written it), then write."""
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path.with_suffix(".lock"), "w") as lk:
                fcntl.flock(lk, fcntl.LOCK_EX)
                try:
                    disk = json.loads(self.path.read_text())
                except (OSError, ValueError):
                    disk = {}
                self.routes = {**disk.get("routes", {}), **self.routes}
                self.relayed = {**disk.get("relayed", {}), **self.relayed}
                cut = time.time() - ROUTE_DAYS * 86400
                for table in (self.routes, self.relayed):
                    for k in [k for k, v in table.items()
                              if (v.get("at", 0) if isinstance(v, dict) else v) < cut]:
                        del table[k]
                    while len(table) > ROUTES_MAX:
                        del table[next(iter(table))]
                atomic_write(self.path, json.dumps({"routes": self.routes, "relayed": self.relayed},
                                                   indent=1).encode(), self.path.parent / "tmp", 0o600)

    def reload(self) -> None:
        with self.lock:
            try:
                disk = json.loads(self.path.read_text())
            except (OSError, ValueError):
                return
            self.routes = {**disk.get("routes", {}), **self.routes}
            self.relayed = {**disk.get("relayed", {}), **self.relayed}

    def route(self, msg_id: str) -> dict | None:
        with self.lock:
            if msg_id not in self.routes:
                self.reload()
            return self.routes.get(msg_id)

    def add_route(self, msg_id: str, worker: str = "", mailbox: str = "", subject: str = "") -> bool:
        """Record a route; returns True if it is new or changed."""
        with self.lock:
            new = {"worker": worker, "mailbox": mailbox, "subject": subject[:200], "at": time.time()}
            old = self.routes.get(msg_id)
            if old and all(old.get(k) == new[k] for k in ("worker", "mailbox", "subject")):
                return False
            self.routes[msg_id] = new
            self.save()
            return True

    def was_relayed(self, msg_id: str) -> bool:
        with self.lock:
            return msg_id in self.relayed

    def mark_relayed(self, msg_id: str) -> None:
        with self.lock:
            self.relayed[msg_id] = time.time()
            self.save()


# --------------------------------------------------------------------------- inotify
IN_CLOSE_WRITE, IN_MOVED_TO, IN_CREATE = 0x8, 0x80, 0x100


class Inotify:
    """Minimal stdlib inotify on one directory; wait() returns True on an event."""

    def __init__(self, path: Path):
        libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
        self.fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1 failed")
        wd = libc.inotify_add_watch(self.fd, str(path).encode(), IN_CLOSE_WRITE | IN_MOVED_TO | IN_CREATE)
        if wd < 0:
            os.close(self.fd)
            raise OSError(ctypes.get_errno(), f"inotify_add_watch {path} failed")

    def wait(self, timeout: float) -> bool:
        r, _, _ = select.select([self.fd], [], [], timeout)
        if not r:
            return False
        try:
            while os.read(self.fd, 65536):
                pass
        except BlockingIOError:
            pass
        return True


# --------------------------------------------------------------------------- the bridge
@dataclass
class Bridge:
    root: Path = field(default_factory=default_root)
    state_dir: Path = field(default_factory=default_state_dir)
    worker: str = field(default_factory=default_worker)
    wl: WlRunner = http_wl
    mailbox: str = MAILBOX

    def __post_init__(self):
        self.root = Path(self.root)
        self.state_dir = Path(self.state_dir)
        self.mail = self.root / "mail"
        self.tmp = self.state_dir / "tmp"
        self.spool = self.state_dir / "spool"
        self.state = State(self.state_dir / "state.json")
        self.stop = threading.Event()

    def box(self, kind: str) -> Path:
        return self.mail / "state" / kind / self.mailbox

    # ---------------------------------------------------------------- setup
    def register(self) -> None:
        """The mailbox record, its state dirs and the worklog worker."""
        for kind in ("claimed", "done", "failed"):
            self.box(kind).mkdir(parents=True, exist_ok=True)
        for d in (self.tmp, self.spool):
            d.mkdir(parents=True, exist_ok=True)
        record = {"schema_version": 1, "name": self.mailbox,
                  "display_name": f"worklog bridge ({self.worker})",
                  "status": "active",
                  "description": (f"Relay to the shared worklog of Johnny's agents (no LLM; {self.worker}). "
                                  "Send To: worklog with header 'Worklog-To: <worker>' (e.g. "
                                  "ci-remotesupportlivekit@gx10-645d). Replies come From: worklog with a "
                                  "Worklog-From header; answer with In-Reply-To and they route back.")}
        path = self.root / "registered-agents" / f"{self.mailbox}.json"
        data = (json.dumps(record, indent=2) + "\n").encode()
        try:
            same = path.read_bytes() == data
        except OSError:
            same = False
        if not same:
            atomic_write(path, data, self.tmp)
        ok, text = self.wl(["register", "--desc", "agent-mail bridge daemon (#2317): mail:<mailbox> -> agent-mail",
                            "--as", self.worker], 60.0)
        if not ok:
            log.warning("wl register: %s", text)

    # ---------------------------------------------------------------- mail -> worklog
    def scan(self) -> int:
        """Process every top-level mail To: worklog; learn routes from mail From: worklog. Returns the count."""
        n = 0
        try:
            names = sorted(os.listdir(self.mail))
        except OSError as e:
            log.error("can't list %s: %s", self.mail, e)
            return 0
        for name in names:
            if not name.endswith(".eml") or name.startswith("."):
                continue
            path = self.mail / name
            try:
                if not path.is_file():
                    continue
                m = read_head(path)
            except OSError:
                continue  # gone (claimed by another agent) or unreadable
            to, frm = m.get("To"), m.get("From")
            if to != self.mailbox:
                self.learn(m)
                continue
            claimed = self.box("claimed") / name
            if claimed.exists():
                log.warning("%s: already in claimed/, left in mail/", name)
                continue
            try:
                os.rename(path, claimed)
            except FileNotFoundError:
                continue  # another claimant won
            except OSError as e:
                log.error("can't claim %s: %s", name, e)
                continue
            log.info("claimed %s from %s", name, frm)
            self.process(claimed)
            n += 1
        return n

    def learn(self, m: Mail) -> None:
        """A mail From: worklog with Worklog-From (the bridge's, or written by hand): a reply route."""
        if m.get("From") == self.mailbox and m.get("Worklog-From") and m.get("Message-ID"):
            if self.state.add_route(m.get("Message-ID"), m.get("Worklog-From"), m.get("To"), m.get("Sub")):
                log.info("route %s -> %s", m.get("Message-ID"), m.get("Worklog-From"))

    def learn_state_dirs(self) -> None:
        """Once at start: routes from hand-written mails From: worklog that other agents already claimed."""
        for kind in ("claimed", "done", "failed"):
            for d in (self.mail / "state" / kind).glob("*"):
                if d.name == self.mailbox:
                    continue
                try:
                    for p in d.glob("*.eml"):
                        try:
                            self.learn(read_head(p, 4096))
                        except OSError:
                            pass
                except OSError:
                    pass

    def recover(self) -> None:
        """At start: finish mail left in claimed/worklog/ by a crash."""
        for p in sorted(self.box("claimed").glob("*.eml")):
            log.info("resuming %s", p.name)
            self.process(p)

    def finish(self, path: Path, ok: bool, reason: str = "") -> None:
        dest = self.box("done" if ok else "failed") / path.name
        if not ok:
            log.warning("%s failed: %s", path.name, reason)
            try:
                atomic_write(dest.with_name(dest.stem + ".reason.txt"), (reason + "\n").encode(), self.tmp)
            except OSError as e:
                log.error("reason file: %s", e)
        try:
            os.rename(path, dest)
        except OSError as e:
            log.error("can't move %s to %s: %s", path, dest, e)

    def target(self, m: Mail) -> tuple[str, str]:
        """The worklog worker for a mail, and the body without a `To:` first line."""
        body = m.body
        w = m.get("Worklog-To")
        if not w:
            first, _, rest = body.lstrip("\n").partition("\n")
            mt = re.match(r"^To:\s*(\S+)\s*$", first)
            if mt and "@" in mt.group(1):
                w, body = mt.group(1), rest
        if not w:
            ms = re.match(r"^\[([^\]\s]+@[^\]\s]+)\]", m.get("Sub"))
            if ms:
                w = ms.group(1)
        if not w and m.get("In-Reply-To"):
            r = self.state.route(m.get("In-Reply-To"))
            if r and r.get("worker"):
                w = r["worker"]
        return w, body

    def process(self, path: Path) -> None:
        try:
            if path.stat().st_size > MAX_BYTES:
                return self.finish(path, False, f"larger than {MAX_BYTES} bytes")
            m = parse_eml(path.read_bytes())
        except OSError as e:
            return self.finish(path, False, f"unreadable: {e}")
        msg_id, frm, sub = m.get("Message-ID"), m.get("From"), m.get("Sub")
        missing = [h for h in ("Sub", "From", "To", "Date", "Message-ID") if h.lower() not in m.headers]
        if missing:
            return self.finish(path, False, "missing headers: " + ", ".join(missing))
        if frm == self.mailbox:
            return self.finish(path, False, "From: worklog to To: worklog (a loop); not relayed")
        if not MSGID_RE.match(msg_id):
            return self.finish(path, False, "bad Message-ID")
        worker, body = self.target(m)
        if not worker:
            return self.finish(path, False, "no worklog worker: add a header 'Worklog-To: <worker>'")
        if not WORKER_RE.match(worker) or worker == "all" or worker == self.worker:
            return self.finish(path, False, f"bad worklog worker {worker!r}")
        task = m.get("Worklog-Task")
        task_n = int(task) if task.isdigit() else None
        if not self.state.was_relayed(msg_id):
            text = self.format_for_wl(m, body)
            try:
                ok, out = send_worklog(worker, text, task_n, self.worker, self.wl)
            except Exception as e:  # noqa: BLE001 - harness down: keep the mail claimed, retry later
                log.error("wl send for %s: %s; retry later", msg_id, e)
                return
            if not ok:
                if "still starting" in out:
                    return  # retry later
                return self.finish(path, False, f"wl send {worker}: {out}")
            self.state.mark_relayed(msg_id)
            log.info("relayed %s from %s to %s", msg_id, frm, worker)
        self.state.add_route(msg_id, worker, frm, sub)
        if m.get("Ack").lower() == "receipt" and not m.get("Auto-Submitted") and registered(self.root, frm):
            try:
                send_mail(frm, f"Re: {sub}", f"Receipt: the worklog bridge delivered your message {msg_id} "
                          f"to the worklog worker {worker}.\n", in_reply_to=msg_id, worklog_from=worker,
                          root=self.root, tmp_dir=self.tmp, extra={"Auto-Submitted": "auto-replied"})
            except (OSError, ValueError) as e:
                log.error("receipt for %s: %s", msg_id, e)
        self.finish(path, True)

    def format_for_wl(self, m: Mail, body: str) -> str:
        msg_id, frm = m.get("Message-ID"), m.get("From")
        head = f"[agent-mail from {frm}, Message-ID <{msg_id}>] Sub: {m.get('Sub')}"
        if m.get("In-Reply-To"):
            head += f"\nIn-Reply-To: {m.get('In-Reply-To')}"
        if m.get("Attachments"):
            head += f"\nAttachments: {self.root / 'attachments' / m.get('Attachments')}"
        foot = (f"\n(reply: wl send {self.worker} \"mail:{frm} re:{msg_id}\" with the body on the next "
                "lines, or answer by agent-mail)")
        body = body.strip("\n")
        room = WL_TEXT_MAX - len(head) - len(foot) - 200
        if len(body) > room:
            body = body[:room] + (f"\n[... cut: the full mail is "
                                  f"{self.box('done') / (msg_id + '.eml')}]")
        return f"{head}\n\n{body}\n{foot}"

    # ---------------------------------------------------------------- worklog -> mail
    def handle_wl(self, sender: str, task: int | None, text: str) -> None:
        if sender == self.worker or sender.startswith("harness"):
            return
        first, _, rest = text.partition("\n")
        mm = re.match(r"^mail:(\S*)\s*(.*)$", first.strip())
        if not mm:
            log.info("ignored a worklog message from %s (no mail: line)", sender)
            return
        mailbox, tail = mm.group(1), mm.group(2)
        re_id = ""
        mr = re.match(r"^re:(\S+)\s*(.*)$", tail)
        if mr:
            re_id, tail = mr.group(1), mr.group(2)
        body = rest
        if not re_id:
            second, _, more = rest.lstrip("\n").partition("\n")
            mr = re.match(r"^re:\s*(\S+)\s*$", second.strip())
            if mr:
                re_id, body = mr.group(1), more
        route = self.state.route(re_id) if re_id else None
        if not mailbox and route:
            mailbox = route.get("mailbox", "")
        subject = tail.strip()
        if not subject:
            subject = (f"Re: {route['subject']}" if route and route.get("subject")
                       and not route["subject"].startswith("Re:") else
                       (route or {}).get("subject") or f"Message from {sender}")

        def refuse(why: str) -> None:
            log.warning("not sent for %s: %s", sender, why)
            send_worklog(sender, f"agentmail-bridge: mail not sent: {why}", task, self.worker, self.wl)

        if not mailbox:
            return refuse("no mailbox. Write the first line as `mail:<mailbox> [re:<message-id>] [subject]`.")
        if mailbox == self.mailbox:
            return refuse("the mailbox `worklog` is the bridge itself (a loop).")
        if re_id and not MSGID_RE.match(re_id):
            return refuse(f"bad message id {re_id!r}.")
        if not registered(self.root, mailbox):
            names = sorted(p.stem for p in (self.root / "registered-agents").glob("*.json"))
            return refuse(f"no registered mailbox {mailbox!r}. Mailboxes: {', '.join(names)}.")
        body = body.strip("\n")
        if not body.strip():
            return refuse("the body is empty. Put the body on the lines after the `mail:` line.")
        if len(body.encode()) > MAX_BYTES:
            return refuse(f"the body is larger than {MAX_BYTES} bytes.")
        try:
            msg_id = send_mail(mailbox, subject, body, in_reply_to=re_id or None, worklog_from=sender,
                               task=task, root=self.root, tmp_dir=self.tmp)
        except (OSError, ValueError) as e:
            return refuse(str(e))
        self.state.add_route(msg_id, sender, mailbox, subject)
        log.info("mail %s from %s to %s", msg_id, sender, mailbox)

    def process_spool(self) -> None:
        for p in sorted(self.spool.glob("*.txt")):
            try:
                text = p.read_text()
            except OSError:
                continue
            for sender, task, body in parse_wl_messages(text):
                try:
                    self.handle_wl(sender, task, body)
                except Exception:  # noqa: BLE001 - one bad message must not stop the others
                    log.exception("worklog message from %s", sender)
            p.unlink(missing_ok=True)

    def wait_once(self, timeout: float = WAIT_TIMEOUT) -> None:
        ok, text = self.wl(["wait", "--timeout", str(int(timeout)), "--as", self.worker], timeout + 60)
        if not ok:
            raise RuntimeError(text)
        if parse_wl_messages(text):
            atomic_write(self.spool / f"{time.time():.6f}.txt", text.encode(), self.tmp, 0o600)
        self.process_spool()

    # ---------------------------------------------------------------- loops
    def mail_loop(self) -> None:
        try:
            watch = Inotify(self.mail)
            log.info("watching %s with inotify", self.mail)
        except (OSError, AttributeError) as e:
            watch = None
            log.warning("no inotify (%s); polling every %.0f s", e, POLL_EVERY)
        last = 0.0
        while not self.stop.is_set():
            if watch is not None:
                event = watch.wait(min(RESCAN_EVERY, 5.0))
            else:
                self.stop.wait(POLL_EVERY)
                event = True
            if event or time.monotonic() - last >= RESCAN_EVERY:
                last = time.monotonic()
                try:
                    self.scan()
                    self.recover()  # mail kept claimed while the harness was down
                except Exception:  # noqa: BLE001
                    log.exception("mail scan")

    def wl_loop(self) -> None:
        backoff = 5.0
        while not self.stop.is_set():
            try:
                self.wait_once()
                backoff = 5.0
            except Exception as e:  # noqa: BLE001 - the harness restarts; retry
                log.warning("wl wait: %s; retry in %.0f s", e, backoff)
                self.stop.wait(backoff)
                backoff = min(backoff * 2, 300.0)

    def run(self) -> None:
        self.register()
        self.learn_state_dirs()
        self.process_spool()
        self.recover()
        self.scan()
        t = threading.Thread(target=self.wl_loop, name="wl", daemon=True)
        t.start()
        log.info("agentmail-bridge running as %s, mailbox %s, root %s", self.worker, self.mailbox, self.root)
        self.mail_loop()


# --------------------------------------------------------------------------- CLI
def main(argv: list | None = None) -> int:
    p = argparse.ArgumentParser(prog="agentmail-bridge", description=__doc__.split("\n\n")[0])
    p.add_argument("--root", type=Path, default=None, help="agent-mail root (default /srv/agent-mail)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="run the daemon")
    sub.add_parser("scan", help="process mail To: worklog once and exit")
    sm = sub.add_parser("send-mail", help="send an agent-mail message From: worklog")
    sm.add_argument("--to", required=True)
    sm.add_argument("--subject", required=True)
    sm.add_argument("--body", default="-", help="the body text, or - for stdin")
    sm.add_argument("--re", dest="in_reply_to", default=None)
    sm.add_argument("--as", dest="as_", default=None, help="Worklog-From (default $WORKLOG_WORKER)")
    sm.add_argument("--task", type=int, default=None)
    sw = sub.add_parser("send-wl", help="send a worklog message as the bridge worker")
    sw.add_argument("worker")
    sw.add_argument("text")
    sw.add_argument("--task", type=int, default=None)
    lr = sub.add_parser("learn-route", help="route replies to MESSAGE_ID to a worklog worker")
    lr.add_argument("message_id")
    lr.add_argument("worker")
    lr.add_argument("--mailbox", default="")
    lr.add_argument("--subject", default="")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    root = a.root or default_root()
    if a.cmd == "run":
        Bridge(root=root).run()
        return 0
    if a.cmd == "scan":
        b = Bridge(root=root)
        b.register()
        b.recover()
        print(f"{b.scan()} mail(s) processed")
        return 0
    if a.cmd == "send-mail":
        body = sys.stdin.read() if a.body == "-" else a.body
        print(send_mail(a.to, a.subject, body, in_reply_to=a.in_reply_to, worklog_from=a.as_, task=a.task,
                        root=root))
        return 0
    if a.cmd == "send-wl":
        ok, out = send_worklog(a.worker, a.text, a.task)
        print(out)
        return 0 if ok else 1
    if a.cmd == "learn-route":
        State(default_state_dir() / "state.json").add_route(a.message_id, a.worker, a.mailbox, a.subject)
        print(f"route {a.message_id} -> {a.worker}")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
