#!/usr/bin/env python3
"""Live render test for gdoc: does Markdown come out right in a real Google Doc?

Publishes a sample report (every Markdown feature reports use) into a scratch Doc in the reports folder, reads the
Doc back with the Docs API and checks each block: headings, paragraphs, bullet and numbered lists with their nesting
levels, code, quotes, tables and links. Then it updates the same Doc in place to a changed version (gdoc_sync, the
path every re-publish takes) and checks again, and does the same in a second tab (gdoc-tab), then
makes a third tab with 50 tables. Links are checked too: a changed cell keeps no piece of its old link, file
names (edge/check.py, deploy.sh) do not become links, and links to sections go to their headings. The scratch Doc is deleted at the end. Needs the gdoc setup
(`gdoc check`) and network access, so it is not part of the unit tests:

  .venv/bin/python tests/gdoc_render_live.py [--keep]     # exit 0 when every block renders as expected
"""
from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from harness import gdoc  # noqa: E402

# (expected kind, text the block starts with). Kinds: h1 h2 h3 p, ul<level> ol<level> (bullet / numbered list item at
# that nesting level), code, quote, table (a table whose first cell starts with the text).
SAMPLE_A = """# Render test

A paragraph with **bold**, *italic*, `inline code` and a [link](https://example.com).
A list right after a paragraph line:
- first bullet
- second bullet
  - nested bullet (2 spaces)
    - nested twice (4 spaces)
- third bullet

## Numbered

1. step one
2. step two
   - a bullet inside a numbered item
3. step three
   - sub a
   - sub b
     - sub b deeper

   text of step three after its bullets

   - sub c
4. step four

### Code, quote and table

```
code line 1
code line 2 x=$A y=$B
```

> a quoted line

| Name | Value |
|---|---|
| alpha | 1 |
| beta | 2, see [Code](#code-quote-and-table) |
| gamma | see [gradual deployments](https://example.com/gradual-deployments) for it |

- **Bold start:** text after a bold label, with a continuation
  line indented by two spaces.
- last item

Prices: $0.20 and $0.40/h, as `x=$A y=$B` and x=$A y=$B.

Jump to [the numbered list](#numbered) or [nowhere](#no-such-section).
"""

# The two lines of the first paragraph are one paragraph (Markdown joins a paragraph's lines).
EXPECT_A = [("h1", "Render test"), ("p", "A paragraph with"),
            ("ul0", "first bullet"), ("ul0", "second bullet"), ("ul1", "nested bullet"), ("ul2", "nested twice"),
            ("ul0", "third bullet"), ("h2", "Numbered"), ("ol0", "step one"), ("ol0", "step two"),
            # One preset per Doc list: a bullet nested in a numbered list is numbered too (a., b.); splitting the list
            # would restart its numbering.
            ("ol1", "a bullet inside"), ("ol0", "step three"), ("ol1", "sub a"), ("ol1", "sub b"),
            ("ol2", "sub b deeper"), ("quote", "text of step three"), ("ol1", "sub c"), ("ol0", "step four"),
            ("h3", "Code, quote and table"), ("code", "code line 1"),
            ("quote", "a quoted line"), ("table", "Name"), ("ul0", "Bold start:"), ("ul0", "last item"),
            ("p", "Prices: $0.20 and $0.40/h, as x=$A y=$B and x=$A y=$B.")]

# Version B: items added, removed and re-nested, as a report changes between publishes; a list item
# becomes a quote (its bullet must go).
SAMPLE_B = SAMPLE_A.replace("- second bullet\n  - nested bullet (2 spaces)\n",
                            "- second bullet, changed\n  - nested bullet (2 spaces)\n  - a new nested bullet\n") \
                   .replace("- third bullet\n", "- third bullet\n- a new fourth bullet\n") \
                   .replace("2. step two\n   - a bullet inside a numbered item\n", "2. step two\n") \
                   .replace("see [gradual deployments](https://example.com/gradual-deployments) for it",
                            "run the edge check script edge/check.py and deploy.sh for it") \
                   .replace("Jump to [the numbered list](#numbered) or [nowhere](#no-such-section).",
                            "Jump back to [the numbered list](#numbered) and [the title](#render-test).") \
                   .replace("- last item\n", "\n> last item\n")  # a list item becomes a quote (task #912)
