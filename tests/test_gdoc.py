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

from harness import gdoc, gdoc_sync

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


def runs_para(i: int, *runs: tuple[str, dict]) -> dict:
    """A Doc paragraph at index i of text runs (text, text style); the last run ends with the newline."""
    elements, j = [], i
    for text, style in runs:
        elements.append({"startIndex": j, "endIndex": j + len(text), "textRun": {"content": text, "textStyle": style}})
        j += len(text)
    return {"startIndex": i, "endIndex": j, "paragraph": {"elements": elements}}


class SyncLinkTests(unittest.TestCase):
    """Task #752: a link is cleared on its own range. A clear of "link" on a range that starts in text without a link
    does nothing in the Docs API, so a changed cell kept a fragment of an old link and the sync made no progress."""

    LINK = {"link": {"url": "https://example.com/gradual-deployments"}}

    def cell_doc(self, *runs: tuple[str, dict]) -> dict:
        cell = {"content": [runs_para(3, *runs)]}
        end = cell["content"][0]["endIndex"]
        return {"body": {"content": [{"startIndex": 1, "endIndex": end + 1, "table": {"tableRows": [
            {"tableCells": [cell]}]}}, runs_para(end + 1, ("end\n", {}))]}}

    def clears(self, reqs: list[dict]) -> list[tuple[int, int]]:
        return [(r["updateTextStyle"]["range"]["startIndex"], r["updateTextStyle"]["range"]["endIndex"])
                for r in reqs if r.get("updateTextStyle", {}).get("fields") == "link"]

    def test_link_in_a_changed_cell_is_cleared_on_its_own_range_first(self):
        from harness import gdoc_sync as gs
        old = self.cell_doc(("run the ed", {}), ("ge check script ", self.LINK), ("for it\n", {}))
        new = self.cell_doc(("run the edge check script for it\n", {}))
        reqs = gs.plan(gs._blocks(old, {}), gs._blocks(new, {}), new, 100)
        self.assertEqual(reqs[0], {"updateTextStyle": {"range": {"startIndex": 13, "endIndex": 29}, "textStyle": {},
                                                       "fields": "link"}})
        self.assertIn((13, 29), self.clears(reqs))

    def test_link_cleared_before_the_text_edits(self):
        from harness import gdoc_sync as gs
        old = self.cell_doc(("see ", {}), ("gradual deployments", self.LINK), (" for it\n", {}))
        new = self.cell_doc(("run the edge check script for it\n", {}))
        reqs = gs.plan(gs._blocks(old, {}), gs._blocks(new, {}), new, 100)
        first_edit = next(k for k, r in enumerate(reqs) if "insertText" in r or "deleteContentRange" in r)
        self.assertIn((7, 26), self.clears(reqs[:first_edit]))  # old indices, before any text moves

    def test_unexpected_link_is_a_difference_and_is_cleared(self):
        # Docs links file names such as edge/check.py in new text by itself; the Markdown has no link there.
        from harness import gdoc_sync as gs
        old = self.cell_doc(("run ", {}), ("edge/check.py", {"link": {"url": "http://edge/check.py"}}), ("\n", {}))
        new = self.cell_doc(("run edge/check.py\n", {}))
        self.assertTrue(gs.differences(old, new))
        self.assertIn((7, 20), self.clears(gs.plan(gs._blocks(old, {}), gs._blocks(new, {}), new, 100)))

    def test_wanted_link_is_set_after_the_clear(self):
        from harness import gdoc_sync as gs
        old = self.cell_doc(("see ", {}), ("docs", self.LINK), ("\n", {}))
        new = self.cell_doc(("see the ", {}), ("docs", self.LINK), ("\n", {}))
        reqs = gs.plan(gs._blocks(old, {}), gs._blocks(new, {}), new, 100)
        sets = [k for k, r in enumerate(reqs) if "link" in r.get("updateTextStyle", {}).get("textStyle", {})]
        self.assertTrue(sets)
        self.assertLess(max(k for k, r in enumerate(reqs) if self.clears([r])), min(sets))

    def test_unchanged_paragraph_with_a_link_is_not_touched(self):
        from harness import gdoc_sync as gs
        doc = self.cell_doc(("see ", {}), ("docs", self.LINK), ("\n", {}))
        self.assertEqual(gs.plan(gs._blocks(doc, {}), gs._blocks(doc, {}), doc, 100), [])


