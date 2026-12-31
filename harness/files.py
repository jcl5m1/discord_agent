"""Per-instance shared files: one persistent folder per channel where its agent
keeps charts, logs, reports and data for that discussion, served read-only at a
stable public URL.

    data/files/<instance-slug>/<path>
        -> {PUBLIC_BASE_URL}/agents/<instance-slug>/<token>/files/<path>

The token is the instance's web token (the same one that guards its live web
pages), so links are public but unguessable. Image links posted in Discord show
inline. A directory URL (including the root) returns an index page.

Where PUBLIC_BASE_URL is unset and the dashboard runs (DASHBOARD_ENABLED), the dashboard server
serves the folders on the tailnet instead (#2408, harness/dashboard_server.py):

    data/files/<instance-slug>/<path>
        -> https://<tailnet name>:<DASHBOARD_PORT>/f/<files token>/<instance-slug>/<path>

The files token (config.DASHBOARD_FILES_TOKEN_FILE) is not the dashboard token.

Source gate (#2890): in the channels of FILES_GATE_CHANNELS, a file that is or holds a picture is sent only with a
record in the channel's sources.json (mode FILES_GATE: off | shadow | on; see "source gate" below).

    python -m harness.files check <channel>     the files that mode "on" refuses, with counts
"""

from __future__ import annotations

import argparse
import asyncio
import fnmatch
import hashlib
import html
import json
import logging
import mimetypes
import os
import re
import secrets
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from aiohttp import web

from . import config

log = logging.getLogger("discord_agent.files")

FILES_DIR = config.DATA_DIR / "files"


def slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9-_]", "-", name.lower()).strip("-")
    return s or "agent"


def files_dir(instance_slug: str) -> Path:
    return FILES_DIR / instance_slug


def files_url(instance_slug: str, token: str) -> str | None:
    if not config.PUBLIC_BASE_URL:
        return None
    return f"{config.PUBLIC_BASE_URL}/agents/{instance_slug}/{token}/files/"


def load_files_token(path: Path | None = None) -> str:
    """The secret of the tailnet files link (#2408). Made once (mode 600) by the first process that needs it
    (the bot or the dashboard server), then kept, so the links stay the same across restarts."""
    path = path or config.DASHBOARD_FILES_TOKEN_FILE
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:  # the other process made it just now
            pass
        else:
            with os.fdopen(fd, "w") as f:
                f.write(secrets.token_urlsafe(24))
    return path.read_text().strip()


_TAILNET_RETRY = 600  # seconds before a failed `tailscale status` is tried again
_tailnet: list = [None, 0.0]  # [name or None, time of the last failed try]


def tailnet_name() -> str | None:
    """This machine's MagicDNS name (e.g. host.tailnet.ts.net) from `tailscale status`, or None. A name is kept;
    after a failure the command runs again only after _TAILNET_RETRY seconds."""
    if _tailnet[0] or time.time() - _tailnet[1] < _TAILNET_RETRY:
        return _tailnet[0]
    try:
        out = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=10).stdout
        name = str(json.loads(out)["Self"]["DNSName"]).rstrip(".")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        name = ""
    if name:
        _tailnet[0] = name
    else:
        _tailnet[1] = time.time()
    return _tailnet[0]


def tailnet_files_url(instance_slug: str) -> str | None:
    """The tailnet link of the instance's folder on the dashboard port (#2408), or None when the dashboard is
    off or Tailscale gives no name. It opens only on the user's tailnet devices."""
    if not config.DASHBOARD_ENABLED:
        return None
    name = tailnet_name()
    if not name:
        return None
    return f"https://{name}:{config.DASHBOARD_PORT}/f/{load_files_token()}/{instance_slug}/"


def link_base(instance_slug: str, token: str) -> tuple[str | None, bool]:
    """(the folder link, True when it is the tailnet link): the public link where PUBLIC_BASE_URL is set, else
    the tailnet link of the dashboard server, else (None, False)."""
    public = files_url(instance_slug, token)
    if public:
        return public, False
    tailnet = tailnet_files_url(instance_slug)
    return tailnet, tailnet is not None


