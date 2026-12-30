#!/usr/bin/env python3
"""Passkey sudo (#2649): a root helper that runs one sudo command after a passkey (WebAuthn) approval.

Security model. All agents run as the same Unix user as the dashboard (the "agent user"). Nothing that the
agent user can do alone may lead to a root command. Only a fresh assertion of a passkey that root enrolled may.

- This file runs as root (systemd unit passkey-sudo.service), from a root-owned copy in /opt/passkey-sudo,
  with the system Python in isolated mode (-I) and the system package python3-cryptography. It imports no
  code from a path that the agent user can write. It uses only the standard library and `cryptography`.
- It listens on a UNIX socket (/run/passkey-sudo/sock, mode 0660, group of the agent user). It accepts only
  connections from root and the agent user (SO_PEERCRED).
- "request" {num, command, cwd}: a part of the command line must start with "sudo". `~` and $HOME are the
  agent user's home. A simple command that runs a script ("[cd DIR &&] sudo bash|sh <path>",
  "sudo <path of a #! file>"; a relative path resolves against DIR or the request's cwd) gets its script
  frozen: the helper reads it with the rights of the agent user and keeps a copy in its root-owned state.
  It runs that copy only. Another line (operators such as &&, |, ;, redirects, several sudo parts) runs as
  one root `bash -c` without the leading "sudo" of each part; the answer warns that the whole line runs as
  root. The answer has a request id, the SHA-256 of (host, command, cwd, script bytes) and a challenge:
  16 random bytes followed by that hash, so the passkey signs the hash. A request expires after REQUEST_TTL
  seconds.
- "approve" {id, host, hash, credential}: one attempt per request (the challenge is then used). The helper
  checks: the request is pending and not expired, host and hash are equal, the credential is enrolled, the
  clientDataJSON (type webauthn.get, challenge, origin), the authenticatorData (rpIdHash, UP and UV flags,
  sign counter) and the signature over authenticatorData || SHA-256(clientDataJSON). Then it runs the
  command as root (timeout RUN_TIMEOUT, output limits) and logs it.
- One assertion for several hosts (#2674): "approve" can also carry "batch", a list of
  {host, id, challenge, hash}, one entry for each request of the same approval (each from the helper of its
  host). The passkey then signs batch_challenge(batch): SHA-256 of a canonical encoding of that list. The
  helper checks that its own request is in the list exactly once, with its own host, challenge and hash, and
  that the signed challenge is the hash of the list. All the other checks stay. Each helper keeps its own
  sign counter: one assertion has one counter value, and each helper sees it once.
- Enrollment is root-only: `passkey-sudo enroll` (from install.sh under sudo) reads a key file that the
  dashboard wrote, checks its WebAuthn registration data, shows the fingerprint and asks y/N.
  The agent user cannot enroll a key: the credential file is in the root-owned state.

What it does not protect: the page that shows the command comes from the agent user's dashboard. A changed
dashboard can show one command and ask the passkey to approve another. The approval is as strong as the
display, like a sudo password that the user types into a terminal of the agent user. A run is logged, and
the signed challenge binds the hash of what ran.

Portability: the platform parts are peer_uid(), the default paths and the service files of
scripts/passkey-sudo/. Linux: SO_PEERCRED, /run/passkey-sudo/sock, /var/lib/passkey-sudo, a systemd unit
(install.sh). macOS (#2650): LOCAL_PEERCRED (the kernel side of getpeereid), /var/run/passkey-sudo/sock,
/var/db/passkey-sudo, a launchd daemon and a root-owned venv with `cryptography` (install-macos.sh).
`check-python --agent USER` lists the files of the running Python that the agent user can change (the install
scripts refuse such a Python). A Windows port (elevated service, named pipe) would replace the same parts.

Commands (root): passkey-sudo serve | client | enroll [--keys FILE] [FINGERPRINT] | list | revoke FINGERPRINT
`client` reads one JSON request on stdin, sends it to the socket and prints the answer (used over ssh).
`check-python --agent USER` (no root needed) is for the install scripts.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import signal
import socket
import socketserver
import stat
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

DEFAULT_RP_ID = "28palomas-rtx3090.tail3fa327.ts.net"
DEFAULT_ORIGIN = "https://28palomas-rtx3090.tail3fa327.ts.net:8100"
DARWIN = sys.platform == "darwin"
CONFIG_FILE = Path("/etc/passkey-sudo/config.json")
STATE_DIR = Path("/var/db/passkey-sudo" if DARWIN else "/var/lib/passkey-sudo")
SOCKET_PATH = Path("/var/run/passkey-sudo/sock" if DARWIN else "/run/passkey-sudo/sock")
ROOT_HOME = "/var/root" if DARWIN else "/root"
ROOT_LANG = "en_US.UTF-8" if DARWIN else "C.UTF-8"  # macOS has no C.UTF-8 locale
REQUEST_TTL = 300  # seconds: a request waits this long for its approval
RUN_TIMEOUT = 600  # seconds
OUTPUT_HEAD = 16 * 1024  # bytes of output kept from the start ...
OUTPUT_TAIL = 48 * 1024  # ... and from the end
RESULT_TAIL = 4000  # characters of output in a result answer
SCRIPT_MAX = 256 * 1024
COMMAND_MAX = 2000
MSG_MAX = 1024 * 1024
PENDING_MAX = 20
KEYS_MAX = 1024 * 1024
SAFE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
FLAG_UP, FLAG_UV, FLAG_AT = 0x01, 0x04, 0x40
SHELLS = {"bash": "/bin/bash", "/bin/bash": "/bin/bash", "/usr/bin/bash": "/bin/bash",
          "sh": "/bin/sh", "/bin/sh": "/bin/sh", "/usr/bin/sh": "/bin/sh"}
OPERATOR_CHARS = set("();<>|&")
CWD_MAX = 1024
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
B64U_RE = re.compile(r"[A-Za-z0-9_-]*")
ID_RE = re.compile(r"[0-9a-f]{32}")
HASH_RE = re.compile(r"[0-9a-f]{64}")
HASH_PREFIX = b"passkey-sudo-v1\0"
HASH_PREFIX_CWD = b"passkey-sudo-v2\0"  # a request with a working folder: host, command, cwd, script
BATCH_PREFIX = b"passkey-sudo-batch-v1\0"
BATCH_MAX = 32
HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
KNOWN_AAGUIDS = {"ea9b8d66-4d01-1d21-3ce4-b6b48cb575d4": "Google Password Manager",
                 "fbfc3007-154e-4ecc-8c0b-6e020557d7bd": "iCloud Keychain",
                 "08987058-cadc-4b81-b6e1-30de50dcbe96": "Windows Hello"}


class Refused(Exception):
    """A request or an approval that the helper does not accept; the text goes to the caller and the log."""


# ---- small helpers -------------------------------------------------------------------------------

def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64u(text, what: str = "value", limit: int = 64 * 1024) -> bytes:
    if not isinstance(text, str) or not B64U_RE.fullmatch(text) or len(text) > limit or len(text) % 4 == 1:
        raise Refused(f"{what}: not base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def fingerprint(spki: bytes) -> str:
    """A short name of a public key: the first 64 bits of SHA-256(SPKI DER), as 4 groups of 4 hex digits."""
    h = hashlib.sha256(spki).hexdigest()[:16]
    return "-".join(h[i:i + 4] for i in range(0, 16, 4))


def command_hash(host: str, command: str, script: bytes | None, cwd: str | None = None) -> str:
    """SHA-256 of what runs. Host, command and cwd have no NUL byte, so each form has one encoding."""
    if cwd:
        data = HASH_PREFIX_CWD + host.encode() + b"\0" + command.encode() + b"\0" + cwd.encode() + b"\0"
    else:
        data = HASH_PREFIX + host.encode() + b"\0" + command.encode() + b"\0"
    return hashlib.sha256(data + (script or b"")).hexdigest()


def batch_challenge(batch) -> bytes:
    """The challenge that one assertion signs for several requests: SHA-256 of BATCH_PREFIX and the JSON list
    [[host, id, challenge, hash], ...] (no spaces, the order of the batch). Each field has a fixed character
    set, so the encoding has one form. Refused if an entry has a bad form."""
    if not isinstance(batch, list) or not 1 <= len(batch) <= BATCH_MAX:
        raise Refused(f"batch: a list of 1 to {BATCH_MAX} requests")
    rows = []
    for entry in batch:
        if not isinstance(entry, dict):
            raise Refused("batch: an entry is not an object")
        host, rid, challenge, digest = (entry.get(k) for k in ("host", "id", "challenge", "hash"))
        if not (isinstance(host, str) and HOST_RE.fullmatch(host) and isinstance(rid, str) and ID_RE.fullmatch(rid)
                and isinstance(digest, str) and HASH_RE.fullmatch(digest)
                and isinstance(challenge, str) and len(challenge) <= 128 and B64U_RE.fullmatch(challenge)):
            raise Refused("batch: an entry has a bad host, id, challenge or hash")
        rows.append([host, rid, challenge, digest])
    return hashlib.sha256(BATCH_PREFIX + json.dumps(rows, separators=(",", ":")).encode()).digest()


def file_sha256(path) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def write_private(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Write a file atomically with `mode` (the state is root-only)."""
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