class SyncManyTablesTests(unittest.TestCase):
    """Task #752: a run of new blocks with many tables is inserted in two passes, not one pass per table."""

    @staticmethod
    def table(i: int) -> dict:
        cell = {"content": [runs_para(i + 3, ("x\n", {}))]}
        return {"startIndex": i, "endIndex": i + 6, "table": {"tableRows": [{"tableCells": [cell]}]}}

    def new_doc(self, n: int) -> dict:
        content, i = [], 1
        for k in range(n):
            content.append(runs_para(i, (f"p{k}\n", {})))
            i = content[-1]["endIndex"]
            content.append(self.table(i))
            i += 6
        content.append(runs_para(i, ("end\n", {})))
        return {"body": {"content": content}}

    def test_paragraphs_first_then_all_tables_in_one_pass(self):
        from harness import gdoc_sync as gs
        new = self.new_doc(50)
        old = {"body": {"content": [runs_para(1, ("end\n", {}))]}}
        reqs = gs.plan(gs._blocks(old, {}), gs._blocks(new, {}), new, 5)
        self.assertFalse([r for r in reqs if "insertTable" in r])
        text = "".join(r["insertText"]["text"] for r in reqs if "insertText" in r)
        self.assertEqual(text, "".join(f"p{k}\n" for k in range(50)))
        # Next pass: the paragraphs are there; every table goes in, from the end of the Doc backwards.
        old = {"body": {"content": [runs_para(1 + 3 * k if k < 10 else 31 + 4 * (k - 10),
                                              (f"p{k}\n", {})) for k in range(50)]}}
        end = old["body"]["content"][-1]["endIndex"]
        old["body"]["content"].append(runs_para(end, ("end\n", {})))
        reqs = gs.plan(gs._blocks(old, {}), gs._blocks(new, {}), new, end + 4)
        at = [r["insertTable"]["location"]["index"] for r in reqs if "insertTable" in r]
        self.assertEqual(len(at), 50)
        self.assertEqual(at, sorted(at, reverse=True))
        self.assertEqual(at, [p["endIndex"] - 1 for p in reversed(old["body"]["content"][:50])])

    def test_pass_limit_grows_with_the_new_tables(self):
        from harness import gdoc_sync as gs
        tables = [gs.Table(1, 2, []) for _ in range(50)]
        plans = iter([[{"x": 1}] * (80 - i) for i in range(80)] + [[]])
        posts = []
        api = lambda method, url, body: posts.append(body) or {} if method == "POST" else {}  # noqa: E731
        with mock.patch.object(gs, "plan", side_effect=lambda *a: next(plans)), \
                mock.patch.object(gs, "list_plan", return_value=[]), \
                mock.patch.object(gs, "_blocks", return_value=tables), mock.patch.object(gs, "_body_end", return_value=1), \
                mock.patch.object(gs, "SETTLE_S", 0):
            gs.sync(api, "T", "S")
        self.assertEqual(len(posts), 80)  # more than MAX_PASSES, fewer than MAX_PASSES + 50