def resolve(instance_slug: str, rel: str) -> Path | None:
    """Path inside the instance's folder, or None if it would escape it."""
    root = files_dir(instance_slug).resolve()
    target = (root / rel.lstrip("/")).resolve()
    if target != root and not target.is_relative_to(root):
        return None
    return target


@dataclass
class Entry:
    path: str  # relative to the instance folder, '/'-separated
    size: int
    mtime: float


def listing(instance_slug: str, sub: str = "") -> list[Entry]:
    """Files under the folder (or a subfolder), newest first."""
    base = resolve(instance_slug, sub)
    root = files_dir(instance_slug).resolve()
    if base is None or not base.is_dir():
        return []
    out = []
    for p in base.rglob("*"):
        if p.is_file() and not any(part.startswith(".") for part in p.relative_to(root).parts):
            st = p.stat()
            out.append(Entry(p.relative_to(root).as_posix(), st.st_size, st.st_mtime))
    return sorted(out, key=lambda e: e.mtime, reverse=True)


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def index_html(instance_slug: str, sub: str, base_url: str) -> str:
    """Directory index: base_url is the .../files/ URL prefix."""
    entries = listing(instance_slug, sub)
    root = files_dir(instance_slug)
    rows = "\n".join(
        f'<tr><td><a href="{html.escape(base_url + e.path)}">{html.escape(e.path)}</a></td>'
        f"<td>{human_size(e.size)}</td>"
        f"<td>{time.strftime('%Y-%m-%d %H:%M', time.localtime(e.mtime))}</td>"
        f"{'<td>no source record</td>' if unrecorded(instance_slug, root / e.path) else ''}</tr>"
        for e in entries
    ) or '<tr><td colspan="3">(empty)</td></tr>'
    title = html.escape(f"{instance_slug} files" + (f" / {sub}" if sub else ""))
    return (
        f"<!doctype html><meta charset=utf-8><title>{title}</title>"
        "<style>body{font:14px system-ui;margin:2em}td{padding:2px 12px 2px 0}"
        "a{text-decoration:none}</style>"
        f"<h2>{title}</h2><table><tr><th align=left>file</th><th align=left>size</th>"
        f"<th align=left>modified</th></tr>{rows}</table>"
    )


# ------------------------------------------------------------------ source gate (#2890)
# In a gated channel (config.FILES_GATE_CHANNELS) a file that is or holds a picture needs a record in the channel's
# sources.json: {"version": 1, "files": {"<path in the channel folder>": {"sha256": "...",
#   "source": "synthetic|drawing|page|capture:<id>", "made": "<UTC ISO time>", "by": "<worker>"}}}
# Every server of the folders asks gated_response(). Mode "on" fails closed: no valid record, no picture.
GATE_MODES = ("off", "shadow", "on")
NO_RECORD = "No source record"
SOURCES = "sources.json"

_PICTURE = frozenset(
    ".png .apng .jpg .jpeg .jpe .jfif .gif .webp .bmp .dib .tif .tiff .heic .heif .avif .jxl .jp2 .j2k .ico .cur .psd .tga "
    ".ppm .pgm .pbm .pnm .xbm .xpm .exr .hdr .dng .raw .cr2 .cr3 .nef .arw .orf .rw2".split())
_VIDEO = frozenset(".mp4 .m4v .mov .webm .mkv .avi .mpg .mpeg .3gp .ogv .wmv .flv .mts .m2ts .h264 .h265 .hevc .mjpeg".split())
_CONTAINER = frozenset(
    ".pdf .ps .eps .ai .rtf .zip .tar .tgz .gz .svgz .bz2 .xz .zst .br .lz4 .7z .rar .docx .pptx .xlsx .odt .odp .ods "
    ".epub .npz".split())