EXPECT_B = [("h1", "Render test"), ("p", "A paragraph with"),
            ("ul0", "first bullet"), ("ul0", "second bullet, changed"), ("ul1", "nested bullet"),
            ("ul1", "a new nested bullet"), ("ul2", "nested twice"), ("ul0", "third bullet"),
            ("ul0", "a new fourth bullet"), ("h2", "Numbered"), ("ol0", "step one"), ("ol0", "step two"),
            ("ol0", "step three"), ("ol1", "sub a"), ("ol1", "sub b"), ("ol2", "sub b deeper"),
            ("quote", "text of step three"), ("ol1", "sub c"), ("ol0", "step four"),
            ("h3", "Code, quote and table"), ("code", "code line 1"), ("quote", "a quoted line"),
            ("table", "Name"), ("ul0", "Bold start:"), ("quote", "last item"),
            ("p", "Prices: $0.20 and $0.40/h, as x=$A y=$B and x=$A y=$B.")]


# Linked texts (in paragraphs and table cells) in each version: a changed cell must not keep a piece of its old link,
# and file names such as edge/check.py or deploy.sh must not become links (task #752).
LINKS_A = ["link", "Code", "gradual deployments", "the numbered list"]
LINKS_B = ["link", "Code", "the numbered list", "the title"]
# Links to sections ([text](#anchor), task #883): (linked text, text of the heading it goes to). "nowhere" has no
# heading: it stays plain text.
SECTIONS_A = [("Code", "Code, quote and table"), ("the numbered list", "Numbered")]
SECTIONS_B = [("Code", "Code, quote and table"), ("the numbered list", "Numbered"), ("the title", "Render test")]

# Many new tables in a new tab (task #752: one pass per new table went over the pass limit).
N_TABLES = 50
SAMPLE_T = "# Tables\n\n" + "\n".join(
    f"## Part {i}\n\nText {i} before the table.\n\n| File | Note |\n|---|---|\n"
    f"| edge/check.py | run deploy.sh {i} |\n| row {i} | see [docs](https://example.com/{i}) |\n"
    for i in range(N_TABLES)) + "\nThe end.\n"
EXPECT_T = [("h1", "Tables")] + [x for i in range(N_TABLES) for x in
                                 (("h2", f"Part {i}"), ("p", f"Text {i} before"), ("table", "File"))] + [("p", "The end.")]
LINKS_T = ["docs"] * N_TABLES


# Items that must be in one Doc list (numbering goes on: 1, 2, 3, 4), also after a paragraph inside an item
# (task #1276: the list was split there and step four was numbered 1).
ONE_LIST = ["step one", "step two", "step three", "sub a", "sub c", "step four"]


EQ = "<equation>"  # the import makes "$x ... y=$" an equation unless prevented


def blocks(doc: dict) -> list[tuple[str, str]]:
    """The Doc body as (kind, text) blocks, in order."""
    lists = doc.get("lists", {})
    out = []
    for el in doc["body"]["content"]:
        if "table" in el:
            cell = el["table"]["tableRows"][0]["tableCells"][0]["content"][0]["paragraph"]
            out.append(("table", "".join(r.get("textRun", {}).get("content", "") for r in cell["elements"]).strip()))
            continue
        p = el.get("paragraph")
        if not p:
            continue
        text = "".join(EQ if "equation" in r else r.get("textRun", {}).get("content", "") for r in p["elements"]).strip()
        if not text:
            continue
        style = p.get("paragraphStyle", {})
        named = style.get("namedStyleType", "NORMAL_TEXT")
        runs = [r["textRun"] for r in p["elements"] if "textRun" in r]
        mono = runs and all("courier" in (r.get("textStyle", {}).get("weightedFontFamily", {}) or {}).get("fontFamily", "").lower()
                            or "mono" in (r.get("textStyle", {}).get("weightedFontFamily", {}) or {}).get("fontFamily", "").lower()
                            for r in runs)
        if "bullet" in p:
            level = p["bullet"].get("nestingLevel", 0)
            levels = lists.get(p["bullet"]["listId"], {}).get("listProperties", {}).get("nestingLevels", [])
            glyph = levels[level].get("glyphType", "") if level < len(levels) else ""
            ordered = bool(glyph) and glyph not in ("GLYPH_TYPE_UNSPECIFIED", "NONE")
            out.append((f"{'ol' if ordered else 'ul'}{level}", text))
        elif named.startswith("HEADING_"):
            out.append((f"h{named[-1]}", text))
        elif named == "TITLE":
            out.append(("h1", text))
        elif mono:
            out.append(("code", text))
        elif style.get("indentStart", {}).get("magnitude", 0) > 0 or style.get("borderLeft", {}).get("width", {}).get("magnitude", 0) > 0:
            out.append(("quote", text))
        else:
            out.append(("p", text))
    return out