class SectionLinkTests(unittest.TestCase):
    """Task #883: a link to a section of the report ([text](#anchor)) becomes a link to the Doc heading."""

    def test_github_anchors(self):
        from harness import gdoc_sync as gs
        self.assertEqual(gs.slug("#470: GPU hang (fixed, 12-08)"), "470-gpu-hang-fixed-12-08")
        self.assertEqual(gs.slug("Work items "), "work-items")
        self.assertEqual(gs.slugs(["Notes", "Notes", "Notes"]), ["notes", "notes-1", "notes-2"])

    def test_html_marks_known_anchors_and_drops_unknown(self):
        from harness import gdoc_sync as gs
        md = "# R\n\nSee [#470](#470-gpu-hang) and [x](#nowhere).\n\n## #470: GPU hang\n"
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            html = gdoc._to_html(md)
        self.assertIn(f'<a href="{gs.SECTION_URL}470-gpu-hang">#470</a>', html)
        self.assertIn(" and x.", html)
        self.assertIn("#nowhere", err.getvalue())

    def test_heading_text_without_markup(self):
        self.assertEqual(gdoc._headings("# A `code` and **bold**\n\n## [link](x) end\n"),
                         ["A code and bold", "link end"])

    @staticmethod
    def doc(*paras: dict) -> dict:
        return {"body": {"content": list(paras)}}

    @staticmethod
    def heading(i: int, text: str, hid: str) -> dict:
        p = runs_para(i, (text + "\n", {}))
        p["paragraph"]["paragraphStyle"] = {"namedStyleType": "HEADING_2", "headingId": hid}
        return p

    def test_plan_links_marker_to_heading_and_clears_stale(self):
        from harness import gdoc_sync as gs
        mark = {"link": {"url": gs.SECTION_URL + "470-gpu-hang"}, "underline": True}
        src = self.doc(runs_para(1, ("See ", {}), ("#470", mark), (" now\n", {})), self.heading(14, "#470: GPU hang", "s"))
        # Target: the same text 10 indices later; an old link to a wrong heading on "now".
        tgt = self.doc(runs_para(11, ("See ", {}), ("#470", {}), (" ", {}), ("now", {"link": {"headingId": "h.old"}}),
                                 ("\n", {})), self.heading(24, "#470: GPU hang", "h.1"))
        reqs, missing = gs.section_link_plan(tgt, src)
        self.assertEqual(missing, [])
        self.assertEqual(reqs, [
            {"updateTextStyle": {"range": {"startIndex": 20, "endIndex": 23}, "textStyle": {}, "fields": "link"}},
            {"updateTextStyle": {"range": {"startIndex": 15, "endIndex": 19},
                                 "textStyle": {"link": {"headingId": "h.1"}, "underline": True},
                                 "fields": "link,foregroundColor,underline"}}])
        # Once linked, nothing more to do (a re-publish keeps the link and its comments).
        done = self.doc(runs_para(11, ("See ", {}), ("#470", {"link": {"headingId": "h.1"}}), (" now\n", {})),
                        self.heading(24, "#470: GPU hang", "h.1"))
        self.assertEqual(gs.section_link_plan(done, src), ([], []))

    def test_plan_in_tab_and_unknown_anchor(self):
        from harness import gdoc_sync as gs
        mark = {"link": {"url": gs.SECTION_URL + "gone"}}
        doc = self.doc(runs_para(1, ("x ", {}), ("y", mark), ("\n", {})), self.heading(5, "Here", "h.2"))
        reqs, missing = gs.section_link_plan(doc, doc, "t.1")
        self.assertEqual(missing, ["gone"])  # the new Doc's marker is cleared: plain text
        self.assertEqual(reqs, [{"updateTextStyle": {"range": {"startIndex": 3, "endIndex": 4}, "textStyle": {},
                                                     "fields": "link"}}])
        mark["link"]["url"] = gs.SECTION_URL + "here"
        reqs, _ = gs.section_link_plan(self.doc(runs_para(1, ("x y\n", {})), self.heading(5, "Here", "h.2")), doc, "t.1")
        self.assertEqual(reqs[0]["updateTextStyle"]["textStyle"]["link"], {"heading": {"id": "h.2", "tabId": "t.1"}})

    def test_sync_ignores_section_links(self):
        from harness import gdoc_sync as gs
        a = self.doc(runs_para(1, ("See ", {}), ("#470", {"link": {"url": gs.SECTION_URL + "x"}}), ("\n", {})))
        b = self.doc(runs_para(1, ("See ", {}), ("#470", {"link": {"headingId": "h.1"}}), ("\n", {})))
        self.assertEqual(gs.plan(gs._blocks(b, {}), gs._blocks(a, {}), a, 100), [])

    def test_heading_without_id_gets_one(self):
        from harness import gdoc_sync as gs
        h = self.heading(5, "Here", "")
        del h["paragraph"]["paragraphStyle"]["headingId"]
        doc = self.doc(runs_para(1, ("x y\n", {})), h, self.heading(10, "Other", ""))
        reqs = gs.heading_id_plan(doc, {"here"})
        self.assertEqual([r["updateParagraphStyle"]["paragraphStyle"]["namedStyleType"] for r in reqs],
                         ["NORMAL_TEXT", "HEADING_2"])
        self.assertEqual(reqs[0]["updateParagraphStyle"]["range"], {"startIndex": 5, "endIndex": 10})


def pt(x: float) -> dict:
    return {"magnitude": x, "unit": "PT"}