class Config:
    def __init__(self, rp_id=DEFAULT_RP_ID, origin=DEFAULT_ORIGIN, agent_user="", host="",
                 state_dir=STATE_DIR, socket_path=SOCKET_PATH):
        self.rp_id, self.origin = rp_id, origin
        self.agent_user = agent_user
        self.host = host or socket.gethostname().split(".")[0]
        self.state_dir, self.socket_path = Path(state_dir), Path(socket_path)

    @classmethod
    def load(cls, path: Path = CONFIG_FILE) -> "Config":
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            data = {}
        keys = ("rp_id", "origin", "agent_user", "host", "state_dir", "socket_path")
        return cls(**{k: data[k] for k in keys if isinstance(data.get(k), str) and data[k]})

    def agent(self):
        """(uid, gid, groups, home) of the agent user."""
        import grp  # noqa: F401  (POSIX only)
        import pwd
        entry = pwd.getpwnam(self.agent_user)
        return entry.pw_uid, entry.pw_gid, os.getgrouplist(entry.pw_name, entry.pw_gid), entry.pw_dir


# ---- WebAuthn ------------------------------------------------------------------------------------

def parse_auth_data(data: bytes) -> dict:
    """rpIdHash, flags, sign counter and, with the AT flag, the AAGUID and the credential id."""
    if len(data) < 37:
        raise Refused("authenticatorData is too short")
    out = {"rp_id_hash": data[:32], "flags": data[32], "counter": struct.unpack(">I", data[33:37])[0]}
    if data[32] & FLAG_AT:
        if len(data) < 55:
            raise Refused("authenticatorData has no credential data")
        aaguid = data[37:53].hex()
        out["aaguid"] = f"{aaguid[:8]}-{aaguid[8:12]}-{aaguid[12:16]}-{aaguid[16:20]}-{aaguid[20:]}"
        size = struct.unpack(">H", data[53:55])[0]
        if len(data) < 55 + size:
            raise Refused("authenticatorData: credential id is cut")
        out["credential_id"] = data[55:55 + size]
    return out


def check_auth_data(auth: dict, cfg: Config) -> None:
    if not hmac.compare_digest(auth["rp_id_hash"], hashlib.sha256(cfg.rp_id.encode()).digest()):
        raise Refused("wrong rpId (rpIdHash)")
    if not auth["flags"] & FLAG_UP:
        raise Refused("user presence (UP) flag is not set")
    if not auth["flags"] & FLAG_UV:
        raise Refused("user verification (UV) flag is not set")


def check_client_data(raw: bytes, kind: str, cfg: Config, challenge: bytes | None = None) -> dict:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refused("clientDataJSON is not JSON") from None
    if not isinstance(data, dict) or data.get("type") != kind:
        raise Refused(f"clientDataJSON type is not {kind}")
    if data.get("origin") != cfg.origin:
        raise Refused(f"wrong origin: {str(data.get('origin'))[:100]}")
    if data.get("crossOrigin") is True:
        raise Refused("cross-origin assertion")
    if challenge is not None:
        given = unb64u(data.get("challenge"), "challenge")
        if not hmac.compare_digest(given, challenge):
            raise Refused("wrong challenge")
    return data