def links(doc: dict) -> list[str]:
    """The texts that are links, in order, in paragraphs and table cells."""
    out: list[str] = []

    def walk(content: list) -> None:
        for el in content:
            if "table" in el:
                for row in el["table"]["tableRows"]:
                    for cell in row["tableCells"]:
                        walk(cell["content"])
            for r in el.get("paragraph", {}).get("elements", []):
                run = r.get("textRun", {})
                if run.get("textStyle", {}).get("link"):
                    if out and out[-1][1] == r["startIndex"]:  # one link split in runs
                        out[-1] = (out[-1][0] + run["content"], r["endIndex"])
                    else:
                        out.append((run["content"], r["endIndex"]))
    walk(doc["body"]["content"])
    return [t.strip() for t, _ in out]


def sections(doc: dict) -> list[tuple[str, str]]:
    """(linked text, heading text) of each link to a heading of the Doc, in order."""
    heads = {el["paragraph"]["paragraphStyle"]["headingId"]: gdoc.gdoc_sync._el_text(el).strip()
             for el in doc["body"]["content"] if el.get("paragraph", {}).get("paragraphStyle", {}).get("headingId")}
    out: list[tuple[str, str, int]] = []
    for el in gdoc.gdoc_sync._all_paras(doc["body"]["content"]):
        for r in el["paragraph"].get("elements", []):
            link = r.get("textRun", {}).get("textStyle", {}).get("link") or {}
            if not link or "url" in link:
                continue
            hid = gdoc.gdoc_sync._link_heading(link)
            text = r["textRun"]["content"]
            if out and out[-1][2] == r["startIndex"]:
                out[-1] = (out[-1][0] + text, out[-1][1], r["endIndex"])
            else:
                out.append((text, heads.get(hid, f"(no heading {hid})"), r["endIndex"]))
    return [(t.strip(), h) for t, h, _ in out]


def compare_sections(doc: dict, want: list[tuple[str, str]], label: str) -> int:
    got = sections(doc)
    if got != want:
        print(f"  [{label}] SECTION LINKS: Doc {got}, wanted {want}")
        return 1
    return 0


def compare_one_list(doc: dict, texts: list[str], label: str) -> int:
    ids = {gdoc.gdoc_sync._para_text(p).strip(): p["bullet"]["listId"]
           for _, p in gdoc.gdoc_sync._body_paras(doc) if "bullet" in p}
    got = {ids.get(t) for t in texts}
    if len(got) != 1 or None in got:
        print(f"  [{label}] ONE LIST: items {texts} are in lists {[ids.get(t) for t in texts]}")
        return 1
    return 0


def compare_links(doc: dict, want: list[str], label: str) -> int:
    got = links(doc)
    if got != want:
        print(f"  [{label}] LINKS: Doc {got}, wanted {want}")
        return 1
    return 0


def compare(got: list[tuple[str, str]], want: list[tuple[str, str]], label: str) -> int:
    """Each expected block must appear in order; prints every mismatch. Returns the number of problems."""
    problems, i = 0, 0
    for kind, start in want:
        j = next((k for k in range(i, len(got)) if got[k][1].startswith(start)), None)
        if j is None:
            print(f"  [{label}] MISSING {kind:5s} {start!r}")
            problems += 1
            continue
        if got[j][0] != kind:
            print(f"  [{label}] WRONG   {start!r}: expected {kind}, got {got[j][0]}")
            problems += 1
        i = j + 1
    joined = "\n".join(t for _, t in got)
    for line in joined.splitlines():
        if EQ in line:
            print(f"  [{label}] EQUATION made by the import: {line!r}")
            problems += 1
    for marker in ("- second", "- first", "1. step", "  - nested"):
        if marker in joined:
            print(f"  [{label}] RAW MARKDOWN left in the text: {marker!r}")
            problems += 1
    return problems


def page(md: str, title: str) -> str:
    return f"<html><head><meta charset='utf-8'><title>{title}</title></head><body>{gdoc._to_html(md)}</body></html>"


