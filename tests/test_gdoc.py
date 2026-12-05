"""The gdoc report tool: Doc ids, links between reports, header, images, setup check.

No network: the Google APIs and rclone are replaced by fakes.

    .venv/bin/python -m unittest tests.test_gdoc
"""

import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from harness import gdoc

DOC = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcd"


class DocIdTests(unittest.TestCase):
    def test_link_id_and_registered_source(self):
        self.assertEqual(gdoc._doc_id(f"https://docs.google.com/document/d/{DOC}/edit", {}), DOC)
        self.assertEqual(gdoc._doc_id(DOC, {}), DOC)
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "r.md"
            src.write_text("# R")
            self.assertEqual(gdoc._doc_id(str(src), {str(src.resolve()): {"id": "x" * 30}}), "x" * 30)
        with self.assertRaises(SystemExit):
            gdoc._doc_id("not-a-doc", {})


class LinkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.src = self.dir / "a.md"
        self.other = self.dir / "sub" / "b.md"
        self.other.parent.mkdir()
        self.reg = {str(self.other): {"url": "https://docs.google.com/document/d/B/edit", "title": "Report B"}}

    def test_link_to_other_report_goes_to_its_doc_with_its_title(self):
        html = gdoc._link_reports(self.src, '<p>See <a href="sub/b.md">sub/b.md</a>.</p>', self.reg)
        self.assertIn('<a href="https://docs.google.com/document/d/B/edit">Report B</a>', html)

    def test_plain_file_name_becomes_a_link(self):
        html = gdoc._link_reports(self.src, "<p>As in sub/b.md, the</p>", self.reg)
        self.assertIn('<a href="https://docs.google.com/document/d/B/edit">Report B</a>', html)

    def test_other_links_unchanged(self):
        html = '<p><a href="https://example.com/x.md">x</a> <a href="#top">top</a></p>'
        self.assertEqual(gdoc._link_reports(self.src, html, self.reg), html)