def load_public_key(spki: bytes):
    """The public key of SPKI DER, and its algorithm: ES256 (P-256), RS256 (RSA 2048+) or EdDSA (Ed25519)."""
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
    from cryptography.hazmat.primitives.serialization import load_der_public_key
    try:
        key = load_der_public_key(spki)
    except ValueError:
        raise Refused("the public key is not valid SPKI DER") from None
    if isinstance(key, ec.EllipticCurvePublicKey) and isinstance(key.curve, ec.SECP256R1):
        return key, "ES256"
    if isinstance(key, rsa.RSAPublicKey) and key.key_size >= 2048:
        return key, "RS256"
    if isinstance(key, ed25519.Ed25519PublicKey):
        return key, "EdDSA"
    raise Refused("key type not supported (ES256, RS256, EdDSA)")


def verify_signature(spki: bytes, signed: bytes, signature: bytes) -> None:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, padding
    key, alg = load_public_key(spki)
    try:
        if alg == "ES256":
            key.verify(signature, signed, ec.ECDSA(hashes.SHA256()))
        elif alg == "RS256":
            key.verify(signature, signed, padding.PKCS1v15(), hashes.SHA256())
        else:
            key.verify(signature, signed)
    except InvalidSignature:
        raise Refused("the signature is not valid") from None


def registration_to_credential(entry: dict, cfg: Config) -> dict:
    """Check one entry of a key file (the WebAuthn registration that the dashboard saved) and give the
    credential to store. Fields (base64url): id, spki, client_data_json, authenticator_data; label (text)."""
    if not isinstance(entry, dict):
        raise Refused("key entry is not an object")
    cred_id = unb64u(entry.get("id"), "id", 2048)
    spki = unb64u(entry.get("spki"), "spki", 8192)
    check_client_data(unb64u(entry.get("client_data_json"), "client_data_json", 8192), "webauthn.create", cfg)
    auth = parse_auth_data(unb64u(entry.get("authenticator_data"), "authenticator_data", 8192))
    check_auth_data(auth, cfg)
    if auth.get("credential_id") != cred_id:
        raise Refused("the credential id differs from the one in authenticatorData")
    _, alg = load_public_key(spki)
    label = entry.get("label") if isinstance(entry.get("label"), str) else ""
    return {"id": b64u(cred_id), "spki": b64u(spki), "alg": alg, "fingerprint": fingerprint(spki),
            "aaguid": auth.get("aaguid", ""), "label": CONTROL_RE.sub(" ", label)[:80],
            "created": entry.get("created") if isinstance(entry.get("created"), str) else "",
            "sign_count": auth["counter"], "enrolled": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}


# ---- commands ------------------------------------------------------------------------------------

def read_as_agent(path: str, cfg: Config) -> bytes:
    """The bytes of a regular file, read with the rights of the agent user (root never reads a file for the
    agent user that it could not read itself). Over SCRIPT_MAX: refused."""
    if os.geteuid() == 0:
        uid, gid, groups, _ = cfg.agent()
        try:
            result = subprocess.run(
                ["/bin/sh", "-c", 'test -f "$1" && exec head -c "$2" -- "$1"', "sh", path, str(SCRIPT_MAX + 1)],
                capture_output=True, timeout=10, user=uid, group=gid, extra_groups=groups, env={"PATH": SAFE_PATH})
        except (OSError, subprocess.SubprocessError) as e:
            raise Refused(f"cannot read the script: {e}") from None
        if result.returncode != 0:
            raise Refused(f"the agent user cannot read {path} (or it is not a file)")
        data = result.stdout
    else:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        except OSError as e:
            raise Refused(f"cannot read {path}: {e.strerror}") from None
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise Refused(f"{path} is not a file")
            data = os.read(fd, SCRIPT_MAX + 1)
        finally:
            os.close(fd)
    if len(data) > SCRIPT_MAX:
        raise Refused(f"the script is larger than {SCRIPT_MAX} bytes")
    return data


def writable_by(path: str, uid: int, groups: list[int]) -> bool:
    """True if the user can change the file or its folder (so the file can change after the approval)."""
    def can_write(st) -> bool:
        return (st.st_uid == uid or bool(st.st_mode & stat.S_IWOTH)
                or (bool(st.st_mode & stat.S_IWGRP) and st.st_gid in groups))
    try:
        st = os.stat(path)
        parent = os.stat(os.path.dirname(os.path.abspath(path)) or "/")
    except OSError:
        return False
    return can_write(st) or (can_write(parent) and not (parent.st_mode & stat.S_ISVTX and st.st_uid != uid))


class NeedCwd(Refused):
    """A relative script path and no working folder: the caller can ask again with a cwd."""

    def __init__(self, path: str):
        super().__init__(f"the script path {path} is relative: name a working folder (cwd) for it")
        self.path = path


def rewrite(command: str, home: str | None) -> tuple[str, str, list[dict]]:
    """(expanded, run, parts) of a command line, with the quoting rules of bash.

    expanded: the line with an unquoted `~` (a word that is `~` or starts with `~/`) and $HOME / ${HOME}
    (not in single quotes) replaced by the agent user's home. run: the same without the word "sudo" at the
    start of each command (a "sudo" with an option such as -u stays). parts: one {"sudo", "word"} for each
    command of the line (word: its first word in `run`)."""
    out, run, parts = [], [], []
    quote, word_start, at_cmd, i, n = None, True, True, 0, len(command)

    def emit(text):
        out.append(text)
        run.append(text)

    def home_text():
        if not home or re.search(r"[\s'\"\\$`]", home):
            raise Refused("~ or $HOME in the command, and no plain agent user home is known")
        return home

    def home_var(j):
        for name in ("${HOME}", "$HOME"):
            if command.startswith(name, j) and (name[1] == "{" or j + 5 >= n
                                               or not (command[j + 5].isalnum() or command[j + 5] == "_")):
                return len(name)
        return 0

    def start_part(sudo):
        parts.append({"sudo": sudo, "at": sum(len(t) for t in run)})

    while i < n:
        c = command[i]
        if quote == "'":
            emit(c)
            quote = None if c == "'" else quote
            i += 1
            continue
        if quote == '"':
            size = home_var(i)
            if size:
                emit(home_text())
                i += size
                continue
            if c == "\\" and i + 1 < n:
                emit(command[i:i + 2])
                i += 2
                continue
            quote = None if c == '"' else quote
            emit(c)
            i += 1
            continue
        if c.isspace():
            emit(c)
            word_start = True
            i += 1
            continue
        if c in OPERATOR_CHARS:
            emit(c)
            word_start = True
            at_cmd = c not in "<>"
            i += 1
            continue
        if word_start and at_cmd:
            m = re.match(r"sudo(?=\s|$)\s*", command[i:])
            if m and not command[i + m.end():].startswith("-"):
                start_part(True)
                out.append(m.group(0))
                i += m.end()
                at_cmd = False
                word_start = True
                continue
            start_part(bool(m))
        at_cmd = False
        if word_start and c == "~" and (i + 1 == n or command[i + 1] == "/" or command[i + 1].isspace()
                                        or command[i + 1] in OPERATOR_CHARS):
            emit(home_text())
            word_start = False
            i += 1
            continue
        word_start = False
        size = home_var(i) if c == "$" else 0
        if size:
            emit(home_text())
            i += size
            continue
        if c == "\\" and i + 1 < n:
            emit(command[i:i + 2])
            i += 2
            continue
        if c in "'\"":
            quote = c
        emit(c)
        i += 1
    if quote:
        raise Refused("the command has unbalanced quotes")
    run_text = "".join(run)
    for part in parts:
        words = run_text[part.pop("at"):].split(None, 1)
        part["word"] = words[0] if words else ""
    return "".join(out), run_text, parts