def list_doc(*paras: tuple) -> dict:
    """A Doc of paragraphs (text, bullet (list id, level) or None, indentStart, indentFirstLine); list "b" is a bullet
    list, "n" a numbered one."""
    content, i = [], 1
    for text, bullet, start, first in paras:
        text += "\n"
        p = {"elements": [{"startIndex": i, "endIndex": i + len(text), "textRun": {"content": text}}],
             "paragraphStyle": {k: pt(v) for k, v in (("indentStart", start), ("indentFirstLine", first)) if v}}
        if bullet:
            p["bullet"] = {"listId": bullet[0], "nestingLevel": bullet[1]}
        content.append({"startIndex": i, "endIndex": i + len(text), "paragraph": p})
        i += len(text)
    lists = {"b": {"listProperties": {"nestingLevels": [{"glyphType": "GLYPH_TYPE_UNSPECIFIED", "glyphSymbol": "*"}] * 3}},
             "n": {"listProperties": {"nestingLevels": [{"glyphType": "DECIMAL"}] * 3}}}
    return {"body": {"content": content}, "lists": lists}


class SyncBulletTests(unittest.TestCase):
    """Task #912: a Doc paragraph with a bullet that the Markdown lacks, and the indents of list items. Seen on
    paid_features.md: a list item of an old version became a quote (indent 33 pt); the sync set the quote's indent on
    the list item on every pass (a list item's indents are not compared) and stopped with 'still differs'."""

    def setUp(self):
        from harness import gdoc_sync as gs
        self.gs = gs

    def plan(self, tgt: dict, src: dict) -> list[dict]:
        return self.gs.plan(self.gs._blocks(tgt, {}), self.gs._blocks(src, {}), src, self.gs._body_end(tgt))

    def test_list_item_paired_with_a_quote_loses_its_bullet(self):
        tgt = list_doc(("old item text", ("b", 0), 36, 18), ("end", None, 0, 0))
        src = list_doc(("a quote now", None, 33, 33), ("end", None, 0, 0))
        reqs = self.plan(tgt, src)
        self.assertEqual(reqs[0], {"deleteParagraphBullets": {"range": {"startIndex": 1, "endIndex": 15}}})
        style = next(r["updateParagraphStyle"] for r in reqs if "updateParagraphStyle" in r)
        self.assertIn("indentStart", style["fields"].split(","))
        self.assertEqual(style["paragraphStyle"]["indentStart"], pt(33))
        # After the update (no bullet, the quote's text and indents) nothing is left to do.
        done = list_doc(("a quote now", None, 33, 33), ("end", None, 0, 0))
        self.assertEqual(self.plan(done, src), [])
        self.assertEqual(self.gs.list_plan(done, src), [])
        self.assertEqual(self.gs.differences(done, src), [])

    def test_same_text_bullet_removed_by_the_list_pass_with_the_indents(self):
        tgt = list_doc(("same text", ("b", 0), 36, 18), ("end", None, 0, 0))
        src = list_doc(("same text", None, 0, 0), ("end", None, 0, 0))
        self.assertEqual(self.plan(tgt, src), [])  # text and style match: the list pass runs
        reqs = self.gs.list_plan(tgt, src)
        self.assertEqual(reqs[0], {"deleteParagraphBullets": {"range": {"startIndex": 1, "endIndex": 11}}})
        self.assertEqual(reqs[1]["updateParagraphStyle"]["paragraphStyle"],
                         {"indentFirstLine": pt(0), "indentStart": pt(0)})
        self.assertTrue(any("no list item" in d for d in self.gs.differences(tgt, src)))

    def test_indented_paragraph_that_becomes_a_list_item_loses_its_indent(self):
        tgt = list_doc(("a quote then", None, 33, 33), ("end", None, 0, 0))
        src = list_doc(("an item now", ("b", 0), 36, 18), ("end", None, 0, 0))
        style = next(r["updateParagraphStyle"] for r in self.plan(tgt, src) if "updateParagraphStyle" in r)
        self.assertIn("indentStart", style["fields"].split(","))
        self.assertEqual(style["paragraphStyle"].get("indentStart"), pt(0))
        # Then the paragraphs match and the list pass makes the bullet.
        done = list_doc(("an item now", None, 0, 0), ("end", None, 0, 0))
        self.assertEqual(self.plan(done, src), [])
        self.assertTrue(any("createParagraphBullets" in r for r in self.gs.list_plan(done, src)))

    def test_changed_list_item_keeps_its_list_indents(self):
        tgt = list_doc(("item one", ("b", 0), 36, 18), ("end", None, 0, 0))
        src = list_doc(("item two", ("b", 0), 36, 18), ("end", None, 0, 0))
        reqs = self.plan(tgt, src)
        self.assertFalse(any("deleteParagraphBullets" in r for r in reqs))
        style = next(r["updateParagraphStyle"] for r in reqs if "updateParagraphStyle" in r)
        self.assertNotIn("indentStart", style["fields"].split(","))

    def test_nesting_level_differs(self):
        tgt = list_doc(("a", ("b", 0), 36, 18), ("b", ("b", 0), 36, 18))
        src = list_doc(("a", ("b", 0), 36, 18), ("b", ("b", 1), 72, 54))
        reqs = self.gs.list_plan(tgt, src)
        self.assertIn({"insertText": {"location": {"index": 3}, "text": "\t"}}, reqs)
        self.assertTrue(any("createParagraphBullets" in r for r in reqs))
        self.assertTrue(any("level 1" in d for d in self.gs.differences(tgt, src)))

    def test_list_item_indent_differs(self):
        tgt = list_doc(("a", ("b", 0), 36, 18), ("b", ("b", 0), 0, 0))
        src = list_doc(("a", ("b", 0), 36, 18), ("b", ("b", 0), 36, 18))
        reqs = self.gs.list_plan(tgt, src)
        self.assertEqual(reqs, [{"updateParagraphStyle": {"range": {"startIndex": 3, "endIndex": 5},
                                                          "paragraphStyle": {"indentFirstLine": pt(18),
                                                                             "indentStart": pt(36)},
                                                          "fields": "indentFirstLine,indentStart"}}])
        self.assertEqual(len(self.gs.differences(tgt, src)), 1)
        self.assertIn("indent at 3", self.gs.differences(tgt, src)[0])
        self.assertEqual(self.gs.list_plan(src, src), [])
        self.assertEqual(self.gs.differences(src, src), [])