_MAGIC = (
    (re.compile(rb"\x89PNG|\xff\xd8\xff|GIF8[79]a|RIFF....WEBP|BM.{4}\0\0\0\0|II\*\0|MM\0\*|\0\0\0\x0cjP|P[1-7]\s+[\d#W]"
                rb"|....ftyp(?:hei|hev|mif1|msf1|avi)", re.S), "picture"),
    (re.compile(rb"....(?:ftyp|moov)|\x1a\x45\xdf\xa3|RIFF....AVI |\0\0\x01[\xb3\xba]", re.S), "video"),
    (re.compile(rb"PK[\x03\x05\x07]|\x1f\x8b|BZh|\xfd7zXZ|\x28\xb5\x2f\xfd|7z\xbc\xaf|Rar!|%!PS|\{\\rtf|.{0,1000}%PDF-", re.S),
     "container"),
)
# A picture inside a text file: a data: URI that is not a font, plain text, audio or a readable SVG, or the base64
# start of a PNG, JPEG, GIF, WebP, TIFF, MP4/HEIC or WebM file (JSON, notebooks, mail, scripts).
_EMBEDDED = re.compile(
    rb"(?i:data:(?:image|video)/(?!svg\+xml)[^,\"'<>]{0,200},)\s{0,9}[\w+/%=-]{8}"
    rb"|(?i:data:(?!font/|audio/|application/(?:font|x-font|vnd\.ms-fontobject|json|javascript)"
    rb"|text/(?:css|plain|csv|javascript))[^,\"'<>]{0,200};\s?base64,)\s{0,9}[\w+/%=-]{8}"
    rb"|(?:iVBORw0KGgo|/9j/|R0lGOD[dl]h|UklGR|SUkqA|TU0AK|GkXfo|AAAA[\w+/]{2}Z0eX)[\w+/%=]{8}")
_CHUNK = 1024 * 1024
_OVERLAP = 512  # longer than any _EMBEDDED match

_facts: dict[tuple, dict] = {}  # stat key -> {"kind": .., "sha": ..}
_records: dict[str, tuple] = {}  # channel -> (stat key, entries, error)
_logged: set[tuple] = set()


def gate_settings() -> tuple[str, list[str]]:
    """(mode, channel patterns). data/files_gate.json ({"mode": "on", "channels": "a,b-*"}; both optional) wins over
    the environment and applies at once. A setting that can not be read means "on" (fail closed)."""
    mode, channels = config.FILES_GATE, config.FILES_GATE_CHANNELS
    try:
        data = json.loads(config.FILES_GATE_FILE.read_text())
        mode, channels = data.get("mode", mode), data.get("channels") or channels
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError, RecursionError):
        mode = "on"
    mode = str(mode).strip().lower()
    if not isinstance(channels, str):
        channels = config.FILES_GATE_CHANNELS
    return mode if mode in GATE_MODES else "on", [c.strip().lower() for c in channels.split(",") if c.strip()]


def _home(instance_slug: str, target: Path) -> tuple[str, str | None]:
    """(the channel that really holds the resolved target, the path in it); a link from another channel does not
    count. ("", None): in no channel folder."""
    top = FILES_DIR.resolve()
    if target.is_relative_to(top):
        parts = target.relative_to(top).parts
        return (parts[0], "/".join(parts[1:])) if len(parts) > 1 else ("", None)
    root = files_dir(instance_slug).resolve()  # a channel folder that is itself a link to another disk
    if instance_slug and target.is_relative_to(root):
        return instance_slug, target.relative_to(root).as_posix()
    return "", None


def gate_mode(instance_slug: str, target: Path) -> str:
    """The mode for this file: "off" when neither the requested channel nor the channel that holds it is gated."""
    mode, patterns = gate_settings()
    names = {instance_slug.lower(), _home(instance_slug, target)[0].lower()} - {""}
    return mode if any(fnmatch.fnmatchcase(n, p) for n in names for p in patterns) else "off"


def _stat_key(path: Path, st: os.stat_result) -> tuple:
    return str(path), st.st_mtime_ns, st.st_size, st.st_ino, st.st_ctime_ns