def shell_tokens(text: str) -> list[str]:
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError:
        raise Refused("the command has unbalanced quotes") from None


def is_operator(token: str) -> bool:
    return bool(token) and set(token) <= OPERATOR_CHARS


def resolve(path: str, base: str | None) -> str:
    if os.path.isabs(path):
        return os.path.normpath(path)
    if not base:
        raise NeedCwd(path)
    return os.path.normpath(os.path.join(base, path))


def check_cwd(cwd) -> str | None:
    """The working folder of a request: None, or an absolute path with no control character."""
    if cwd is None or cwd == "":
        return None
    if not isinstance(cwd, str) or len(cwd) > CWD_MAX or CONTROL_RE.search(cwd) or not os.path.isabs(cwd):
        raise Refused("cwd: an absolute folder path")
    return os.path.normpath(cwd)


def plan_command(command: str, reader, home: str | None = None, cwd: str | None = None) -> dict:
    """What a command runs.

    Keys: "script_path", "script", "shell", "args" for a frozen script, else "run" (the bash -c text);
    "cwd" (the folder it runs in, or None), "compound" (True: a line with operators or several parts) and
    "unsudo" (first words of parts that had no sudo, other than cd). reader(path) -> bytes reads a script
    with the rights of the agent user. home: the agent user's home (for ~ and $HOME). cwd: the working
    folder that the request names (for a relative path)."""
    if not isinstance(command, str) or not command.strip() or len(command) > COMMAND_MAX:
        raise Refused("command required (at most %d characters)" % COMMAND_MAX)
    if CONTROL_RE.search(command):
        raise Refused("the command has a control character or a newline")
    expanded, run_text, parts = rewrite(command, home)
    if not any(p["sudo"] for p in parts):
        raise Refused("the command must have a part that starts with sudo")
    tokens = shell_tokens(expanded)
    plan = {"script_path": None, "script": None, "shell": None, "args": [], "run": run_text.strip(), "cwd": cwd,
            "compound": False, "unsudo": sorted({p["word"] for p in parts if not p["sudo"] and p["word"] != "cd"})}
    rest = tokens
    if len(tokens) > 3 and tokens[0] == "cd" and tokens[2] == "&&" and not is_operator(tokens[1]):
        plan["cwd"] = resolve(tokens[1], cwd)
        rest = tokens[3:]
    simple = (not any(is_operator(t) for t in rest) and "$" not in expanded and "`" not in expanded
              and sum(1 for p in parts if p["word"] != "cd") == 1)
    plan["compound"] = not simple or rest is not tokens  # a script plan below sets it back to False
    if not simple or not rest or rest[0] != "sudo" or len(rest) < 2 or rest[1].startswith("-"):
        return plan
    words = rest[1:]
    path = None
    if len(words) > 1 and words[0] in SHELLS and not words[1].startswith("-"):
        path = resolve(words[1], plan["cwd"])
        plan["shell"], plan["args"] = SHELLS[words[0]], words[2:]
    elif "/" in words[0]:
        candidate = resolve(words[0], plan["cwd"])
        if os.path.isfile(candidate):
            try:
                head = reader(candidate)
            except Refused:
                head = b""  # a large program or a file the agent user cannot read: not a script to copy
            if head.startswith(b"#!"):
                path, plan["args"] = candidate, words[1:]
                interp = head[2:].split(b"\n", 1)[0].decode(errors="replace").split()
                name = interp[1] if interp and interp[0].endswith("/env") and len(interp) > 1 else (interp or [""])[0]
                plan["shell"] = SHELLS.get(name) or SHELLS.get(os.path.basename(name)) if interp else None
                plan["interpreter"] = " ".join(interp)
    if path is None:
        return plan
    plan["script_path"] = path
    plan["script"] = reader(path)
    plan["compound"] = False
    return plan


def run_argv(plan: dict, command: str, copy: Path | None) -> tuple[list[str], str | None, dict]:
    """(argv, executable, extra env) to run a plan as root. A script runs from its copy: a shell script is
    sourced by `<shell> -c '. "$PASSKEY_SUDO_SCRIPT"' <original path> <args>`, so $0 is the original path;
    another #! script runs its copy directly (argv[0] is the original path). Another command runs as
    `bash -c <run text>` (the line without its leading sudo words)."""
    if plan["script_path"] is None:
        return ["/bin/bash", "-c", plan.get("run") or command], None, {}
    if plan["shell"]:
        return ([plan["shell"], "-c", '. "$PASSKEY_SUDO_SCRIPT"', plan["script_path"], *plan["args"]], None,
                {"PASSKEY_SUDO_SCRIPT": str(copy)})
    return [plan["script_path"], *plan["args"]], str(copy), {}