def shifted(doc: dict, after: int, by: int) -> dict:
    # The paragraphs after paragraph number `after` move by `by` indices, as a table between them would make them.
    for el in doc["body"]["content"][after + 1:]:
        el["startIndex"] += by
        el["endIndex"] += by
    return doc


class NestedListTests(unittest.TestCase):
    """Task #1276: numbered items with nested bullet lists, and text of an item after its nested list. One
    createParagraphBullets per run of items split the list at such text: the numbering restarted at 1."""

    MD = "1. Step one\n   - sub a\n   - sub b\n2. Step two\n   - sub c\n     - deeper\n"

    def test_list_kinds_of_bullets_nested_in_numbered_items(self):
        self.assertEqual(gdoc.list_kinds(self.MD),
                         [(0, 0, True), (0, 1, True), (0, 1, True), (0, 0, True), (0, 1, True), (0, 2, True)])
        md = "- top\n  1. num\n     - deep a\n     - deep b\n  2. num two\n- top two\n\npara\n\n1. new list\n"
        self.assertEqual(gdoc.list_kinds(md), [(0, 0, False), (0, 1, False), (0, 2, False), (0, 2, False),
                                               (0, 1, False), (0, 0, False), (1, 0, True)])

    def test_text_inside_an_item_does_not_split_its_list(self):
        doc = list_doc(("Step one", ("n", 0), 36, 18), ("sub a", ("n", 1), 72, 54), ("text of step one", None, 36, 36),
                       ("sub b", ("n", 1), 72, 54), ("Step two", ("n", 0), 36, 18))
        got = gdoc_sync._list_items(doc, gdoc_sync._body_paras(doc))
        self.assertEqual(got, {0: (0, 0, True), 1: (0, 1, True), 3: (0, 1, True), 4: (0, 0, True)})

    def test_new_list_after_text_is_a_new_group(self):
        # Drive's import: the parent list "n", each nested run a list of its own ("x", "y"). "y" after the text is
        # a group of its own, so the Doc's lists differ from one list and the list pass rebuilds them.
        doc = list_doc(("Step one", ("n", 0), 36, 18), ("sub a", ("x", 1), 72, 54), ("text", None, 36, 36),
                       ("sub b", ("y", 1), 72, 54), ("Step two", ("n", 0), 36, 18), ("end", None, 0, 0),
                       ("other list", ("b", 0), 36, 18))
        doc["lists"] |= {"x": doc["lists"]["b"], "y": doc["lists"]["b"]}
        got = gdoc_sync._list_items(doc, gdoc_sync._body_paras(doc))
        self.assertEqual([got[i][0] for i in (0, 1, 3, 4, 6)], [0, 0, 1, 0, 2])

    def test_rebuild_makes_one_list_over_text_inside_an_item(self):
        doc = list_doc(("Step one", ("n", 0), 36, 18), ("sub a", ("n", 1), 72, 54), ("text", None, 36, 36),
                       ("sub b", ("n", 1), 72, 54), ("Step two", ("n", 0), 36, 18), ("end", None, 0, 0))
        paras = gdoc_sync._body_paras(doc)
        want = {0: (0, 0, True), 1: (0, 1, True), 3: (0, 1, True), 4: (0, 0, True)}
        reqs = gdoc_sync._rebuild(paras, want, gdoc_sync._body_end(doc))
        creates = [r["createParagraphBullets"] for r in reqs if "createParagraphBullets" in r]
        self.assertEqual(creates, [{"range": {"startIndex": 1, "endIndex": 36 + 2},
                                    "bulletPreset": "NUMBERED_DECIMAL_ALPHA_ROMAN"}])
        text = {"startIndex": 16, "endIndex": 21}
        after = reqs[reqs.index({"createParagraphBullets": creates[0]}) + 1:]
        self.assertEqual(after, [{"deleteParagraphBullets": {"range": text}},
                                 {"updateParagraphStyle": {"range": text,
                                                           "paragraphStyle": {"indentFirstLine": pt(36),
                                                                              "indentStart": pt(36)},
                                                           "fields": "indentFirstLine,indentStart"}}])
        tabs = [r["insertText"] for r in reqs if "insertText" in r]
        self.assertEqual(tabs, [{"location": {"index": 21}, "text": "\t"}, {"location": {"index": 10}, "text": "\t"}])

    def test_split_list_in_the_doc_is_rebuilt_as_one(self):
        # A Doc published before the fix: the list restarts after the text (a second list "m").
        src = list_doc(("Step one", ("n", 0), 36, 18), ("sub a", ("n", 1), 72, 54), ("text", None, 36, 36),
                       ("sub b", ("n", 1), 72, 54), ("Step two", ("n", 0), 36, 18))
        tgt = list_doc(("Step one", ("n", 0), 36, 18), ("sub a", ("n", 1), 72, 54), ("text", None, 36, 36),
                       ("sub b", ("m", 1), 72, 54), ("Step two", ("m", 0), 36, 18))
        tgt["lists"]["m"] = tgt["lists"]["n"]
        reqs = gdoc_sync.list_plan(tgt, src)
        self.assertEqual(sum("createParagraphBullets" in r for r in reqs), 1)
        self.assertEqual(gdoc_sync.list_plan(src, src), [])

    def test_table_between_items_keeps_two_lists(self):
        doc = shifted(list_doc(("Step one", ("n", 0), 36, 18), ("Step two", ("n", 0), 36, 18), ("end", None, 0, 0)),
                      0, 5)
        paras = gdoc_sync._body_paras(doc)
        reqs = gdoc_sync._rebuild(paras, {0: (0, 0, True), 1: (0, 0, True)}, gdoc_sync._body_end(doc))
        self.assertEqual(sum("createParagraphBullets" in r for r in reqs), 2)

    def test_table_inside_an_item_wants_two_groups(self):
        # A table inside a numbered item (one Markdown list): the source wants two groups, as _rebuild can only make
        # two Doc lists there; else the list pass never ends (#1229 report, 12-09).
        src = shifted(list_doc(("Step one", ("n", 0), 36, 18), ("text after the table", ("n", 0), 36, 18),
                               ("Step two", ("n", 0), 36, 18)), 0, 5)
        want = gdoc_sync._list_items(src, gdoc_sync._body_paras(src))
        self.assertEqual([want[i][0] for i in range(3)], [0, 1, 1])
        tgt = shifted(list_doc(("Step one", ("n", 0), 36, 18), ("text after the table", ("m", 0), 36, 18),
                               ("Step two", ("m", 0), 36, 18)), 0, 5)
        tgt["lists"]["m"] = tgt["lists"]["n"]
        self.assertEqual(gdoc_sync._list_items(tgt, gdoc_sync._body_paras(tgt)), want)
        self.assertEqual(gdoc_sync.list_plan(tgt, src), [])