def _find_kind(target: Path, handle) -> str:
    """Why the file needs a record: picture | video | container | binary | embedded picture; "" for plain text."""
    suffix = target.suffix.lower()
    for suffixes, kind in ((_PICTURE, "picture"), (_VIDEO, "video"), (_CONTAINER, "container")):
        if suffix in suffixes:
            return kind
    handle.seek(0)
    chunk, tail = handle.read(_CHUNK), b""
    for pattern, kind in _MAGIC:
        if pattern.match(chunk):
            return kind
    while chunk:
        if b"\0" in chunk:  # not text: it can hold a picture in a form that this check does not know
            return "binary"
        text = tail + chunk.replace(b"\\", b"")  # JSON and scripts can write "/" as "\/"
        if _EMBEDDED.search(text):
            return "embedded picture"
        tail, chunk = text[-_OVERLAP:], handle.read(_CHUNK)
    return ""


def _sha256(target: Path, handle) -> str:
    handle.seek(0)
    return hashlib.file_digest(handle, "sha256").hexdigest()


def _fact(name: str, find, target: Path, handle) -> str:
    """find(target, handle), kept while the file does not change."""
    key = _stat_key(target, os.fstat(handle.fileno()))
    known = _facts.get(key, {})
    if name in known:
        return known[name]
    value = find(target, handle)
    if _stat_key(target, os.fstat(handle.fileno())) == key:
        if len(_facts) > 20000:
            _facts.clear()
        _facts.setdefault(key, {})[name] = value
    return value


def source_records(channel: str) -> tuple[dict, str]:
    """(the entries of the channel's sources.json, "") or ({}, why there are none)."""
    path = files_dir(channel) / SOURCES
    try:
        key = _stat_key(path, path.stat())
        known = _records.get(channel)
        if known is None or known[0] != key:
            entries, error = {}, "sources.json is not valid"
            try:
                data = json.loads(path.read_bytes())
                if isinstance(data, dict) and data.get("version") == 1 and isinstance(data.get("files"), dict):
                    entries, error = data["files"], ""
            except (ValueError, RecursionError):
                pass
            known = _records[channel] = (key, entries, error)
        return known[1], known[2]
    except FileNotFoundError:
        return {}, "no sources.json"
    except OSError:
        return {}, "sources.json is not readable"


def _valid_source(entry: dict) -> bool:
    source = entry.get("source")
    if not isinstance(source, str):
        return False
    if source in ("synthetic", "drawing", "page"):
        return True
    made = entry.get("made")
    if not re.fullmatch(r"capture:\S+", source) or not isinstance(made, str) or "T" not in made:
        return False
    try:
        return not datetime.fromisoformat(made).utcoffset()  # UTC: "Z", "+00:00" or no zone
    except ValueError:
        return False


def refusal(instance_slug: str, target: Path, handle, check_hash: bool = True) -> tuple[str, str] | None:
    """The one rule of the gate, on the open file: None (send it) or (kind, reason). It does not look at the mode."""
    kind = _fact("kind", _find_kind, target, handle)
    if not kind:
        return None
    channel, rel = _home(instance_slug, target)
    if rel is None or (channel != instance_slug and gate_mode("", target) == "off"):
        return kind, "outside the gated channel folder"
    entries, error = source_records(channel)
    if error:
        return kind, error
    entry = entries.get(rel)
    if entry is None:
        return kind, "no entry"
    if not isinstance(entry, dict) or not _valid_source(entry):
        return kind, "source is not valid"
    if check_hash and entry.get("sha256") != _fact("sha", _sha256, target, handle):
        return kind, "other sha256"
    return None


def open_gated(instance_slug: str, target: Path) -> tuple[str, BinaryIO | None, int]:
    """(mode, the open file, its size) for a resolved path. In mode "on" a file is None when it is refused; the
    caller must send the open file, so that a later file at the same path is never sent. Blocking: use a thread."""
    mode = gate_mode(instance_slug, target)
    if mode == "off":
        return mode, None, 0
    try:
        handle = open(target, "rb")
    except OSError:
        return mode, None, 0
    size = os.fstat(handle.fileno()).st_size
    try:
        refused = refusal(instance_slug, target, handle)
    except Exception as e:  # fail closed; in mode "shadow" the file is served
        refused = "file", f"the check failed ({type(e).__name__})"
    if refused:
        if (mode, target) not in _logged:
            _logged.add((mode, target))
            log.warning("files gate (%s): %s %s: %s, %s", mode, "refused" if mode == "on" else "would refuse",
                        "/".join(filter(None, _home(instance_slug, target))) or target.name, *refused)
    if refused or mode != "on":
        handle.close()
        return mode, None, 0
    return mode, handle, size