def default_runner(argv: list[str], executable: str | None, env: dict, cwd: str, timeout: float) -> dict:
    """Run argv (stdin /dev/null, stdout and stderr together) with a timeout: the process group gets
    SIGTERM, then SIGKILL. Keeps the first OUTPUT_HEAD and the last OUTPUT_TAIL bytes of the output."""
    proc = subprocess.Popen(argv, executable=executable, env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    head, tail, total = bytearray(), bytearray(), 0

    def pump():
        nonlocal total
        for chunk in iter(lambda: proc.stdout.read1(65536), b""):
            total += len(chunk)
            room = OUTPUT_HEAD - len(head)
            if room > 0:
                head.extend(chunk[:room])
                chunk = chunk[room:]
            tail.extend(chunk)
            del tail[:-OUTPUT_TAIL]

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        for sig, wait in ((signal.SIGTERM, 10), (signal.SIGKILL, 10)):
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                break
            try:
                proc.wait(timeout=wait)
                break
            except subprocess.TimeoutExpired:
                continue
    reader.join(timeout=10)
    proc.stdout.close()
    skipped = total - len(head) - len(tail)
    output = bytes(head) + (f"\n[... {skipped} bytes ...]\n".encode() if skipped > 0 else b"") + bytes(tail)
    return {"exit_code": proc.returncode, "timed_out": timed_out, "output": output, "output_size": total}


# ---- the helper ----------------------------------------------------------------------------------

class Helper:
    def __init__(self, cfg: Config, runner=default_runner, clock=time.time, reader=None, background=True):
        self.cfg, self.runner, self.clock, self.background = cfg, runner, clock, background
        self.reader = reader or (lambda path: read_as_agent(path, cfg))
        self.lock = threading.Lock()
        self.pending: dict[str, dict] = {}
        self.used: dict[str, float] = {}
        self.running: dict[str, dict] = {}
        self.version = file_sha256(__file__)  # deploy-all.sh compares it with the helper file of the repo
        for sub in ("", "scripts", "results"):
            (cfg.state_dir / sub).mkdir(mode=0o700, parents=True, exist_ok=True)

    # state files
    @property
    def credentials_file(self) -> Path:
        return self.cfg.state_dir / "credentials.json"

    def credentials(self) -> list[dict]:
        try:
            data = json.loads(self.credentials_file.read_text())
        except FileNotFoundError:
            return []
        return data if isinstance(data, list) else []

    def save_credentials(self, creds: list[dict]) -> None:
        write_private(self.credentials_file, json.dumps(creds, indent=1).encode())

    def log(self, event: str, **fields) -> None:
        line = json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock())),
                           "event": event, **fields}, default=str)
        fd = os.open(self.cfg.state_dir / "log.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, (line + "\n").encode())
        finally:
            os.close(fd)

    def _prune(self) -> None:
        now = self.clock()
        for rid in [r for r, req in self.pending.items() if req["expires"] <= now]:
            self._drop(self.pending.pop(rid))
            self.used[rid] = now
        for rid in [r for r, t in self.used.items() if t < now - 86400]:
            del self.used[rid]

    @staticmethod
    def _drop(req: dict) -> None:
        if req.get("copy"):
            Path(req["copy"]).unlink(missing_ok=True)

    # protocol
    def agent_home(self) -> str | None:
        """The agent user's home (for ~ and $HOME): from the config; a test run that is not root: $HOME."""
        if self.cfg.agent_user:
            try:
                return self.cfg.agent()[3]
            except (KeyError, ImportError):
                return None
        return None if os.geteuid() == 0 else str(Path.home())

    def handle(self, msg, peer_uid: int | None = None) -> dict:
        op = msg.get("op") if isinstance(msg, dict) else None
        try:
            if op == "request":
                return self.op_request(msg, peer_uid)
            if op == "approve":
                return self.op_approve(msg, peer_uid)
            if op == "result":
                return self.op_result(msg)
            if op == "info":
                return {"ok": True, "host": self.cfg.host, "rp_id": self.cfg.rp_id, "origin": self.cfg.origin,
                        "version": self.version, "features": ["batch", "no-num"],
                        "credentials": [{k: c.get(k) for k in ("fingerprint", "label", "alg", "enrolled")}
                                        for c in self.credentials()]}
            raise Refused("unknown op")
        except Refused as e:
            self.log("refused", op=op, id=msg.get("id") if isinstance(msg, dict) else None, reason=str(e),
                     peer_uid=peer_uid)
            reply = {"ok": False, "text": str(e)}
            if isinstance(e, NeedCwd):
                reply["need_cwd"] = e.path
            return reply
        except Exception as e:  # noqa: BLE001  a bad message must not stop the helper; it is refused
            self.log("error", op=op, error=f"{type(e).__name__}: {e}", peer_uid=peer_uid)
            return {"ok": False, "text": f"refused (internal error: {type(e).__name__})"}

    def op_request(self, msg: dict, peer_uid=None) -> dict:
        num = msg.get("num")  # the work item of the command, or None (a command typed in the dashboard)
        if num is not None and (type(num) is not int or num < 0):
            raise Refused("num: a work item number or null")
        command = msg.get("command")
        cwd = check_cwd(msg.get("cwd"))
        plan = plan_command(command, self.reader, self.agent_home(), cwd)
        digest = command_hash(self.cfg.host, command, plan["script"], cwd)
        warnings = []
        if plan["compound"]:
            warnings.append("The whole line runs as root, as one bash -c command. Scripts in it are not frozen: "
                            "they run as they are at that time.")
            if plan["unsudo"]:
                warnings.append("These parts have no sudo, but run as root too (files that they make belong to "
                                "root): " + ", ".join(plan["unsudo"]) + ".")
        if os.geteuid() == 0 or self.cfg.agent_user:
            try:
                uid, _, groups, _ = self.cfg.agent()
                for token in shell_tokens(rewrite(command, self.agent_home())[0]):
                    if token.startswith("/") and token != plan["script_path"] and writable_by(token, uid, groups):
                        warnings.append(f"The agent user can change {token} after you approve.")
            except KeyError:
                pass
        if plan.get("interpreter") and not plan["shell"]:
            warnings.append(f"The script runs with {plan['interpreter']}.")
        with self.lock:
            self._prune()
            if len(self.pending) >= PENDING_MAX:
                raise Refused("too many pending requests: wait for them to expire")
            rid = secrets.token_hex(16)
            challenge = secrets.token_bytes(16) + bytes.fromhex(digest)
            copy = None
            if plan["script"] is not None:
                copy = self.cfg.state_dir / "scripts" / rid
                write_private(copy, plan["script"], 0o700)
            req = {"id": rid, "num": num, "command": command, "cwd": cwd,
                   "plan": {k: v for k, v in plan.items() if k != "script"},
                   "hash": digest, "challenge": challenge, "copy": str(copy) if copy else None,
                   "created": self.clock(), "expires": self.clock() + REQUEST_TTL, "peer_uid": peer_uid}
            self.pending[rid] = req
        self.log("request", id=rid, num=num, command=command, hash=digest, script_path=plan["script_path"],
                 script_sha256=hashlib.sha256(plan["script"]).hexdigest() if plan["script"] is not None else None,
                 peer_uid=peer_uid)
        script_text = plan["script"].decode("utf-8", errors="replace") if plan["script"] is not None else None
        return {"ok": True, "id": rid, "host": self.cfg.host, "num": num, "command": command, "hash": digest,
                "challenge": b64u(challenge), "rp_id": self.cfg.rp_id, "expires_in": REQUEST_TTL,
                "script_path": plan["script_path"], "script": script_text, "warnings": warnings, "cwd": cwd,
                "run_cwd": plan["cwd"], "run": None if plan["script_path"] else plan["run"],
                "timeout": RUN_TIMEOUT, "allow_credentials": [c["id"] for c in self.credentials() if c.get("id")]}

    def op_approve(self, msg: dict, peer_uid=None) -> dict:
        rid = msg.get("id")
        if not isinstance(rid, str) or not ID_RE.fullmatch(rid):
            raise Refused("request id required")
        with self.lock:
            req = self.pending.pop(rid, None)  # one attempt for each challenge
            if req is None:
                raise Refused("this request was already used" if rid in self.used else "unknown or expired request")
            self.used[rid] = self.clock()
        try:
            if self.clock() >= req["expires"]:
                raise Refused("the request expired: ask again")
            if msg.get("host") != self.cfg.host:
                raise Refused(f"this request is for host {self.cfg.host}, not {str(msg.get('host'))[:64]}")
            given = msg.get("hash")
            if not isinstance(given, str) or not HASH_RE.fullmatch(given) or not hmac.compare_digest(given, req["hash"]):
                raise Refused("the command changed (hash differs)")
            challenge = req["challenge"]
            if "batch" in msg:
                challenge = batch_challenge(msg["batch"])
                own = [e for e in msg["batch"] if e["id"] == rid]
                if len(own) != 1:
                    raise Refused("this request is not in the batch (or twice)")
                if (own[0]["host"] != self.cfg.host or own[0]["hash"] != req["hash"]
                        or not hmac.compare_digest(own[0]["challenge"], b64u(req["challenge"]))):
                    raise Refused("the batch entry of this request differs (host, challenge or hash)")
            script = Path(req["copy"]).read_bytes() if req["copy"] else None
            if command_hash(self.cfg.host, req["command"], script, req.get("cwd")) != req["hash"]:
                raise Refused("the stored script copy changed")
            cred = msg.get("credential")
            if not isinstance(cred, dict):
                raise Refused("credential required")
            cred_id = b64u(unb64u(cred.get("id"), "credential id", 2048))
            with self.lock:
                creds = self.credentials()
                stored = next((c for c in creds if c.get("id") == cred_id), None)
                if stored is None:
                    raise Refused("this passkey is not enrolled on " + self.cfg.host)
                client_data = unb64u(cred.get("client_data_json"), "client_data_json", 8192)
                auth_raw = unb64u(cred.get("authenticator_data"), "authenticator_data", 8192)
                signature = unb64u(cred.get("signature"), "signature", 2048)
                check_client_data(client_data, "webauthn.get", self.cfg, challenge)
                auth = parse_auth_data(auth_raw)
                check_auth_data(auth, self.cfg)
                verify_signature(unb64u(stored["spki"], "spki", 8192), auth_raw + hashlib.sha256(client_data).digest(),
                                 signature)
                old = int(stored.get("sign_count") or 0)
                if (auth["counter"] or old) and auth["counter"] <= old:
                    raise Refused("the sign counter did not increase (a cloned passkey?)")
                stored["sign_count"] = auth["counter"]
                stored["last_used"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock()))
                self.save_credentials(creds)
        except Refused:
            self._drop(req)
            raise
        self.log("approved", id=rid, num=req["num"], command=req["command"], hash=req["hash"],
                 credential=stored.get("fingerprint"), counter=auth["counter"], peer_uid=peer_uid,
                 batch=len(msg["batch"]) if "batch" in msg else None)
        self.running[rid] = {"state": "running", "started": self.clock()}
        if self.background:
            threading.Thread(target=self._run, args=(req,), daemon=True).start()
        else:
            self._run(req)
        return {"ok": True, "id": rid, "state": "running", "host": self.cfg.host}

    def _run(self, req: dict) -> None:
        rid = req["id"]
        copy = Path(req["copy"]) if req["copy"] else None
        argv, executable, extra = run_argv(req["plan"], req["command"], copy)
        env = {"PATH": SAFE_PATH, "HOME": ROOT_HOME, "USER": "root", "LOGNAME": "root", "SHELL": "/bin/bash",
               "LANG": ROOT_LANG, "TERM": "dumb", "PASSKEY_SUDO_REQUEST": rid, **extra}
        cwd = "/"
        try:
            uid, gid, _, home = self.cfg.agent()
            env.update(SUDO_USER=self.cfg.agent_user, SUDO_UID=str(uid), SUDO_GID=str(gid))
            cwd = home
        except (KeyError, ImportError):
            pass
        if req["plan"].get("cwd"):
            cwd = req["plan"]["cwd"]
        elif req["plan"]["script_path"]:
            cwd = os.path.dirname(req["plan"]["script_path"]) or "/"
        if not os.path.isdir(cwd):
            cwd = "/"
        started = self.clock()
        try:
            out = self.runner(argv, executable, env, cwd, RUN_TIMEOUT)
        except Exception as e:  # noqa: BLE001  the result must say why
            out = {"exit_code": None, "timed_out": False, "output": f"passkey-sudo: cannot run: {e}".encode(),
                   "output_size": 0}
        text = out["output"].decode("utf-8", errors="replace")
        result = {"ok": True, "id": rid, "state": "done", "host": self.cfg.host, "num": req["num"],
                  "command": req["command"], "exit_code": out["exit_code"], "timed_out": out["timed_out"],
                  "output_tail": text[-RESULT_TAIL:], "output_size": out.get("output_size", len(out["output"])),
                  "started": started, "finished": self.clock()}
        write_private(self.cfg.state_dir / "results" / f"{rid}.json", json.dumps(result).encode())
        self.log("finished", id=rid, num=req["num"], exit_code=out["exit_code"], timed_out=out["timed_out"],
                 output=text)
        self.running.pop(rid, None)
        if copy is not None:
            copy.unlink(missing_ok=True)

    def op_result(self, msg: dict) -> dict:
        rid = msg.get("id")
        if not isinstance(rid, str) or not ID_RE.fullmatch(rid):
            raise Refused("request id required")
        path = self.cfg.state_dir / "results" / f"{rid}.json"
        if path.exists():
            return json.loads(path.read_text())
        if rid in self.running:
            return {"ok": True, "id": rid, "state": "running", "host": self.cfg.host}
        if rid in self.pending:
            return {"ok": True, "id": rid, "state": "pending", "host": self.cfg.host}
        raise Refused("unknown request")