class HeaderAndImageTests(unittest.TestCase):
    def test_header_lists_authors_agents_and_times(self):
        h = gdoc._header(["Ada"], ["harness-2/sub-1"], 1_800_000_000, 1_800_003_600)
        self.assertIn("<b>Authors:</b> Ada", h)
        self.assertIn("<b>Written by agents:</b> harness-2/sub-1", h)
        self.assertIn("Last updated", h)

    def test_wide_image_fits_the_page(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "r.md"
            buf = io.BytesIO()
            Image.new("RGB", (2000, 1000)).save(buf, format="PNG")
            (Path(d) / "big.png").write_bytes(buf.getvalue())
            tag = gdoc._fit_image(src, '<img alt="x" src="big.png" width="50">')
        self.assertIn(f'width="{gdoc.PAGE_PX}" height="{gdoc.PAGE_PX // 2}"', tag)
        self.assertIn("data:image/png;base64,", tag)
        self.assertNotIn('width="50"', tag)


class CheckTests(unittest.TestCase):
    def run_check(self, remotes: str, api_error: str | None = None):
        def fake_run(cmd, **kw):
            return mock.Mock(stdout=remotes, returncode=0)

        def fake_api(method, url, body=None):
            if "docs.googleapis.com" in url and api_error:
                raise SystemExit(api_error)
            if "docs.googleapis.com" in url:
                raise SystemExit("Drive API GET ...: HTTP 404 b'not found'")
            return {"user": {"displayName": "x"}}

        with mock.patch.object(gdoc.shutil if hasattr(gdoc, "shutil") else __import__("shutil"),
                               "which", return_value="/usr/bin/rclone"), \
                mock.patch.object(gdoc.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(gdoc, "_token", return_value="t"), \
                mock.patch.object(gdoc, "_api", side_effect=fake_api):
            return gdoc.check()

    def test_all_set_up(self):
        self.assertEqual(self.run_check(f"{gdoc.REMOTE}:\n"), [])

    def test_missing_remote(self):
        (msg,) = self.run_check("other:\n")
        self.assertIn(f"no rclone remote {gdoc.REMOTE!r}", msg)

    def test_docs_api_off_names_the_console_page(self):
        err = ("HTTP 403 SERVICE_DISABLED docs.googleapis.com has not been used: visit "
               "https://console.developers.google.com/apis/api/docs.googleapis.com/overview?project=123 then retry")
        (msg,) = self.run_check(f"{gdoc.REMOTE}:\n", err)
        self.assertIn("overview?project=123", msg)


if __name__ == "__main__":
    unittest.main()


class SyncImageTests(unittest.TestCase):
    """gdoc_sync: a changed image in a paragraph just before a table (task #57)."""

    @staticmethod
    def doc(uri: str) -> dict:
        cell = {"content": [{"startIndex": 5, "endIndex": 7, "paragraph": {"elements": [
            {"startIndex": 5, "endIndex": 7, "textRun": {"content": "x\n"}}]}}]}
        return {"body": {"content": [
            {"startIndex": 1, "endIndex": 3, "paragraph": {"elements": [
                {"startIndex": 1, "endIndex": 2, "inlineObjectElement": {"inlineObjectId": "img"}},
                {"startIndex": 2, "endIndex": 3, "textRun": {"content": "\n"}}]}},
            {"startIndex": 3, "endIndex": 9, "table": {"tableRows": [{"tableCells": [cell]}]}},
            {"startIndex": 9, "endIndex": 10, "paragraph": {"elements": [
                {"startIndex": 9, "endIndex": 10, "textRun": {"content": "\n"}}]}}]},
            "inlineObjects": {"img": {"inlineObjectProperties": {"embeddedObject": {
                "imageProperties": {"contentUri": uri}, "size": {"width": {"magnitude": 100, "unit": "PT"}}}}}}}

    def test_newline_before_the_table_is_kept(self):
        from harness import gdoc_sync as gs
        with mock.patch.object(gs, "_image_hash", side_effect=lambda props, cache:
                               props["embeddedObject"]["imageProperties"]["contentUri"]):
            old, new = gs._blocks(self.doc("old"), {}), gs._blocks(self.doc("new"), {})
            src = self.doc("new")
            reqs = gs.plan(old, new, src, 10)
        deletes = [r["deleteContentRange"]["range"] for r in reqs if "deleteContentRange" in r]
        self.assertEqual(deletes, [{"startIndex": 1, "endIndex": 2}])  # the image only, not its newline (2-3)
        (img,) = [r["insertInlineImage"] for r in reqs if "insertInlineImage" in r]
        self.assertEqual((img["location"]["index"], img["uri"]), (1, "new"))


class SyncTableTests(unittest.TestCase):
    """gdoc_sync: paragraphs replaced by a new table must not put the table inside the deleted range."""

    @staticmethod
    def para(i: int, text: str) -> dict:
        return {"startIndex": i, "endIndex": i + len(text), "paragraph": {"elements": [
            {"startIndex": i, "endIndex": i + len(text), "textRun": {"content": text}}]}}

    def test_new_table_waits_for_the_deleted_paragraphs(self):
        from harness import gdoc_sync as gs
        old_doc = {"body": {"content": [self.para(1, "aa\n"), self.para(4, "bb\n"), self.para(7, "end\n")]}}
        cell = {"content": [self.para(3, "x\n")]}
        new_doc = {"body": {"content": [{"startIndex": 1, "endIndex": 6, "table": {"tableRows": [
            {"tableCells": [cell]}]}}, self.para(6, "end\n")]}}
        reqs = gs.plan(gs._blocks(old_doc, {}), gs._blocks(new_doc, {}), new_doc, 11)
        self.assertFalse([r for r in reqs if "insertTable" in r])  # the next pass inserts it
        self.assertEqual([r["deleteContentRange"]["range"] for r in reqs if "deleteContentRange" in r],
                         [{"startIndex": 1, "endIndex": 7}])


class MarkdownTests(unittest.TestCase):
    """The Markdown → HTML step before the Drive import (task #58); tests/gdoc_render_live.py checks a real Doc."""

    def test_list_right_after_a_paragraph_line(self):
        html = gdoc._to_html("Intro line:\n- one\n- two\n")
        self.assertIn("<ul>", html)
        self.assertNotIn("- one", html)

    def test_two_space_nesting(self):
        self.assertEqual(gdoc._to_html("- a\n  - b\n").count("<ul>"), 2)

    def test_list_kinds(self):
        md = "- a\n  - b\n    - c\n- d\n\ntext\n\n1. x\n   - y\n2. z\n"
        self.assertEqual(gdoc.list_kinds(md), [(0, 0, False), (0, 1, False), (0, 2, False), (0, 0, False),
                                               (1, 0, True), (1, 1, True), (1, 0, True)])

    def test_code_quote_and_table_styles(self):
        html = gdoc._to_html("`x<y`\n\n```\nblock\n```\n\n> q\n\n| H |\n|---|\n| v |\n")
        self.assertIn(f'<span style="{gdoc.CODE_FONT}">x&lt;y</span>', html)  # inline code: a monospace span
        self.assertIn(f'<pre style="{gdoc.CODE_FONT}"><code>block', html)
        self.assertIn('<blockquote style="margin-left', html)
        self.assertIn("<td><b>H</b></td>", html)  # header cells as bold cells, no <th>/<thead>
        self.assertNotIn("<th", html)

    def test_section_links_keep_their_text(self):
        html = gdoc._to_html("See [the plans](#4-plans) and [site](https://x.org).")
        self.assertIn("See the plans and", html)
        self.assertIn('<a href="https://x.org">site</a>', html)

    def test_sync_does_not_copy_links_within_a_doc(self):
        from harness import gdoc_sync as gs
        self.assertEqual(gs._style({"bold": True, "link": {"bookmarkId": "id.x"}}, gs.TEXT_KEYS), '{"bold": true}')
        self.assertIn("url", gs._style({"link": {"url": "https://x.org"}}, gs.TEXT_KEYS))

    def test_style_of_a_line_break_alone_is_ignored(self):
        # Drive's import styles a lone \v (text after a table in a list item); the Docs API does not keep it (#86).
        from harness import gdoc_sync as gs
        el = {"startIndex": 1, "endIndex": 6, "paragraph": {"elements": [
            {"textRun": {"content": "\v", "textStyle": {"bold": False, "fontSize": {"magnitude": 11, "unit": "PT"}}}},
            {"textRun": {"content": "Text\n", "textStyle": {}}}]}}
        self.assertEqual(gs._para(el, {}, {}).runs, [(0, 6, "{}")])


class PictureIdTests(unittest.TestCase):
    """gdoc_sync: a JPEG that Google re-encodes is still the same picture (the storey report looped, #55)."""

    @staticmethod
    def jpeg(img: Image.Image, quality: int) -> bytes:
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=quality)
        return buf.getvalue()

    def test_reencoded_copy_has_the_same_id(self):
        from harness import gdoc_sync as gs
        img = Image.new("RGB", (400, 300))
        for x in range(400):
            for y in range(0, 300, 7):
                img.putpixel((x, y), (x % 256, y % 256, 128))
        cache: dict = {}
        a = gs._picture_id(self.jpeg(img, 95), cache)
        b = gs._picture_id(self.jpeg(img, 70), cache)
        self.assertEqual(a, b)
        other = img.copy()
        other.paste((255, 255, 255), (0, 0, 200, 150))  # a changed chart
        self.assertNotEqual(a, gs._picture_id(self.jpeg(other, 95), cache))
        self.assertNotEqual(a, gs._picture_id(self.jpeg(img.resize((200, 150)), 95), cache))  # other size


class ImageSizeTests(unittest.TestCase):
    """gdoc_sync: Google stores an image 467 pt wide when 468 pt is asked for; that is the same image (#341)."""

    @staticmethod
    def para(width: float, height: float):
        from harness import gdoc_sync as gs
        props = {"embeddedObject": {"imageProperties": {"contentUri": "u"},
                                    "size": {"width": {"magnitude": width, "unit": "PT"},
                                             "height": {"magnitude": height, "unit": "PT"}}}}
        el = {"startIndex": 1, "endIndex": 3, "paragraph": {"elements": [
            {"startIndex": 1, "endIndex": 2, "inlineObjectElement": {"inlineObjectId": "o"}},
            {"startIndex": 2, "endIndex": 3, "textRun": {"content": "\n", "textStyle": {}}}]}}
        doc = {"inlineObjects": {"o": {"inlineObjectProperties": props}}}
        return gs._para(el, doc, {"u": "pic"})

    def test_small_difference_is_the_same(self):
        from harness import gdoc_sync as gs
        self.assertEqual(gs.ImageKey("pic", 467.2, 350.6), gs.ImageKey("pic", 468, 351))
        old, new = self.para(467.2, 350.6), self.para(468, 351)
        self.assertEqual(old.sig, new.sig)
        self.assertEqual(gs.plan([old], [new], {}, 3), [])

    def test_real_change_is_not_the_same(self):
        from harness import gdoc_sync as gs
        self.assertNotEqual(gs.ImageKey("pic", 300, 225), gs.ImageKey("pic", 468, 351))
        self.assertNotEqual(gs.ImageKey("pic", 468, 300), gs.ImageKey("pic", 468, 351))
        self.assertNotEqual(gs.ImageKey("other", 468, 351), gs.ImageKey("pic", 468, 351))
        reqs = gs.plan([self.para(300, 225)], [self.para(468, 351)], {}, 3)
        self.assertTrue(any("insertInlineImage" in r for r in reqs))


class ListGroupTests(unittest.TestCase):
    """gdoc_sync._list_items: Drive's import makes each nested run a list of its own (task #99)."""

    def test_nested_run_continues_its_parent_list(self):
        from harness import gdoc_sync as gs

        def para(list_id=None, level=0, text="x\n"):
            p = {"elements": [{"textRun": {"content": text}}]}
            if list_id:
                p["bullet"] = {"listId": list_id, "nestingLevel": level}
            return ({}, p)
        doc = {"lists": {"a": {"listProperties": {"nestingLevels": [{"glyphType": "DECIMAL"}]}},
                         "b": {"listProperties": {"nestingLevels": [{}, {}]}},
                         "c": {"listProperties": {"nestingLevels": [{}]}}}}
        paras = [para("a"), para("b", 1), para("b", 1), para("a"), para(), para("c")]
        got = gs._list_items(doc, paras)
        self.assertEqual([got[i] for i in range(4)], [(0, 0, True), (0, 1, True), (0, 1, True), (0, 0, True)])
        self.assertEqual(got[5], (1, 0, False))  # a new top-level list after a paragraph


class SyncLoopTests(unittest.TestCase):
    """gdoc_sync.sync: keep going while the differences shrink; stop when they don't."""

    def run_sync(self, plans):
        from harness import gdoc_sync as gs
        posts = []
        seq = iter(plans)
        api = lambda method, url, body: posts.append(body) or {} if method == "POST" else {}  # noqa: E731
        with mock.patch.object(gs, "plan", side_effect=lambda *a: next(seq)), \
                mock.patch.object(gs, "list_plan", return_value=[]), \
                mock.patch.object(gs, "_blocks", return_value=[]), mock.patch.object(gs, "_body_end", return_value=1), \
                mock.patch.object(gs, "SETTLE_S", 0):
            return gs.sync(api, "T", "S"), posts

    def test_converges_after_more_than_eight_passes(self):
        plans = [[{"x": i}] * (12 - i) for i in range(12)] + [[]]
        total, posts = self.run_sync(plans)
        self.assertEqual(len(posts), 12)
        self.assertEqual(total, sum(range(1, 13)))

    def test_stops_when_no_progress(self):
        with self.assertRaises(SystemExit) as e:
            self.run_sync([[{"x": 1}] * 5] * 10)
        self.assertIn("no progress", str(e.exception))
        self.assertIn("Edits left: x", str(e.exception))


def doc_of(*texts: str) -> dict:
    """A Doc body of paragraphs with these texts (each ends with a newline)."""
    content, i = [], 1
    for t in texts:
        t += "\n"
        content.append({"startIndex": i, "endIndex": i + len(t), "paragraph": {"elements": [
            {"startIndex": i, "endIndex": i + len(t), "textRun": {"content": t}}]}})
        i += len(t)
    return {"body": {"content": content}}


class SyncNewTablesTests(unittest.TestCase):
    """Task #519: a section with several new tables converges, though every new table takes a pass of its own.

    The Doc is filled up to a new table, the table is inserted alone (one request), then it is filled with the text
    up to the next table (many requests). The requests per pass are 87, 1, 237, 1, 150, 1, ... while the Doc
    converges. The sync stopped with 'no progress (1 edits left)' because it counted only requests."""

    def test_converges_through_new_tables(self):
        from harness import gdoc_sync as gs
        want = [f"p{i}" for i in range(10)]
        have = [2, 4, 4, 6, 6, 8, 8, 10]  # paragraphs of the new version in the Doc at each pass
        plans = [[{"x": 1}] * n for n in (87, 1, 237, 1, 150, 1, 100)] + [[]]
        n = {"get": 0}

        def api(method, url, body):
            if method == "POST":
                return {}
            n["get"] += 1
            if url.endswith("/S"):
                return doc_of(*want)
            return doc_of(*want[:have[(n["get"] - 1) // 2]])

        with mock.patch.object(gs, "plan", side_effect=plans), mock.patch.object(gs, "list_plan", return_value=[]), \
                mock.patch.object(gs, "SETTLE_S", 0):
            self.assertEqual(gs.sync(api, "T", "S"), 87 + 1 + 237 + 1 + 150 + 1 + 100)

    def test_differences_name_the_cell_and_the_text(self):
        from harness import gdoc_sync as gs

        def table(*cells: str) -> dict:
            row, i = [], 2
            for c in cells:
                c += "\n"
                row.append({"content": [{"startIndex": i, "endIndex": i + len(c), "paragraph": {"elements": [
                    {"startIndex": i, "endIndex": i + len(c), "textRun": {"content": c}}]}}]})
                i += len(c) + 1
            return {"body": {"content": [{"startIndex": 1, "endIndex": i, "table": {"tableRows": [
                {"tableCells": row}]}}] + doc_of("x")["body"]["content"]}}

        lines = gs.differences(table("", "b"), table("state", "b"))
        self.assertEqual(len(lines), 1)
        self.assertIn("cell (0,0)", lines[0])
        self.assertIn("wanted 'state'", lines[0])
        self.assertEqual(gs.differences(table("a", "b"), table("a", "b")), [])
        self.assertIn("missing in the Doc", gs.differences(doc_of("a"), doc_of("a", "b"))[0])