def main() -> int:
    keep = "--keep" in sys.argv
    title = f"gdoc render test {time.strftime('%Y%m%d-%H%M%S')}"
    meta = {"name": title, "mimeType": gdoc.DOC_MIME, "parents": [gdoc._folder_id()]}
    doc = gdoc._upload("POST", f"{gdoc.UPLOAD}/files?uploadType=multipart&fields=id", meta, page(SAMPLE_A, title))["id"]
    gdoc.gdoc_sync.normalize_lists(gdoc._docs_api, doc, gdoc.list_kinds(SAMPLE_A))  # as publish does
    gdoc.gdoc_sync.link_sections(gdoc._docs_api, doc, doc)
    print(f"scratch Doc https://docs.google.com/document/d/{doc}/edit")
    try:
        get = lambda: gdoc._docs_api("GET", f"https://docs.googleapis.com/v1/documents/{doc}", None)  # noqa: E731
        n_a = compare(blocks(get()), EXPECT_A, "new Doc") + compare_links(get(), LINKS_A, "new Doc")
        n_a += compare_sections(get(), SECTIONS_A, "new Doc") + compare_one_list(get(), ONE_LIST, "new Doc")
        edits = gdoc._update_in_place(doc, title, page(SAMPLE_B, title), gdoc.list_kinds(SAMPLE_B))
        label = f"in-place update, {edits} edits"
        n_b = compare(blocks(get()), EXPECT_B, label) + compare_links(get(), LINKS_B, label)
        n_b += compare_sections(get(), SECTIONS_B, label) + compare_one_list(get(), ONE_LIST, label)
        # The same version again changes nothing: unchanged text (and comments on it) is not touched.
        again = gdoc._update_in_place(doc, title, page(SAMPLE_B, title), gdoc.list_kinds(SAMPLE_B))
        if again:
            print(f"  [re-publish of the same version] {again} edits, wanted 0")
            n_b += 1
        # A second tab ("Archive", from its own Markdown file, as a gdoc-tab line makes it): made, then updated in
        # place; the first tab must not change.
        with tempfile.TemporaryDirectory() as tmp:
            md = Path(tmp) / "archive.md"
            md.write_text(SAMPLE_A)
            tab = gdoc._publish_tab(doc, "Archive", md, {}, {})
            tab_get = lambda: gdoc.gdoc_sync.tab_content(gdoc._docs_api, doc, tab)  # noqa: E731
            n_t = compare(blocks(tab_get()), EXPECT_A, "new tab") + compare_links(tab_get(), LINKS_A, "new tab")
            n_t += compare_sections(tab_get(), SECTIONS_A, "new tab")
            md.write_text(SAMPLE_B)
            n_t += compare(blocks(tab_get()) if gdoc._publish_tab(doc, "Archive", md, {}, {}) == tab else [],
                           EXPECT_B, "tab updated in place")
            n_t += compare_links(tab_get(), LINKS_B, "tab updated in place")
            n_t += compare_sections(tab_get(), SECTIONS_B, "tab updated in place")
            # A third tab with many tables, made in one publish.
            many = Path(tmp) / "tables.md"
            many.write_text(SAMPLE_T)
            t0 = time.time()
            tab3 = gdoc._publish_tab(doc, "Tables", many, {}, {})
            got = blocks(gdoc.gdoc_sync.tab_content(gdoc._docs_api, doc, tab3))
            n_m = compare(got, EXPECT_T, f"tab with {N_TABLES} tables")
            n_m += compare_links(gdoc.gdoc_sync.tab_content(gdoc._docs_api, doc, tab3), LINKS_T, "tab with tables")
            if sum(k == "table" for k, _ in got) != N_TABLES:
                print(f"  [tab with tables] {sum(k == 'table' for k, _ in got)} tables, wanted {N_TABLES}")
                n_m += 1
            print(f"  tab with {N_TABLES} tables made in {time.time() - t0:.0f} s")
        n_t += compare(blocks(get()), EXPECT_B, "first tab after the tab updates")
        print(f"new Doc: {n_a} problems; in-place update: {n_b} problems; second tab: {n_t} problems; "
              f"tab with {N_TABLES} tables: {n_m} problems")
        return 1 if n_a or n_b or n_t or n_m else 0
    finally:
        if not keep:
            gdoc._api("DELETE", f"{gdoc.API}/files/{doc}")


if __name__ == "__main__":
    sys.exit(main())