# ---- enrollment (root, in a terminal) ------------------------------------------------------------

def read_keys(path: Path) -> list[dict]:
    """The entries of a key file (written by the dashboard: a JSON list). No symlink, at most KEYS_MAX bytes."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refused(f"{path} is not a file")
        data = os.read(fd, KEYS_MAX + 1)
    finally:
        os.close(fd)
    try:
        entries = json.loads(data[:KEYS_MAX])
    except ValueError:
        raise Refused(f"{path} is not a JSON key file") from None
    return entries if isinstance(entries, list) else []


def describe(cred: dict) -> str:
    aaguid = cred.get("aaguid") or ""
    kind = KNOWN_AAGUIDS.get(aaguid, "unknown authenticator" if aaguid.strip("0-") else "no AAGUID")
    return (f"  fingerprint:  {cred['fingerprint']}\n  label:        {cred.get('label') or '-'}\n"
            f"  algorithm:    {cred['alg']}\n  authenticator: {kind} ({aaguid or '-'})\n"
            f"  created:      {cred.get('created') or '-'}")


def enroll(cfg: Config, keys: list[dict], wanted: str | None, ask, say=print, yes: bool = False) -> int:
    """Add the keys of a key file to the root-owned credentials after a y/N for each. Returns the count.
    yes (only with a fingerprint): enroll the key of that fingerprint without the y/N. The fingerprint itself is
    the confirmation: the user compared it in the command that they approved (sudo or a passkey approval)."""
    if yes and not wanted:
        raise Refused("enroll --yes needs a fingerprint")
    helper_state = Helper(cfg, runner=None)
    creds = helper_state.credentials()
    known = {c.get("id") for c in creds}
    candidates, bad = [], 0
    for entry in keys:
        try:
            cred = registration_to_credential(entry, cfg)
        except Refused as e:
            bad += 1
            say(f"Skipped a key entry: {e}")
            continue
        if wanted and cred["fingerprint"] != wanted.lower():
            continue
        if cred["id"] in known:
            say(f"Already enrolled: {cred['fingerprint']}")
            continue
        candidates.append(cred)
    if wanted and not candidates:
        say(f"No new key with fingerprint {wanted} in the key file.")
        return 0
    if len(candidates) > 1:
        say(f"Note: {len(candidates)} new keys are in the key file. Enroll only keys that you made yourself.")
    added = 0
    for cred in candidates:
        say(f"Passkey for root commands on {cfg.host} (rpId {cfg.rp_id}):\n{describe(cred)}")
        say("Compare the fingerprint with the one that the dashboard showed when you made the passkey.")
        if yes or ask(f"Enroll {cred['fingerprint']}? [y/N] ").strip().lower() in ("y", "yes"):
            creds.append(cred)
            helper_state.save_credentials(creds)
            helper_state.log("enrolled", credential=cred["fingerprint"], label=cred.get("label"))
            say(f"Enrolled {cred['fingerprint']}.")
            added += 1
        else:
            say("Not enrolled.")
    return added


def enroll_main(cfg: Config, keys: Path, fp: str | None, yes: bool, say=print, interactive=None) -> int:
    """`passkey-sudo enroll`. With a fingerprint and no TTY on stdin (a passkey approval runs install.sh), it
    enrolls that key without the y/N: input() would get EOF. Exit 0 when the key of the fingerprint is
    enrolled (now or before), or when any key was added without a fingerprint."""
    if yes and not fp:
        say("passkey-sudo enroll: --yes needs a fingerprint.")
        return 2
    if interactive is None:
        interactive = sys.stdin.isatty()
    yes = yes or bool(fp and not interactive)
    added = enroll(cfg, read_keys(keys), fp, input, say=say, yes=yes)
    if fp:
        have = {c.get("fingerprint") for c in Helper(cfg, runner=None).credentials()}
        return 0 if fp.lower() in have else 1
    return 0 if added else 1


def revoke(cfg: Config, fp: str, say=print) -> bool:
    helper_state = Helper(cfg, runner=None)
    creds = helper_state.credentials()
    keep = [c for c in creds if c.get("fingerprint") != fp.lower()]
    if len(keep) == len(creds):
        say(f"No enrolled passkey has fingerprint {fp}.")
        return False
    helper_state.save_credentials(keep)
    helper_state.log("revoked", credential=fp.lower())
    say(f"Revoked {fp}.")
    return True


# ---- socket server and client --------------------------------------------------------------------

SOL_LOCAL = 0  # macOS <sys/un.h>: the level of LOCAL_PEERCRED (the socket module has no name for it)
LOCAL_PEERCRED = getattr(socket, "LOCAL_PEERCRED", 0x001)
XUCRED_VERSION = 0
XUCRED = struct.Struct("=IIh2x16I")  # struct xucred: cr_version, cr_uid, cr_ngroups, cr_groups[16]


def peer_uid(sock: socket.socket, platform: str = sys.platform) -> int:
    """The uid of the process at the other end of a UNIX socket. Linux: SO_PEERCRED (pid, uid, gid).
    macOS and the BSDs: LOCAL_PEERCRED, a struct xucred (getpeereid(3) reads the same). Another system:
    OSError (the helper then refuses the connection)."""
    if platform.startswith("linux"):
        creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        return struct.unpack("3i", creds)[1]
    if platform == "darwin" or "bsd" in platform:
        return xucred_uid(sock.getsockopt(SOL_LOCAL, LOCAL_PEERCRED, XUCRED.size))
    raise OSError(f"no peer credential check on {platform}")


def xucred_uid(data: bytes) -> int:
    """cr_uid of a struct xucred; OSError if the data is short or has another version."""
    if len(data) < 8:
        raise OSError("LOCAL_PEERCRED: short answer")
    version, uid = struct.unpack_from("=II", data)
    if version != XUCRED_VERSION:
        raise OSError(f"LOCAL_PEERCRED: xucred version {version}")
    return uid


def python_risks(uid: int, groups: list[int], executable: str | None = None, stdlib: str | None = None,
                 limit: int = 20, extra=()) -> list[str]:
    """The paths that a user (uid, groups) can change and that a root `python -I` loads: the real executable,
    the standard library (all its files), the paths of `extra` (the path that the install script runs, which can
    be a wrapper or a link) and each folder above them. [] means: safe to run as root.
    (Homebrew's Python belongs to the user that installed Homebrew: refused for that user.)"""
    executable = os.path.realpath(executable or sys.executable)
    stdlib = os.path.realpath(stdlib or os.path.dirname(os.__file__))
    found: list[str] = []

    def check(path: str) -> None:
        if len(found) < limit and path not in found and writable_by(path, uid, groups):
            found.append(path)

    for start in (executable, stdlib, *extra):
        path = os.path.abspath(start)
        while True:
            check(path)
            parent = os.path.dirname(path)
            if parent == path:
                break
            path = parent
    for folder, dirs, files in os.walk(stdlib):
        for name in dirs + files:
            check(os.path.join(folder, name))
        if len(found) >= limit:
            break
    return found


def read_line(sock: socket.socket, limit: int = MSG_MAX) -> bytes:
    data = bytearray()
    while b"\n" not in data:
        chunk = sock.recv(65536)
        if not chunk:
            break
        data.extend(chunk)
        if len(data) > limit:
            raise Refused("message too large")
    return bytes(data).split(b"\n", 1)[0]


def serve(cfg: Config, runner=default_runner) -> None:
    """Listen on cfg.socket_path. Not root: a test run (no chown); runner: the command runner (tests)."""
    helper = Helper(cfg, runner=runner)
    uid, gid, _, _ = cfg.agent()
    allowed = {0, uid}

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            sock = self.request
            sock.settimeout(30)
            try:
                who = peer_uid(sock)
                if who not in allowed:
                    reply = {"ok": False, "text": "this user may not use passkey-sudo"}
                else:
                    try:
                        msg = json.loads(read_line(sock))
                    except (ValueError, Refused):
                        msg = None
                    reply = helper.handle(msg, who) if isinstance(msg, dict) else {"ok": False, "text": "bad message"}
                sock.sendall(json.dumps(reply).encode() + b"\n")
            except OSError:
                pass

    class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

    path = cfg.socket_path
    root = os.geteuid() == 0  # not root: a test run with a scratch socket
    path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    if root:
        os.chown(path.parent, 0, gid)
        os.chmod(path.parent, 0o750)
    path.unlink(missing_ok=True)
    old = os.umask(0o177)
    try:
        server = Server(str(path), Handler)
    finally:
        os.umask(old)
    if root:
        os.chown(path, 0, gid)
    os.chmod(path, 0o660)
    helper.log("start", host=cfg.host, rp_id=cfg.rp_id, origin=cfg.origin, agent_user=cfg.agent_user)
    server.serve_forever()


def call_socket(msg: dict, path: Path = SOCKET_PATH, timeout: float = 30) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(path))
        sock.sendall(json.dumps(msg).encode() + b"\n")
        return json.loads(read_line(sock))


