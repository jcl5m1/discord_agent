"""Per-instance shared files: token check, traversal, dotfiles, index.

    .venv/bin/python -m unittest tests.test_files
"""

import asyncio
import base64
import contextlib
import gzip
import hashlib
import io
import json
import os
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from harness import config, dashboard_server, files, proxy, worklog_service
from harness.instances import Instance, InstanceManager


class FilesEndpoint(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.patch = mock.patch.object(files, "FILES_DIR", root / "files")
        self.patch.start()
        self.store = InstanceManager(root / "inst.json")
        self.store.put(Instance(channel_id=1, name="LiveKit", provider="claude", workdir=str(root),
                                web_token="tok123", port_token="pagetok"))
        folder = files.files_dir("livekit")
        (folder / "charts").mkdir(parents=True)
        (folder / "charts" / "asr.png").write_bytes(b"\x89PNG fake")
        (folder / ".secret").write_text("hidden")
        (root / "files" / "other").mkdir()
        (root / "files" / "other" / "x.txt").write_text("other instance")

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def get(self, *paths):
        async def go():
            async with TestClient(TestServer(proxy.build_app(self.store))) as c:
                out = []
                for p in paths:
                    r = await c.get(p, allow_redirects=False)
                    out.append((r.status, await r.read()))
                return out

        return asyncio.run(go())

    def test_serving(self):
        base = "/agents/livekit/tok123/files"
        res = self.get(
            f"{base}/charts/asr.png",
            "/agents/livekit/wrong/files/charts/asr.png",
            f"{base}/.secret",
            f"{base}/../other/x.txt",
            f"{base}/%2e%2e/other/x.txt",
            f"{base}/missing.png",
            f"{base}/",
            f"{base}",
            f"{base}/charts",
        )
        codes = [s for s, _ in res]
        self.assertEqual(codes, [200, 403, 404, 404, 404, 404, 200, 302, 302])
        self.assertEqual(res[0][1], b"\x89PNG fake")
        index = res[6][1].decode()
        self.assertIn("charts/asr.png", index)
        self.assertNotIn(".secret", index)

    def test_page_token_does_not_open_files(self):
        # #2665: the page port token and the files token are separate, in both directions.
        res = self.get("/agents/livekit/pagetok/files/charts/asr.png", "/agents/livekit/pagetok/files/")
        self.assertEqual([s for s, _ in res], [403, 403])

    def test_listing_is_newest_first_and_skips_dotfiles(self):
        folder = files.files_dir("livekit")
        (folder / "log.txt").write_text("new")
        paths = [e.path for e in files.listing("livekit")]
        self.assertEqual(set(paths), {"charts/asr.png", "log.txt"})
        self.assertIsNone(files.resolve("livekit", "../other/x.txt"))


def png(value: int = 0) -> bytes:
    """A real 1x1 PNG picture."""
    def part(name: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))
    return (b"\x89PNG\r\n\x1a\n" + part(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
            + part(b"IDAT", zlib.compress(bytes([0, value]))) + part(b"IEND", b""))


class SourceGate(unittest.TestCase):
    """#2890: in a gated channel a picture is sent only with its record in sources.json."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for target, name, value in ((files, "FILES_DIR", self.root / "files"),
                                    (config, "FILES_GATE_FILE", self.root / "files_gate.json"),
                                    (config, "FILES_GATE", "on"), (files, "_logged", set())):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.store = InstanceManager(self.root / "inst.json")
        for n, name in enumerate(("placeframe", "placeframe-worker-3", "other"), 1):
            self.store.put(Instance(channel_id=n, name=name, provider="claude", workdir=str(self.root), web_token="tok"))
            files.files_dir(name).mkdir(parents=True)
        self.dir = files.files_dir("placeframe")

    def write(self, path: str, data: bytes | str, channel: str = "placeframe") -> Path:
        p = files.files_dir(channel) / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data if isinstance(data, bytes) else data.encode())
        return p

    def record(self, *paths: str, channel: str = "placeframe", **fields) -> None:
        folder = files.files_dir(channel)
        entries = {p: {"sha256": hashlib.sha256((folder / p).read_bytes()).hexdigest(), "source": "drawing",
                       "made": "2026-12-31T10:00:00Z", "by": "t", **fields} for p in paths}
        (folder / "sources.json").write_text(json.dumps({"version": 1, "files": entries}))

    def fetch(self, *requests, dashboard=False):
        """[(status, body, headers)] for each path or (path, request headers[, method])."""
        async def go():
            app = dashboard_server.make_app("dtok", "ftok") if dashboard else proxy.build_app(self.store)
            async with TestClient(TestServer(app), headers={"Tailscale-User-Login": "a@example.com"}) as c:
                out = []
                for r in requests:
                    path, headers, method = (r, {}, "GET") if isinstance(r, str) else (*r, "GET")[:3]
                    res = await c.request(method, path, headers=headers, allow_redirects=False)
                    out.append((res.status, await res.read(), res.headers))
                return out
        return asyncio.run(go())

    def both(self, path: str, channel: str = "placeframe") -> list[tuple[int, bytes]]:
        a = self.fetch(f"/agents/{channel}/tok/files/{path}")[0]
        b = self.fetch(f"/f/ftok/{channel}/{path}", dashboard=True)[0]
        return [a[:2], b[:2]]

    def assertServed(self, path, data, channel="placeframe"):
        self.assertEqual(self.both(path, channel), [(200, data)] * 2, path)

    def assertRefused(self, path, channel="placeframe"):
        self.assertEqual(self.both(path, channel), [(404, b"No source record")] * 2, path)

    def test_record_opens_the_picture(self):
        self.write("a/b.png", png())
        self.assertRefused("a/b.png")  # no sources.json
        self.record("a/b.png")
        self.assertServed("a/b.png", png())
        self.write("a/b.png", png(9))  # another picture at the same path
        self.assertRefused("a/b.png")
        self.record("a/b.png")
        self.assertServed("a/b.png", png(9))
        (self.dir / "sources.json").unlink()
        self.assertRefused("a/b.png")

    def test_same_size_and_mtime_is_not_the_same_file(self):
        p = self.write("a.png", png(1))
        self.record("a.png")
        self.assertServed("a.png", png(1))
        st = p.stat()
        p.write_bytes(png(2))
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual(p.stat().st_size, st.st_size)
        self.assertRefused("a.png")

    def test_other_channels_and_modes(self):
        self.write("a.png", png(), "other")
        self.assertServed("a.png", png(), "other")
        self.write("a.png", png(), "placeframe-worker-3")
        self.assertRefused("a.png", "placeframe-worker-3")
        self.write("a.png", png())
        with mock.patch.object(config, "FILES_GATE", "off"), self.assertNoLogs(files.log):
            self.assertServed("a.png", png())
        with mock.patch.object(config, "FILES_GATE", "shadow"), self.assertLogs(files.log) as logs:
            self.assertServed("a.png", png())
            self.assertServed("a.png", png())
        self.assertEqual(len(logs.output), 1)  # once per file and process
        self.assertIn("would refuse placeframe/a.png: picture, no sources.json", logs.output[0])

    def test_shadow_serves_when_the_check_fails(self):
        self.write("a.png", png())
        with mock.patch.object(files, "refusal", side_effect=ValueError("bug")):
            self.assertRefused("a.png")
            with mock.patch.object(config, "FILES_GATE", "shadow"):
                self.assertServed("a.png", png())

    def test_settings_file_applies_at_once_and_fails_closed(self):
        self.write("a.png", png())
        gate = config.FILES_GATE_FILE
        for text, served in (('{"mode": "off"}', True), ('{"mode": "shadow"}', True), ('{"mode": "on"}', False),
                             ('{"channels": "x-*"}', True), ("{bad", False), ('{"mode": "onn"}', False), ("[]", False),
                             ('{"mode": "on", "channels": 5}', False)):
            gate.write_text(text)
            (self.assertServed("a.png", png()) if served else self.assertRefused("a.png"))
        with mock.patch.object(config, "FILES_GATE", "off"):
            gate.write_text('{"mode": "on"}')
            self.assertRefused("a.png")

    def test_what_needs_a_record(self):
        b64 = base64.b64encode(png()).decode()
        need = {
            "renamed.txt": png(), "renamed": png(), "photo.JPG": b"x", "v.mp4": b"x", "jpeg.log": b"\xff\xd8\xff\xe0abc",
            "video.dat": b"\0\0\0\x18ftypmp42" + b"x" * 20, "page.html": f'<img src="data:image/png;base64,{b64}">',
            "upper.html": f"<img src='DATA:IMAGE/PNG;base64, {b64}'>", "pic.svg": f'<svg><image href="data:image/png;base64,{b64}"/></svg>',
            "svg64.html": "<img src='data:image/svg+xml;base64," + base64.b64encode(b"<svg>" + b"x" * 40).decode() + "'>",
            "octet.html": f"<img src='data:;base64,{b64}'>", "nb.ipynb": json.dumps({"image/png": b64}),
            "slash.json": '{"a": "data:image\\/jpeg;base64,\\/9j\\/4AAQSkZJRgABAQ"}', "doc.pdf": b"%PDF-1.4 text",
            "doc.txt": b"%PDF-1.4 text", "z.zip": b"PK\x03\x04", "z.txt": b"PK\x03\x04", "t.tar": b"x", "g.gz": gzip.compress(b"x"),
            "g.txt": gzip.compress(b"x"), "s.svgz": gzip.compress(b"<svg/>"), "array.npy": b"\x93NUMPY\1\0v\0",
            "late.txt": b"a" * (files._CHUNK + 5) + png(), "p.txt": b"P3\n1 1\n255\n1 2 3\n",
            "edge.html": b"a" * (files._CHUNK - 30) + f"data:image/png;base64,{b64}".encode(),
        }
        free = {
            "r.html": "<h1>data: none</h1><svg><path d='M0 0'/></svg>", "c.svg": "<svg xmlns='http://www.w3.org/2000/svg'/>",
            "n.md": "# notes data:image/png;base64, is a prefix", "d.csv": "a,b\n1,2\n", "d.json": '{"a": "x.png"}', "empty.txt": "",
            "font.html": "<style>@font-face{src:url(data:font/woff2;base64,d09GMgABAAAAAA)}</style>",
            "icon.html": "<link href=\"data:image/svg+xml,%3Csvg xmlns='x'/%3E\">", "long.log": "line\n" * 300000,
        }
        for name, data in {**need, **free}.items():
            self.write(name, data)
        self.assertEqual({p for p, _, _ in files.check("placeframe")}, set(need))
        for name in ("renamed.txt", "page.html", "z.txt"):
            self.assertRefused(name)
        for name, data in free.items():
            self.assertServed(name, data.encode())

    def test_bad_sources_file_refuses_only_pictures(self):
        self.write("a.png", png())
        self.write("n.md", "notes")
        self.record("a.png")
        good = json.loads((self.dir / "sources.json").read_text())
        for text in ("", "{", "[]", "null", '{"version": 1}', '{"version": 1, "files": []}', "[" * 100000,
                     json.dumps({**good, "version": 2}), '{"version": 1, "files": {"a.png": "x"}}'):
            (self.dir / "sources.json").write_text(text)
            self.assertRefused("a.png")
            self.assertServed("n.md", b"notes")
            self.assertServed("sources.json", text.encode())
        (self.dir / "sources.json").unlink()
        (self.dir / "sources.json").mkdir()
        self.assertRefused("a.png")
        self.assertServed("n.md", b"notes")

    def test_sources(self):
        self.write("a.png", png())
        for source, made, ok in (("synthetic", "x", True), ("page", None, True), ("photo", "2026-12-31T10:00:00Z", False),
                                 ("", "2026-12-31T10:00:00Z", False), (None, None, False), (["page"], None, False),
                                 ("capture:abc", "2026-12-31T10:00:00Z", True), ("capture:abc", "2026-12-31T10:00:00+00:00", True),
                                 ("capture:abc", None, False), ("capture:abc", "today", False), ("capture:abc", 5, False),
                                 ("capture:abc", "2026-12-31T10:00:00-08:00", False), ("capture:", "2026-12-31T10:00:00Z", False)):
            self.record("a.png", source=source, made=made)
            self.assertEqual(files.check("placeframe") == [], ok, (source, made))

    def test_path_tricks(self):
        self.write("a.png", png())
        self.write("ok.png", png(1))
        self.write("n.md", "notes")
        self.write("free.png", png(3), "other")
        self.record("ok.png")
        (self.dir / "link.txt").symlink_to(self.dir / "a.png")
        (self.dir / "ok_link.png").symlink_to(self.dir / "ok.png")
        (self.dir / "far.txt").symlink_to(files.files_dir("other") / "free.png")
        (files.files_dir("other") / "in.png").symlink_to(self.dir / "a.png")
        (files.files_dir("other") / "dir").symlink_to(self.dir)
        (files.FILES_DIR / "alias").symlink_to(self.dir)
        self.assertServed("ok_link.png", png(1))
        paths = [f"placeframe/{p}" for p in ("a.png", "%61.png", "a%2Epng", "/a.png", "x/../a.png", "%2e/a.png", "A.PNG",
                                             "a.png/", "link.txt", "far.txt", "a.png?x=ok.png", "..%2fplaceframe%2fa.png")]
        paths += ["other/in.png", "other/dir/a.png", "alias/a.png", "/placeframe/a.png", "other/../placeframe/a.png", "Placeframe/a.png"]
        for dashboard, base in ((False, "/agents/{}/tok/files/{}"), (True, "/f/ftok/{}/{}")):
            requests = [base.format(*p.split("/", 1)) for p in paths]
            for path, (status, body, _) in zip(requests, self.fetch(*requests, dashboard=dashboard)):
                self.assertNotEqual(status, 200, path)
                self.assertNotIn(b"PNG", body, path)

    def test_compressed_sibling_is_not_sent(self):
        # web.FileResponse sends "<name>.gz" to a browser that takes gzip.
        self.write("n.txt", "notes")
        self.write("n.txt.gz", gzip.compress(png()))
        res = self.fetch(("/agents/placeframe/tok/files/n.txt", {"Accept-Encoding": "gzip"}))[0]
        self.assertEqual(res[:2], (200, b"notes"))

    def test_range_and_head(self):
        data = png() + bytes(range(256)) * 8000
        self.write("v.mp4", data)
        self.record("v.mp4")
        for dashboard, path in ((False, "/agents/placeframe/tok/files/v.mp4"), (True, "/f/ftok/placeframe/v.mp4")):
            full, part, tail, bad, head = self.fetch(
                path, (path, {"Range": "bytes=10-19"}), (path, {"Range": "bytes=-5"}),
                (path, {"Range": f"bytes={len(data)}-"}), (path, {}, "HEAD"), dashboard=dashboard)
            self.assertEqual(full[:2], (200, data))
            self.assertEqual((full[2]["Content-Type"], full[2]["Accept-Ranges"]), ("video/mp4", "bytes"))
            self.assertEqual(part[:2], (206, data[10:20]))
            self.assertEqual(part[2]["Content-Range"], f"bytes 10-19/{len(data)}")
            self.assertEqual(tail[:2], (206, data[-5:]))
            self.assertEqual(bad[0], 416)
            self.assertEqual((head[0], head[1], head[2]["Content-Length"]), (200, b"", str(len(data))))
        self.write("v.mp4", data + b"x")
        self.assertEqual(self.fetch((path, {"Range": "bytes=0-9"}), (path, {}, "HEAD"), dashboard=True)[0][0], 404)

    def test_the_checked_file_is_the_sent_file(self):
        p = self.write("a.png", png(1))
        self.record("a.png")
        mode, handle, size = files.open_gated("placeframe", p)
        with handle:
            other = self.write("new.png", png(2))
            os.replace(other, p)
            handle.seek(0)
            self.assertEqual((mode, handle.read(size)), ("on", png(1)))

    def test_hash_is_kept_until_the_file_changes(self):
        p = self.write("a.png", png())
        self.record("a.png")
        with mock.patch.object(files, "_sha256", wraps=files._sha256) as sha:
            self.assertServed("a.png", png())
            self.assertServed("a.png", png())
            self.assertEqual(sha.call_count, 1)
            self.write("n.md", "notes")
            self.assertServed("n.md", b"notes")
            self.assertEqual(sha.call_count, 1)
        self.assertEqual(files.check("placeframe"), [])
        self.assertTrue(p.exists())

    def test_worklog_file_links(self):
        """The file?path= links of the two worklog dashboards open files under the home folder."""
        p, free = self.write("a.png", png()), self.write("a.png", png(), "other")

        async def go(path):
            answer = (200, {"Content-Type": "image/png"}, path)
            app = dashboard_server.make_app("dtok", "ftok")
            service = mock.Mock()
            service._dashboard_authorized.return_value = True
            app.router.add_get("/dtok/service", lambda r: worklog_service.WorklogService._dashboard_file(service, r))
            with mock.patch.object(dashboard_server.STORE, "read", return_value=answer), \
                    mock.patch.object(worklog_service.worklog_dashboard, "file_response", return_value=answer):
                async with TestClient(TestServer(app), headers={"Tailscale-User-Login": "a@example.com"}) as c:
                    return [(r.status, await r.read()) for r in [await c.get("/dtok/file"), await c.get("/dtok/service")]]
        self.assertEqual(asyncio.run(go(p)), [(404, b"No source record")] * 2)
        self.assertEqual(asyncio.run(go(free)), [(200, png())] * 2)
        self.record("a.png")
        self.assertEqual(asyncio.run(go(p)), [(200, png())] * 2)

    def test_index_marks_files_without_a_record(self):
        for channel in ("placeframe", "other"):
            self.write("a.png", png(), channel)
            self.write("ok.png", png(), channel)
            self.write("n.md", "notes", channel)
        self.record("ok.png")
        for (status, page), marks in ((r, n) for c, n in (("placeframe", 1), ("other", 0)) for r in self.both("", c)):
            self.assertEqual((status, page.count(b"no source record")), (200, marks))
            self.assertIn(b"a.png", page)

    def test_check_command(self):
        self.write("a.png", png())
        self.write("ok.png", png(1))
        self.record("ok.png")
        for channel, code, text in (("placeframe", 1, "no entry\tpicture\ta.png\nplaceframe: 1 of 3 files refused"),
                                    ("other", 0, "0 of 0 files refused"), ("missing", 2, ""), ("../files", 2, "")):
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(files.main(["check", channel]), code)
            self.assertIn(text, out.getvalue())


if __name__ == "__main__":
    unittest.main()