async def gated_response(request: web.Request, instance_slug: str, target: Path,
                         headers: dict[str, str]) -> web.StreamResponse | None:
    """The answer for a resolved file when the gate is on for it: the file (also a Range of it), or 404. None: the
    caller serves the file as it does without a gate (mode off or shadow, or another channel)."""
    mode, handle, size = await asyncio.to_thread(open_gated, instance_slug, target)
    if mode != "on":
        return None
    if handle is None:
        return web.Response(status=404, text=NO_RECORD, headers={"Cache-Control": "no-store"})
    with handle:
        ctype, encoding = mimetypes.guess_type(target.name)
        headers = {"Content-Type": (None if encoding else ctype) or "application/octet-stream", **headers,
                   "Accept-Ranges": "bytes"}
        start, stop, status = 0, size, 200
        if "Range" in request.headers and "If-Range" not in request.headers:
            try:
                start, stop, _ = request.http_range.indices(size)
            except ValueError:
                start = stop = size
            if start >= stop:
                return web.Response(status=416, headers={"Content-Range": f"bytes */{size}"})
            status, headers["Content-Range"] = 206, f"bytes {start}-{stop - 1}/{size}"
        response = web.StreamResponse(status=status, headers=headers)
        response.content_length = stop - start
        await response.prepare(request)
        if request.method != "HEAD":
            handle.seek(start)
            while start < stop and (chunk := await asyncio.to_thread(handle.read, min(_CHUNK // 4, stop - start))):
                await response.write(chunk)
                start += len(chunk)
        await response.write_eof()
    return response


def unrecorded(instance_slug: str, path: Path) -> bool:
    """For the folder index: the file has no valid entry (the hash is not checked here, so an index stays fast)."""
    try:
        target = path.resolve()
        if gate_mode(instance_slug, target) == "off":
            return False
        with open(target, "rb") as handle:
            return refusal(instance_slug, target, handle, check_hash=False) is not None
    except (OSError, RuntimeError):
        return False


def check(instance_slug: str) -> list[tuple[str, str, str]]:
    """(path, kind, reason) of each file of the channel that mode "on" refuses."""
    out = []
    for e in sorted(listing(instance_slug), key=lambda e: e.path):
        target = resolve(instance_slug, e.path)
        if target is None:
            continue  # never served
        try:
            with open(target, "rb") as handle:
                refused = refusal(instance_slug, target, handle)
        except OSError:
            refused = "file", "not readable"
        if refused:
            out.append((e.path, *refused))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m harness.files", description="Shared files folders")
    parser.add_argument("command", choices=["check"], help="list the files that the source gate refuses in mode on")
    parser.add_argument("channel", help="the channel slug (the folder name)")
    args = parser.parse_args(argv)
    if slug(args.channel) != args.channel or not files_dir(args.channel).is_dir():
        print(f"no shared files folder: {args.channel}", file=sys.stderr)
        return 2
    mode = gate_mode(args.channel, files_dir(args.channel).resolve() / SOURCES)
    refused = check(args.channel)
    for path, kind, reason in refused:
        print(f"{reason}\t{kind}\t{path}")
    print(f"{args.channel}: {len(refused)} of {len(listing(args.channel))} files refused in mode on "
          f"(mode now: {mode}{', this channel is not gated' if mode == 'off' else ''})")
    for (reason, kind), n in Counter((r, k) for _, k, r in refused).most_common():
        print(f"{n:6}  {reason} ({kind})")
    return 1 if refused else 0


if __name__ == "__main__":
    sys.exit(main())