def client_main(cfg: Config) -> int:
    try:
        msg = json.loads(sys.stdin.buffer.read(MSG_MAX + 1)[:MSG_MAX])
        reply = call_socket(msg, cfg.socket_path)
    except (OSError, ValueError, Refused) as e:
        reply = {"ok": False, "text": f"passkey-sudo-client: {type(e).__name__}: {e}"}
    print(json.dumps(reply))
    return 0 if reply.get("ok") else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="passkey-sudo", description="Run a sudo command after a passkey approval.")
    parser.add_argument("--config", type=Path, default=CONFIG_FILE)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the root helper (systemd)")
    sub.add_parser("client", help="send one JSON request (stdin) to the socket; print the answer")
    p = sub.add_parser("enroll", help="enroll passkeys of a key file (asks y/N for each)")
    p.add_argument("fingerprint", nargs="?")
    p.add_argument("--yes", action="store_true",
                   help="no y/N for the key of FINGERPRINT (needed); also the default with no TTY on stdin")
    p.add_argument("--keys", type=Path, help="key file (default: ~<agent user>/.local/state/passkey-sudo/keys.json)")
    sub.add_parser("list", help="list the enrolled passkeys")
    p = sub.add_parser("revoke", help="remove an enrolled passkey")
    p.add_argument("fingerprint")
    p = sub.add_parser("check-python", help="list the files of this Python that a user can change (install)")
    p.add_argument("--agent", required=True)
    p.add_argument("--path", action="append", default=[], help="also check this path (the python that runs)")
    args = parser.parse_args(argv)
    if args.cmd == "check-python":
        import pwd
        entry = pwd.getpwnam(args.agent)
        risks = python_risks(entry.pw_uid, os.getgrouplist(entry.pw_name, entry.pw_gid), extra=args.path)
        for path in risks:
            print(f"{args.agent} can change {path}")
        return 1 if risks else 0
    cfg = Config.load(args.config)
    if args.cmd == "client":
        return client_main(cfg)
    if os.geteuid() != 0:
        print("passkey-sudo: run this as root (sudo).", file=sys.stderr)
        return 1
    if not cfg.agent_user:
        print(f"passkey-sudo: no agent_user in {args.config}: run install.sh again.", file=sys.stderr)
        return 1
    try:
        if args.cmd == "serve":
            serve(cfg)
            return 0
        if args.cmd == "enroll":
            keys = args.keys or Path(cfg.agent()[3]) / ".local/state/passkey-sudo/keys.json"
            return enroll_main(cfg, keys, args.fingerprint, args.yes)
        if args.cmd == "list":
            creds = Helper(cfg, runner=None).credentials()
            print(f"{len(creds)} passkey(s) enrolled on {cfg.host} (rpId {cfg.rp_id}, origin {cfg.origin}):")
            for cred in creds:
                print(describe(cred) + f"\n  enrolled:     {cred.get('enrolled')}  last used: {cred.get('last_used', '-')}")
            return 0
        if args.cmd == "revoke":
            return 0 if revoke(cfg, args.fingerprint) else 1
    except (Refused, OSError) as e:
        print(f"passkey-sudo: {e}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
