"""Update a Google Doc in place so it matches another Doc, with the Google Docs API.

The new version of a report is imported (Drive HTML conversion) into a temporary Doc; this module then edits the
published Doc until its body equals the temporary Doc's. Only what changed is edited:
  * unchanged paragraphs and tables are not touched, so comments on them, the link and the sharing persist;
  * a changed paragraph gets a character-level edit (only the changed spans are deleted and inserted), then the
    paragraph and text styles of the new version;
  * new paragraphs, tables and images are inserted; removed ones are deleted; table rows are inserted or deleted.
Edits go from the end of the Doc backwards, so the indices of the parts not yet edited stay valid. Some edits need a
second pass (a new table is filled once it exists), so sync() repeats until no difference is left.
"""
from __future__ import annotations

import difflib
import hashlib
import io
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field

from PIL import Image

DOCS = "https://docs.googleapis.com/v1/documents"
OBJ = "\ufffc"  # one index in the Doc: an inline image
TEXT_KEYS = ("bold", "italic", "underline", "strikethrough", "smallCaps", "baselineOffset", "link",
             "weightedFontFamily", "fontSize", "foregroundColor", "backgroundColor")
# Not spacingMode: Drive sets COLLAPSE_LISTS on some paragraphs, and the Docs API does not keep it when it is set.
PARA_KEYS = ("namedStyleType", "alignment", "lineSpacing", "direction", "spaceAbove", "spaceBelow",
             "indentFirstLine", "indentStart", "indentEnd", "keepLinesTogether", "keepWithNext", "avoidWidowAndOrphan")
INDENTS = ("indentFirstLine", "indentStart", "indentEnd")
MAX_PASSES = 40  # hard cap, plus one per table of the new version; a sync also stops after STALL_PASSES passes without fewer differences
STALL_PASSES = 3
SETTLE_S = 1.0  # wait after an update before reading the Doc again (the API can lag behind its last edit)

Api = Callable[[str, str, dict | None], dict]


@dataclass
class Para:
    start: int
    end: int
    text: str  # with OBJ for each inline image, ending with "\n"
    runs: list[tuple[int, int, str]]  # (offset, end offset, text style as JSON)
    style: str
    bullet: tuple | None
    images: list[tuple[int, ImageKey, dict]] = field(default_factory=list)  # (offset, picture and size, properties)
    atomic: bool = False  # holds an element that cannot be partly deleted (an equation)

    @property
    def sig(self) -> tuple:
        return ("p", self.text, tuple(self.runs), self.style, tuple((o, h) for o, h, _ in self.images))


@dataclass
class Table:
    start: int
    end: int
    rows: list[list[list[Para]]]  # row -> cell -> paragraphs

    @property
    def sig(self) -> tuple:
        return ("t", tuple(self.row_sig(r) for r in self.rows))

    @staticmethod
    def row_sig(row: list[list[Para]]) -> tuple:
        return tuple(tuple(p.sig for p in cell) for cell in row)

    @property
    def cols(self) -> int:
        return len(self.rows[0]) if self.rows else 0


def sync(api: Api, target: str, source: str, tab: str | None = None) -> int:
    """Edit the target Doc until its body equals the source Doc's. tab: the id of the target's tab to edit (the
    source is always its first tab); None edits the target's first tab, as for a Doc without tabs."""
    images: dict[str, str] = {}
    total = 0
    best, stalled = None, 0
    limit, n = MAX_PASSES, 0
    while n < limit:
        if n:
            time.sleep(SETTLE_S)
        tgt, src = tab_content(api, target, tab), api("GET", f"{DOCS}/{source}", None)
        old, new = _blocks(tgt, images), _blocks(src, images)
        if not n:  # a new table can take passes of its own (made, then filled): more tables, more passes
            limit += sum(isinstance(b, Table) for b in new)
        n += 1
        reqs = plan(old, new, src, _body_end(tgt))
        if not reqs:  # text and styles match: now the lists (which paragraphs are list items, at which level)
            reqs = list_plan(tgt, src)
        if tab is not None:
            reqs = _in_tab(reqs, tab)
        if not reqs:
            return total
        # A large update needs many passes; keep going while the differences shrink. The number of requests alone is
        # not the measure: a new table is inserted alone (one request) and filled on the next pass, so a section with
        # several new tables gives 1, 200, 1, 150, ... requests while it converges (task #519). The measure is the
        # number of blocks of the new version not yet in the Doc, then the number of the Doc's blocks not in the new
        # version, then the number of requests.
        left = _distance(old, new, reqs)
        if best is None or left < best:
            best, stalled = left, 0
        else:
            stalled += 1
            if stalled >= STALL_PASSES:
                break
        api("POST", f"{DOCS}/{target}:batchUpdate", {"requests": reqs})
        total += len(reqs)
    try:
        shown = differences(tgt, src, images)
    except (KeyError, IndexError, TypeError, ValueError) as e:  # the report of the stop must not hide it
        shown = [f"(cannot list them: {e!r})"]
    more = f"\n  ... and {len(shown) - MAX_SHOWN} more (gdoc diff <file.md> shows all)" if len(shown) > MAX_SHOWN else ""
    raise SystemExit(f"the Doc {target} still differs from the new version after {n} passes "
                     f"({len(reqs)} edits left, no progress for {stalled} passes); nothing was lost, but check the Doc. "
                     f"Edits left: {_short_reqs(reqs)}\nDifferences left:\n  " + "\n  ".join(shown[:MAX_SHOWN]) + more)


MAX_SHOWN = 20  # differences shown in the error of a sync that stops

# ------------------------------------------------------------------------------------------------ section links
# A Markdown link to a section of the same report ([text](#anchor)) goes into the HTML import as a link to
# SECTION_URL + anchor (gdoc._to_html), as the import cannot link to a heading. After the import or the sync,
# link_sections links that text to the Doc heading whose GitHub anchor is the anchor (Docs API heading link). The sync
# does not compare in-Doc links or the markers (_style), so the heading links of unchanged text stay as they are.
SECTION_URL = "https://gdoc-section.invalid/"
LINK_LOOK = ("foregroundColor", "underline")  # set with a section link, as the source has them


def slug(text: str) -> str:
    """The GitHub anchor of a heading text: lowercase, punctuation dropped, each space a hyphen."""
    return re.sub(r"[^\w\- ]", "", text.strip().lower()).replace(" ", "-")


def slugs(texts: list[str]) -> list[str]:
    """The GitHub anchors of headings in order: a repeated anchor gets -1, -2, ..."""
    out, seen = [], {}
    for t in texts:
        base = a = slug(t)
        while a in seen:
            seen[base] += 1
            a = f"{base}-{seen[base]}"
        seen[a] = 0
        out.append(a)
    return out


def _in_doc_link(link: dict | None) -> bool:
    return link is not None and ("url" not in link or link["url"].startswith(SECTION_URL))


def _link_heading(link: dict) -> str | None:
    """The heading id of an in-Doc link (legacy headingId or heading.id); None for a bookmark or a marker."""
    return link.get("headingId") or (link.get("heading") or {}).get("id")


def _all_paras(content: list) -> list[dict]:
    out = []
    for el in content:
        if "paragraph" in el:
            out.append(el)
        elif "table" in el:
            for row in el["table"]["tableRows"]:
                for cell in row["tableCells"]:
                    out += _all_paras(cell["content"])
    return out


def _el_text(el: dict) -> str:
    return "".join(e.get("textRun", {}).get("content", "") for e in el["paragraph"].get("elements", []))


def _link_spans(el: dict, keep: Callable[[dict], bool]) -> list[tuple[int, int, dict, dict]]:
    """(start, end, link, text style of its first run) of the paragraph's links that keep() accepts; a link split in
    runs is one span."""
    out: list[tuple[int, int, dict, dict]] = []
    for e in el["paragraph"].get("elements", []):
        style = e.get("textRun", {}).get("textStyle", {})
        link = style.get("link")
        if link is None or not keep(link):
            continue
        if out and out[-1][1] == e["startIndex"] and out[-1][2] == link:
            out[-1] = (out[-1][0], e["endIndex"], link, out[-1][3])
        else:
            out.append((e["startIndex"], e["endIndex"], link, style))
    return out


def section_link_plan(tgt: dict, src: dict, tab: str | None = None) -> tuple[list[dict], list[str]]:
    """Requests that give the target the section links of the source, and the anchors with no heading. The source
    marks a section link with SECTION_URL + anchor; the target gets a link to its heading with that GitHub anchor.
    Other in-Doc links of the target (old section links, markers) are cleared. Paragraphs pair by text, in order."""
    content = tgt["body"]["content"]
    ids = {a: el["paragraph"]["paragraphStyle"]["headingId"] for a, el in _headings(tgt).items()
           if el["paragraph"]["paragraphStyle"].get("headingId")}
    tp, sp = _all_paras(content), _all_paras(src["body"]["content"])
    sm = difflib.SequenceMatcher(None, [_el_text(e) for e in tp], [_el_text(e) for e in sp], autojunk=False)
    clears, sets, missing = [], [], []
    for i, j, n in sm.get_matching_blocks():
        for t, s in zip(tp[i:i + n], sp[j:j + n]):
            shift = t["startIndex"] - s["startIndex"]
            want = {}
            want, look = {}, {}
            for a, b, link, style in _link_spans(s, lambda x: x.get("url", "").startswith(SECTION_URL)):
                anchor = urllib.parse.unquote(link["url"][len(SECTION_URL):]).lower()
                if anchor in ids:
                    want[(a + shift, b + shift)] = ids[anchor]
                    look[(a + shift, b + shift)] = {k: style[k] for k in LINK_LOOK if k in style}
                else:
                    missing.append(anchor)
            have = {(a, b): _link_heading(link) or "" for a, b, link, _ in _link_spans(t, _in_doc_link)}  # "": marker
            for (a, b), h in have.items():
                if want.get((a, b)) != h:
                    clears.append({"updateTextStyle": {"range": {"startIndex": a, "endIndex": b}, "textStyle": {},
                                                       "fields": "link"}})
            for (a, b), h in want.items():
                if have.get((a, b)) != h:
                    # The Docs API gives a new link its own color: keep the source's, or the next sync sees a change.
                    link = {"heading": {"id": h, "tabId": tab}} if tab else {"headingId": h}
                    sets.append({"updateTextStyle": {"range": {"startIndex": a, "endIndex": b},
                                                     "textStyle": {"link": link, **look[(a, b)]},
                                                     "fields": ",".join(("link",) + LINK_LOOK)}})
    return clears + sets, missing


def _headings(doc: dict) -> dict[str, dict]:
    """The Doc's heading paragraphs by GitHub anchor."""
    heads = [el for el in doc["body"]["content"]
             if el.get("paragraph", {}).get("paragraphStyle", {}).get("namedStyleType", "").startswith("HEADING_")]
    return dict(zip(slugs([_el_text(el) for el in heads]), heads))


def _anchors(doc: dict) -> set[str]:
    """The anchors the Doc's section markers link to."""
    return {urllib.parse.unquote(link["url"][len(SECTION_URL):]).lower() for el in _all_paras(doc["body"]["content"])
            for _, _, link, _ in _link_spans(el, lambda x: x.get("url", "").startswith(SECTION_URL))}


def heading_id_plan(tgt: dict, anchors: set[str]) -> list[dict]:
    """Requests that give a heading id to each heading a link goes to. Headings of the Drive import have none; a
    heading gets one when its named style is set again (normal text, then the heading style)."""
    reqs = []
    for a, el in _headings(tgt).items():
        style = el["paragraph"]["paragraphStyle"]
        if a in anchors and not style.get("headingId"):
            rng = {"startIndex": el["startIndex"], "endIndex": el["endIndex"]}
            reqs += [{"updateParagraphStyle": {"range": dict(rng), "paragraphStyle": {"namedStyleType": named},
                                               "fields": "namedStyleType"}}
                     for named in ("NORMAL_TEXT", style["namedStyleType"])]
    return reqs


def link_sections(api: Api, target: str, source: str, tab: str | None = None) -> int:
    """Link the section links of the source Doc (SECTION_URL markers) to the target's headings; source may be the
    target itself (a new Doc). Prints a warning for each anchor with no heading (its text stays plain). The number of
    edits."""
    tgt = tab_content(api, target, tab)
    src = tgt if source == target and tab is None else api("GET", f"{DOCS}/{source}", None)
    ids = heading_id_plan(tgt, _anchors(src))
    if ids:
        api("POST", f"{DOCS}/{target}:batchUpdate", {"requests": _in_tab(ids, tab) if tab else ids})
        time.sleep(SETTLE_S)
        tgt = tab_content(api, target, tab)
        src = tgt if source == target and tab is None else src
    reqs, missing = section_link_plan(tgt, src, tab)
    for a in dict.fromkeys(missing):
        print(f"warning: the link to #{a} has no heading with that anchor in the Doc: it stays plain text",
              file=sys.stderr)
    if reqs:
        api("POST", f"{DOCS}/{target}:batchUpdate", {"requests": _in_tab(reqs, tab) if tab else reqs})
    return len(ids) + len(reqs)

# ------------------------------------------------------------------------------------------------ tabs
# A Doc can have tabs. Without includeTabsContent the Docs API reads and edits the first tab only, so a Doc with one
# tab (every Doc before tabs) works as before. Another tab is read from "tabs" and edited with its tabId in each
# location and range of the same requests.
LOCATION_KEYS = ("location", "range", "tableStartLocation", "endOfSegmentLocation")


def tab_content(api: Api, doc: str, tab: str | None) -> dict:
    """The Doc's content (body, lists, inline objects, named styles) of one tab; tab None: the first tab."""
    if tab is None:
        return api("GET", f"{DOCS}/{doc}", None)
    found = next((t for t in _tabs(api("GET", f"{DOCS}/{doc}?includeTabsContent=true", None))
                  if t["tabProperties"]["tabId"] == tab), None)
    if found is None:
        raise SystemExit(f"the Doc {doc} has no tab {tab}")
    return found["documentTab"]


def ensure_tab(api: Api, doc: str, title: str) -> str:
    """The id of the Doc's tab with this title; a new last tab when there is none."""
    for t in _tabs(api("GET", f"{DOCS}/{doc}?includeTabsContent=true", None)):
        if t["tabProperties"].get("title") == title:
            return t["tabProperties"]["tabId"]
    reply = api("POST", f"{DOCS}/{doc}:batchUpdate",
                {"requests": [{"addDocumentTab": {"tabProperties": {"title": title}}}]})
    return reply["replies"][0]["addDocumentTab"]["tabProperties"]["tabId"]


def _tabs(doc: dict) -> list[dict]:
    out, todo = [], list(doc.get("tabs", []))
    while todo:
        t = todo.pop(0)
        out.append(t)
        todo += t.get("childTabs", [])
    return out


def _in_tab(x, tab: str):
    if isinstance(x, dict):
        for k, v in x.items():
            if k in LOCATION_KEYS and isinstance(v, dict):
                v["tabId"] = tab
            _in_tab(v, tab)
    elif isinstance(x, list):
        for v in x:
            _in_tab(v, tab)
    return x


def _distance(old: list, new: list, reqs: list[dict]) -> tuple[int, int, int]:
    ops = difflib.SequenceMatcher(None, [b.sig for b in old], [b.sig for b in new], autojunk=False).get_opcodes()
    return (sum(j2 - j1 for tag, _, _, j1, j2 in ops if tag != "equal"),
            sum(i2 - i1 for tag, i1, i2, _, _ in ops if tag != "equal"), len(reqs))


def _short_reqs(reqs: list[dict], limit: int = 5) -> str:
    def one(r: dict) -> str:
        kind, body = next(iter(r.items()))
        text = json.dumps(body, sort_keys=True)
        return f"{kind} {text[:160]}" + ("..." if len(text) > 160 else "")
    return "; ".join(one(r) for r in reqs[:limit]) + (f"; ... ({len(reqs) - limit} more)" if len(reqs) > limit else "")


# ------------------------------------------------------------------------------------------------ diagnostics
def differences(tgt: dict, src: dict, images: dict[str, str] | None = None) -> list[str]:
    """The differences between the Doc (tgt) and the new version (src), one line each, as the sync sees them: what
    is missing or extra, which text or style differs (with a short context), and the list items that differ. Empty
    when the two are the same for the sync."""
    images = {} if images is None else images
    out = _block_diffs(_blocks(tgt, images), _blocks(src, images), "")
    if not out:
        tp, sp = _body_paras(tgt), _body_paras(src)
        want, have = _list_items(src, sp), _list_items(tgt, tp)
        for i in sorted(set(want) | set(have)):
            if len(tp) == len(sp) and want.get(i) != have.get(i):
                el = tp[i][0]
                out.append(f"list item at {el['startIndex']}: Doc {_list_desc(have.get(i))}, wanted "
                           f"{_list_desc(want.get(i))}; text {_clip(_para_text(tp[i][1]))}")
        if len(tp) == len(sp):
            for i, style in _indent_diffs(tp, sp, want):
                el = tp[i][0]
                out.append(f"indent at {el['startIndex']}: Doc {_indent_desc(_indents(tp[i][1]))}, wanted "
                           f"{_indent_desc(style)}; text {_clip(_para_text(tp[i][1]))}")
    return out


def _indent_desc(style: dict) -> str:
    return ", ".join(f"{k} {style[k]['magnitude']:g} pt" for k in LIST_INDENTS)


def _list_desc(item: tuple | None) -> str:
    return "no list item" if item is None else f"list {item[0]} level {item[1]} " + ("numbered" if item[2] else "bullet")


def _block_diffs(old: list, new: list, where: str) -> list[str]:
    out: list[str] = []
    ops = difflib.SequenceMatcher(None, [b.sig for b in old], [b.sig for b in new], autojunk=False).get_opcodes()
    for tag, i1, i2, j1, j2 in ops:
        if tag == "equal":
            continue
        pairs, dels, ins = _pair(old[i1:i2], new[j1:j2])
        for o, n in pairs:
            out += _para_diffs(o, n, where) if isinstance(o, Para) else _table_diffs(o, n, where)
        for o in dels:
            out.append(f"{where}extra in the Doc: {_block_desc(o)}")
        at = old[i2].start if i2 < len(old) else (old[-1].end if old else 0)
        for n in ins:
            out.append(f"{where}missing in the Doc (at {at}): {_block_desc(n, index=False)}")
    return out


def _block_desc(b, index: bool = True) -> str:
    pos = f" at {b.start}-{b.end}" if index else ""
    if isinstance(b, Table):
        first = b.rows[0][0][0].text if b.rows and b.rows[0] and b.rows[0][0] else ""
        return f"table {len(b.rows)}x{b.cols}{pos}, first cell {_clip(first)}"
    return f"paragraph{pos} {_clip(b.text)}"


def _para_diffs(o: Para, n: Para, where: str) -> list[str]:
    out: list[str] = []
    head = f"{where}paragraph at {o.start}-{o.end}"
    if o.text != n.text:
        sm = difflib.SequenceMatcher(None, o.text, n.text, autojunk=False)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag != "equal":
                ctx = o.text[max(0, i1 - 20):i1]
                out.append(f"{head}: text {tag} at offset {_u16(o.text[:i1])}: Doc {o.text[i1:i2]!r}, wanted "
                           f"{n.text[j1:j2]!r} (after ...{ctx!r})")
    elif o.runs != n.runs:
        have, want = dict(((a, b), s) for a, b, s in o.runs), dict(((a, b), s) for a, b, s in n.runs)
        for (a, b), s in want.items():
            if have.get((a, b)) != s:
                out.append(f"{head}: text style of {o.text[a:b][:40]!r} (offset {a}-{b}) "
                           f"{_style_diff(_style_at(o.runs, a), s)}")
        if not out:
            out.append(f"{head}: text style runs differ: Doc {o.runs}, wanted {n.runs}")
    if o.style != n.style:
        out.append(f"{head}: paragraph style {_style_diff(o.style, n.style)}; text {_clip(o.text)}")
    if [x[1] for x in o.images] != [x[1] for x in n.images]:
        out.append(f"{head}: image differs; text {_clip(o.text)}")
    return out or [f"{head}: differs (signature only); text {_clip(o.text)}"]


def _style_diff(have: str, want: str) -> str:
    h, w = json.loads(have), json.loads(want)
    keys = sorted(k for k in set(h) | set(w) if h.get(k) != w.get(k))
    return ", ".join(f"{k}: Doc {json.dumps(h.get(k))}, wanted {json.dumps(w.get(k))}" for k in keys)


def _style_at(runs: list[tuple[int, int, str]], off: int) -> str:
    return next((s for a, b, s in runs if a <= off < b), "{}")


def _table_diffs(o: Table, n: Table, where: str) -> list[str]:
    head = f"{where}table at {o.start}-{o.end}"
    if len(o.rows) != len(n.rows):
        return [f"{head}: Doc {len(o.rows)} rows, wanted {len(n.rows)}"]
    out: list[str] = []
    for r, (orow, nrow) in enumerate(zip(o.rows, n.rows)):
        for c, (ocell, ncell) in enumerate(zip(orow, nrow)):
            out += _block_diffs(ocell, ncell, f"{head} cell ({r},{c}): ")
    return out


def _clip(text: str, n: int = 60) -> str:
    return repr(text[:n] + ("..." if len(text) > n else ""))


def plan(old: list, new: list, src_doc: dict, seg_end: int) -> list[dict]:
    reqs: list[dict] = []
    ops = difflib.SequenceMatcher(None, [b.sig for b in old], [b.sig for b in new], autojunk=False).get_opcodes()
    for tag, i1, i2, j1, j2 in reversed(ops):
        if tag == "equal":
            continue
        pairs, dels, ins = _pair(old[i1:i2], new[j1:j2])
        # Back to front: the inserted run sits after the paired ones, the deleted ones are after them too. New text
        # at the end of the segment would hang on a block deleted in this pass: it waits for the next pass.
        # A new table goes after old[i2 - 1]; when that block is deleted in this pass, the table would sit inside the
        # deleted range (the newline before a table cannot be deleted): it waits for the next pass too.
        if ins and not (dels and i2 == len(old)) and not (dels and isinstance(ins[0], Table)):
            reqs += _insert_blocks(old, i2, ins, src_doc, seg_end)
        if dels:
            reqs += _delete_blocks(old, dels, seg_end)
        for o, n in reversed(pairs):
            reqs += _edit_para(o, n, src_doc, seg_end) if isinstance(o, Para) else _edit_table(o, n, src_doc)
    return reqs


def _pair(old: list, new: list) -> tuple[list, list, list]:
    # Pair changed blocks of the same kind in order (a paragraph whose text or style changed); the rest of the old
    # ones are deleted and the rest of the new ones inserted. Tables pair only with the same number of columns.
    pairs, k = [], 0
    for o, n in zip(old, new):
        same_kind = type(o) is type(n) and (isinstance(o, Para) or o.cols == n.cols)
        if not same_kind:
            break
        pairs.append((o, n))
        k += 1
    return pairs, old[k:], new[k:]


def _edit_para(o: Para, n: Para, src_doc: dict, seg_end: int) -> list[dict]:
    # The links of the Doc's paragraph are cleared first, each on its own range, while the old indices are still
    # valid: _style_para then sets the links of the new version. A link must be cleared on a range that starts in the
    # link: an updateTextStyle that clears "link" on a range that starts in text without a link does nothing (task
    # #752: a cell kept a fragment of an old link on every pass, as the clear over the whole paragraph started before
    # it). Inserted text does not take a link from the old text next to it either.
    clear = _clear_links(o) if (o.text != n.text or o.runs != n.runs) else []
    # A list item in the Doc that is not one in the new version loses its bullet here, then gets the paragraph style
    # (with its indents) of the new version. Without this, a list item paired with an indented paragraph (a quote)
    # never matched: the indents of a list item are not compared, so setting them changed nothing, the paragraphs
    # always differed and the list pass (which removes the bullet) never ran (task #912).
    if o.bullet and not n.bullet:
        clear = [{"deleteParagraphBullets": {"range": {"startIndex": o.start, "endIndex": _para_end(o, seg_end)}}}] + clear
    if [x[1] for x in o.images] != [x[1] for x in n.images] or (o.atomic and o.text != n.text):
        # An image changed (or the paragraph holds an equation, from older imports of "$"): replace the paragraph's content and keep its newline. Deleting the whole paragraph
        # fails when a table follows it (the newline before a table cannot be deleted).
        reqs = _delete_range(o.start, o.end - 1)
        text = n.text[:-1].replace(OBJ, "")
        if text:
            reqs.append({"insertText": {"location": {"index": o.start}, "text": text}})
        reqs += [_image(o.start + off, props) for off, _, props in n.images]
        return clear + reqs + _style_para(o.start, n, list_indents=bool(o.bullet))
    reqs = []
    a, b = o.text[:-1], n.text[:-1]
    for tag, i1, i2, j1, j2 in reversed(difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()):
        x1, x2 = o.start + _u16(a[:i1]), o.start + _u16(a[:i2])
        if tag in ("replace", "insert") and b[j1:j2]:
            reqs.append({"insertText": {"location": {"index": x2}, "text": b[j1:j2]}})
        if tag in ("replace", "delete") and x2 > x1:
            reqs.append({"deleteContentRange": {"range": {"startIndex": x1, "endIndex": x2}}})
    if reqs or o.runs != n.runs or o.style != n.style or (o.bullet and not n.bullet):
        reqs += _style_para(o.start, n, list_indents=bool(o.bullet))
    return clear + reqs


def _para_end(o: Para, seg_end: int) -> int:
    # The segment's last newline is not in a bullet range (as in _rebuild).
    end = min(o.end, seg_end - 1)
    return end if end > o.start else o.end


def _clear_links(o: Para) -> list[dict]:
    """Requests that clear each link of the Doc's paragraph o, on the exact range of the link (see _edit_para)."""
    return [{"updateTextStyle": {"range": {"startIndex": o.start + a, "endIndex": o.start + b}, "textStyle": {},
                                 "fields": "link"}}
            for a, b, style in reversed(o.runs) if b > a and "link" in json.loads(style)]


def _edit_table(o: Table, n: Table, src_doc: dict) -> list[dict]:
    reqs: list[dict] = []
    rows = difflib.SequenceMatcher(None, [Table.row_sig(r) for r in o.rows], [Table.row_sig(r) for r in n.rows],
                                   autojunk=False).get_opcodes()
    if len(o.rows) != len(n.rows):
        # Rows first; the cells of new rows are filled on the next pass, when they exist.
        for tag, i1, i2, j1, j2 in reversed(rows):
            had, want = i2 - i1, j2 - j1
            for r in range(i2 - 1, i1 + want - 1, -1):  # surplus old rows
                reqs.append({"deleteTableRow": {"tableCellLocation": _cell(o, r)}})
            for _ in range(want - had):  # missing rows, after the last kept one
                last = i1 + had - 1
                reqs.append({"insertTableRow": {"tableCellLocation": _cell(o, max(last, 0)), "insertBelow": last >= 0}})
        return reqs
    for orow, nrow in reversed(list(zip(o.rows, n.rows))):
        for ocell, ncell in reversed(list(zip(orow, nrow))):
            reqs += plan(ocell, ncell, src_doc, ocell[-1].end)
    return reqs


def _cell(t: Table, row: int) -> dict:
    return {"tableStartLocation": {"index": t.start}, "rowIndex": row, "columnIndex": 0}


def _insert_blocks(old: list, at: int, new: list, src_doc: dict, seg_end: int) -> list[dict]:
    # New blocks go before old[at] (or at the end). A run with tables is inserted in two passes, whatever the number
    # of tables: first all its paragraphs (without the tables); on the next pass each table is a run of its own between
    # two paragraphs that exist, and all of them are inserted (from the end backwards), then filled on the pass after.
    # Before task #752 the blocks after a table waited for the next pass: a new tab with 60 tables needed more than
    # MAX_PASSES passes.
    tables = [k for k, b in enumerate(new) if isinstance(b, Table)]
    if tables:
        k = tables[0]
        if k > 0:
            new = [b for b in new if not isinstance(b, Table)]
        else:
            t = new[0]
            prev = old[at - 1] if at > 0 else None
            if not isinstance(prev, Para):
                raise SystemExit("cannot place a new table here (no paragraph before it); publish with --replace")
            return [{"insertTable": {"rows": len(t.rows), "columns": t.cols, "location": {"index": prev.end - 1}}}]
    nxt = old[at] if at < len(old) else None
    if isinstance(nxt, Para):
        return _insert_paras(nxt.start, new, src_doc, before=True)
    prev = old[at - 1] if at > 0 else None
    if not isinstance(prev, Para):
        raise SystemExit("cannot place new text here (no paragraph before it); publish with --replace")
    return _insert_paras(prev.end - 1, new, src_doc, before=False)


def _insert_paras(index: int, paras: list[Para], src_doc: dict, before: bool) -> list[dict]:
    # before=True: index is the start of a paragraph; the new ones go in front of it ("A\nB\n").
    # before=False: index is the newline that ends a paragraph; the new ones follow it ("\nA\nB").
    text = "".join(p.text for p in paras).replace(OBJ, "")
    reqs = [{"insertText": {"location": {"index": index}, "text": text if before else "\n" + text[:-1]}}]
    pos = index if before else index + 1
    for p in paras:
        for off, _, props in p.images:
            reqs.append(_image(pos + off, props))
        reqs += _style_para(pos, p)
        pos += _u16(p.text)
    return reqs


def _image(index: int, props: dict) -> dict:
    emb = props["embeddedObject"]
    req = {"location": {"index": index}, "uri": emb["imageProperties"]["contentUri"]}
    if emb.get("size", {}).get("width"):
        req["objectSize"] = {k: emb["size"][k] for k in ("width", "height") if k in emb["size"]}
    return {"insertInlineImage": req}


def _style_para(start: int, n: Para, list_indents: bool = True) -> list[dict]:
    end = start + _u16(n.text)
    reqs: list[dict] = []
    # An indent left out of the request is not cleared: set no indent as 0. A list item's indents belong to its
    # list (the list pass sets them per nesting level): they are not set here, or the two passes undo each other.
    # list_indents=False: the Doc's paragraph is not a list item yet; its indents are cleared (the list pass makes
    # it one), or an old indent would differ from the new list item on every pass.
    keys = [k for k in PARA_KEYS if not (n.bullet and list_indents and k in ("indentFirstLine", "indentStart"))]
    style = {k: {"magnitude": 0, "unit": "PT"} for k in INDENTS if k in keys} | json.loads(n.style)
    reqs.append({"updateParagraphStyle": {"range": {"startIndex": start, "endIndex": end},
                                          "paragraphStyle": style, "fields": ",".join(keys)}})
    # A link is not removed by an update that clears it along with the other fields: clear links on their own first.
    # This clear works only when the range starts in the link (text inserted after a link takes the link); a link
    # inside the range (Docs links file names such as edge/check.py in new text by itself) stays, and the next pass
    # clears it on its own range (_clear_links).
    reqs.append({"updateTextStyle": {"range": {"startIndex": start, "endIndex": end}, "textStyle": {},
                                     "fields": "link"}})
    for a, b, style in n.runs:
        if b > a:
            reqs.append({"updateTextStyle": {"range": {"startIndex": start + a, "endIndex": start + b},
                                             "textStyle": json.loads(style), "fields": ",".join(TEXT_KEYS)}})
    return reqs


# ------------------------------------------------------------------------------------------------ lists
# A list is rebuilt as a whole: its bullets are removed, each item gets one tab per nesting level at its start, and
# createParagraphBullets makes one list over all its items (the tabs set the nesting levels and are removed). Making
# bullets paragraph by paragraph made a separate list for each item: numbering restarted and nesting was lost.
# Docs imported from HTML carry no list types (every level reads GLYPH_TYPE_UNSPECIFIED), so a new Doc and the
# temporary Doc of an update are rebuilt the same way first (normalize_lists, with the types from the Markdown);
# then both sides carry explicit types and the list pass compares them.
PRESET = {True: "NUMBERED_DECIMAL_ALPHA_ROMAN", False: "BULLET_DISC_CIRCLE_SQUARE"}


def list_plan(tgt: dict, src: dict) -> list[dict]:
    """Requests that make the target's lists match the source's; the paragraphs match already (same order). Which
    paragraphs are list items, in which list and at which nesting level, then the indents of the list items and of
    the paragraphs that lose their bullet."""
    tp, sp = _body_paras(tgt), _body_paras(src)
    if len(tp) != len(sp):
        return []
    want = _list_items(src, sp)
    have = _list_items(tgt, tp)
    reqs = _rebuild(tp, want, _body_end(tgt)) if want != have else []
    # The rebuild inserts tabs and createParagraphBullets removes them: the indices are the same after it.
    for i, style in _indent_diffs(tp, sp, want, rebuilt=want != have):
        el = tp[i][0]
        reqs.append({"updateParagraphStyle": {"range": {"startIndex": el["startIndex"], "endIndex": el["endIndex"]},
                                              "paragraphStyle": style, "fields": ",".join(LIST_INDENTS)}})
    return reqs


LIST_INDENTS = ("indentFirstLine", "indentStart")


def _indents(p: dict) -> dict:
    style = p.get("paragraphStyle", {})
    return {k: {"magnitude": style.get(k, {}).get("magnitude", 0) or 0, "unit": "PT"} for k in LIST_INDENTS}


def _indent_diffs(tp: list, sp: list, want: dict, rebuilt: bool = False) -> list[tuple[int, dict]]:
    """(paragraph number, the source's indents) of the target's list items (in want) whose indents differ from the
    source's, and of the target's list items that are not list items in the source (they lose their bullet and keep
    the list's indent). rebuilt: the lists are rebuilt in the same update, so every list item is set."""
    out = []
    for i, ((_, t), (_, s)) in enumerate(zip(tp, sp)):
        if i in want or "bullet" in t:
            if rebuilt or _indents(t) != _indents(s):
                out.append((i, _indents(s)))
    return out


def normalize_lists(api: Api, doc: str, kinds: list[tuple[int, int, bool]]) -> int:
    """Rebuild every list of a Doc imported from HTML with explicit types. kinds: one (list number, nesting level,
    numbered) per list item, in order, from the Markdown. Nothing is changed when the Doc's list items do not match
    the Markdown's one for one."""
    d = api("GET", f"{DOCS}/{doc}", None)
    paras = _body_paras(d)
    # An empty list paragraph is not a Markdown item: Drive adds one after a table inside a list item. It loses its
    # bullet in the rebuild.
    items = [i for i, (_, p) in enumerate(paras) if "bullet" in p and _para_text(p).strip()]
    if len(items) != len(kinds):
        return 0
    want = {i: k for i, k in zip(items, kinds)}
    reqs = _rebuild(paras, want, _body_end(d))
    if reqs:
        api("POST", f"{DOCS}/{doc}:batchUpdate", {"requests": reqs})
    return len(reqs)


def _para_text(p: dict) -> str:
    return "".join(e.get("textRun", {}).get("content", "") for e in p.get("elements", []))


def _body_paras(doc: dict) -> list[tuple[dict, dict]]:
    return [(el, el["paragraph"]) for el in doc["body"]["content"] if "paragraph" in el]


def _list_items(doc: dict, paras: list[tuple[dict, dict]]) -> dict[int, tuple[int, int, bool]]:
    """Paragraph number -> (list group, nesting level, numbered) for the list items. A list group is a run of items of
    one list; the type is that of the list's top level, as createParagraphBullets gives one preset to a whole list."""
    out: dict[int, tuple[int, int, bool]] = {}
    group, groups, numbered, prev = -1, 0, False, None
    seen: dict[str, tuple[int, bool]] = {}  # list id -> (its group, the group's type)
    last: dict[str, int] = {}  # list id -> its last item so far
    for i, (_, p) in enumerate(paras):
        b = p.get("bullet")
        if not b:
            prev = None
            continue
        # Drive's import makes each run of nested items a list of its own: a new list continues the group when its
        # first item is nested, and the parent list continues it after the run; only another top-level list starts a
        # new group. A list seen before continues its group also after paragraphs that are not list items (the text
        # of a numbered item after its nested bullets). A new list after such a paragraph is a new group: a list
        # split there differs from one list, so the list pass joins it.
        # A table between two items of one list ends the group: createParagraphBullets cannot span a table, so
        # _rebuild makes two Doc lists there, and the source must want two groups too.
        lid = b["listId"]
        if lid in seen and not _no_table_between(paras, last[lid], i):
            group, groups, numbered = groups, groups + 1, seen[lid][1]
            seen[lid] = (group, numbered)
            prev = lid
        elif lid != prev:
            if lid in seen:
                group, numbered = seen[lid]
            elif prev is None or b.get("nestingLevel", 0) == 0:
                group, groups = groups, groups + 1
                levels = doc.get("lists", {}).get(lid, {}).get("listProperties", {}).get("nestingLevels", [{}])
                top = levels[0] if levels else {}
                numbered = top.get("glyphType", "GLYPH_TYPE_UNSPECIFIED") not in ("GLYPH_TYPE_UNSPECIFIED", "NONE")
            seen.setdefault(lid, (group, numbered))
            prev = lid
        last[lid] = i
        out[i] = (group, b.get("nestingLevel", 0), numbered)  # the group's type: one preset per rebuilt list
    return out


def _rebuild(paras: list[tuple[dict, dict]], want: dict[int, tuple[int, int, bool]], body_end: int) -> list[dict]:
    """Requests that make exactly the paragraphs in want list items, list by list, back to front."""
    blocks: list[list[int]] = []
    for i in sorted(want):
        if blocks and want[blocks[-1][-1]][0] == want[i][0] and _no_table_between(paras, blocks[-1][-1], i):
            blocks[-1].append(i)
        else:
            blocks.append([i])
    ops: list[tuple[int, list[dict]]] = []  # (start index, requests): applied from the end of the Doc backwards
    for blk in blocks:
        s = paras[blk[0]][0]["startIndex"]
        e = min(paras[blk[-1]][0]["endIndex"], body_end - 1)
        # Paragraphs inside the block that are not list items (the text of an item after its nested list): one
        # createParagraphBullets over the whole block keeps one list, so the numbering goes on after them (a list
        # made per run of items restarts at 1). They lose the bullet again and get back their indents.
        gaps = [k for k in range(blk[0], blk[-1] + 1) if k not in want]
        # Without its bullets an item keeps the list's indent, which createParagraphBullets would count as more
        # nesting levels on top of the tabs: clear the indent first.
        reqs = [{"deleteParagraphBullets": {"range": {"startIndex": s, "endIndex": e}}},
                {"updateParagraphStyle": {"range": {"startIndex": s, "endIndex": e},
                                          "paragraphStyle": {"indentStart": {"magnitude": 0, "unit": "PT"},
                                                             "indentFirstLine": {"magnitude": 0, "unit": "PT"}},
                                          "fields": "indentStart,indentFirstLine"}}]
        tabs = 0
        for i in reversed(blk):
            level = want[i][1]
            if level:
                reqs.append({"insertText": {"location": {"index": paras[i][0]["startIndex"]}, "text": "\t" * level}})
                tabs += level
        reqs.append({"createParagraphBullets": {"range": {"startIndex": s, "endIndex": e + tabs},
                                                "bulletPreset": PRESET[want[blk[0]][2]]}})
        for k in reversed(gaps):
            gap = {"startIndex": paras[k][0]["startIndex"], "endIndex": paras[k][0]["endIndex"]}
            reqs += [{"deleteParagraphBullets": {"range": gap}},
                     {"updateParagraphStyle": {"range": gap, "paragraphStyle": _indents(paras[k][1]),
                                               "fields": ",".join(LIST_INDENTS)}}]
        ops.append((s, reqs))
    for i, (el, p) in enumerate(paras):  # paragraphs that are list items now but should not be
        if "bullet" in p and i not in want:
            ops.append((el["startIndex"], [{"deleteParagraphBullets": {"range": {
                "startIndex": el["startIndex"], "endIndex": min(el["endIndex"], body_end - 1)}}}]))
    reqs: list[dict] = []
    for _, r in sorted(ops, key=lambda x: -x[0]):
        reqs += r
    return reqs


def _no_table_between(paras: list[tuple[dict, dict]], a: int, b: int) -> bool:
    # A table between two paragraphs leaves a gap in their indices; createParagraphBullets must not span a table.
    return all(paras[k][0].get("endIndex") == paras[k + 1][0].get("startIndex") for k in range(a, b))


def _delete_blocks(old: list, dels: list, seg_end: int) -> list[dict]:
    s, e = dels[0].start, dels[-1].end
    if e >= seg_end:
        # The segment's last newline cannot be deleted: take the newline before the range instead.
        return _delete_range(s - 1, e - 1)
    return _delete_range(s, e)


def _delete_range(s: int, e: int) -> list[dict]:
    return [{"deleteContentRange": {"range": {"startIndex": s, "endIndex": e}}}] if e > s else []


def _body_end(doc: dict) -> int:
    return doc["body"]["content"][-1]["endIndex"]


def _blocks(doc: dict, images: dict[str, str]) -> list:
    return [b for b in (_block(el, doc, images) for el in doc["body"]["content"]) if b is not None]


def _block(el: dict, doc: dict, images: dict[str, str]):
    if "paragraph" in el:
        return _para(el, doc, images)
    if "table" in el:
        rows = [[[_para(c, doc, images) for c in cell["content"] if "paragraph" in c]
                 for cell in row["tableCells"]] for row in el["table"]["tableRows"]]
        return Table(el["startIndex"], el["endIndex"], rows)
    return None  # section breaks and tables of contents are left alone


def _para(el: dict, doc: dict, images: dict[str, str]) -> Para:
    p = el["paragraph"]
    text, runs, imgs, atomic = "", [], [], False
    named = _named_text_style(doc, p.get("paragraphStyle", {}).get("namedStyleType"))
    for e in p.get("elements", []):
        if "textRun" in e:
            t = e["textRun"]["content"]
            ts = {k: v for k, v in e["textRun"].get("textStyle", {}).items() if named.get(k) != v}
            runs.append((_u16(text), _u16(text) + _u16(t), _style(ts, TEXT_KEYS)))
            text += t
        elif "inlineObjectElement" in e:
            props = doc.get("inlineObjects", {})[e["inlineObjectElement"]["inlineObjectId"]]["inlineObjectProperties"]
            imgs.append((_u16(text), _image_hash(props, images), props))
            text += OBJ
        else:  # page breaks, footnote refs, auto text: one index each; an equation spans its content
            text += OBJ * max(1, e.get("endIndex", 0) - e.get("startIndex", 0))
            atomic = atomic or "equation" in e
    bullet = None
    if "bullet" in p:
        level = p["bullet"].get("nestingLevel", 0)
        lst = doc.get("lists", {}).get(p["bullet"]["listId"], {})
        glyph = lst.get("listProperties", {}).get("nestingLevels", [{}] * (level + 1))[level]
        bullet = (level, bool(glyph.get("glyphType")) and glyph.get("glyphType") != "GLYPH_TYPE_UNSPECIFIED")
    style = p.get("paragraphStyle", {})
    if "bullet" in p:  # a list item's indents come from its list and nesting level (see _style_para)
        style = {k: v for k, v in style.items() if k not in ("indentFirstLine", "indentStart")}
    return Para(el["startIndex"], el["endIndex"], text, _merge(_breaks_unstyled(runs, text)),
                _style(style, PARA_KEYS), bullet, imgs, atomic)


def _named_text_style(doc: dict, name: str | None) -> dict:
    # The text style of a named paragraph style (HEADING_3: bold, 14 pt). A run that sets the same value shows the
    # same; the Docs API drops such a value when it is set on a run (inline code in a heading), so the sync compares
    # runs without them and does not set them again on every pass.
    for st in doc.get("namedStyles", {}).get("styles", []):
        if st.get("namedStyleType") == name:
            return st.get("textStyle", {})
    return {}


def _breaks_unstyled(runs: list[tuple[int, int, str]], text: str) -> list[tuple[int, int, str]]:
    # A run of only line breaks (\v) shows nothing, and the Docs API does not keep a style set on it alone (Drive's
    # HTML import gives one, e.g. after a table in a list item): it takes the style of the run after it (or before),
    # so the sync does not try to set that style again on every pass.
    units = text.encode("utf-16-le")
    blank = [units[2 * a:2 * b].decode("utf-16-le").strip("\v") == "" and b > a for a, b, _ in runs]
    out = list(runs)
    for i, (a, b, _) in enumerate(runs):
        if blank[i]:
            near = [j for j in range(i + 1, len(runs)) if not blank[j]] or [j for j in range(i - 1, -1, -1) if not blank[j]]
            if near:
                out[i] = (a, b, runs[near[0]][2])
    return out


def _merge(runs: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    out: list[tuple[int, int, str]] = []  # offsets in UTF-16 code units, as the Docs API counts
    for a, b, s in runs:
        if out and out[-1][2] == s and out[-1][1] == a:
            out[-1] = (out[-1][0], b, s)
        else:
            out.append((a, b, s))
    return out


def _style(style: dict, keys: tuple[str, ...]) -> str:
    out = {k: style[k] for k in keys if k in style}
    for k in INDENTS:  # a zero indent reads as {"unit": "PT"} or not at all, depending on how it was set
        if k in out and not out[k].get("magnitude"):
            del out[k]
    if out.get("baselineOffset") == "NONE":
        del out["baselineOffset"]
    font = out.get("weightedFontFamily", {}).get("fontFamily", "")
    if font.islower():  # older imports wrote "courier new"; the API keeps it when asked for "Courier New"
        out["weightedFontFamily"] = out["weightedFontFamily"] | {"fontFamily": font.title()}
    if out.get("weightedFontFamily") == {"fontFamily": "Arial", "weight": 400}:  # the default font, set or not
        del out["weightedFontFamily"]
    if _in_doc_link(out.get("link")):  # a link within the Doc (or its marker from the import): link_sections sets
        del out["link"]                 # it after the sync, as heading ids are the Doc's own
    return json.dumps(out, sort_keys=True)


def _image_hash(props: dict, cache: dict[str, str]) -> ImageKey:
    emb = props.get("embeddedObject", {})
    uri = emb.get("imageProperties", {}).get("contentUri", "")
    if uri and uri not in cache:
        with urllib.request.urlopen(uri, timeout=60) as r:
            data = r.read()
        cache[uri] = _picture_id(data, cache)
    size = emb.get("size", {})
    return ImageKey(cache.get(uri, ""), *(size.get(k, {}).get("magnitude", 0) for k in ("width", "height")))


SIZE_TOL_PT, SIZE_TOL_REL = 2.0, 0.01  # two sizes of an image are the same when each side differs by at most this


@dataclass(frozen=True, eq=False)
class ImageKey:
    """The picture and size of an inline image. Google can store a size a little different from the size asked for
    (467 pt for 468 pt), so two sizes are the same when each side differs by at most SIZE_TOL_PT or SIZE_TOL_REL of
    the side, the larger of the two. The hash uses only the picture, so keys that are equal have the same hash."""
    pid: str
    width: float
    height: float

    def __eq__(self, other) -> bool:
        if not isinstance(other, ImageKey):
            return NotImplemented
        return self.pid == other.pid and all(abs(a - b) <= max(SIZE_TOL_PT, SIZE_TOL_REL * max(a, b))
                                             for a, b in ((self.width, other.width), (self.height, other.height)))

    def __hash__(self) -> int:
        return hash(self.pid)


THUMB = 32  # side of the grey thumbnail two copies of a picture are compared on
SAME_PICTURE = 2.0  # largest mean difference (0-255) of two thumbnails of the same picture


def _picture_id(data: bytes, cache: dict) -> str:
    """An id for the picture, the same for its copies. Google re-encodes an image that insertInlineImage adds
    (lossy for JPEG), so neither the file nor the decoded pixels of the copy equal the source. Two images with the
    same size whose grey thumbnails differ by at most SAME_PICTURE on average are the same picture: the first one
    seen in this sync gives its id to the others."""
    try:
        with Image.open(io.BytesIO(data)) as im:
            size = im.size
            thumb = im.convert("L").resize((THUMB, THUMB), Image.Resampling.BOX).tobytes()
    except OSError:
        return hashlib.sha1(data).hexdigest()[:16]
    seen = cache.setdefault("\0thumbs", [])
    for other_size, other, pid in seen:
        if other_size == size and sum(abs(x - y) for x, y in zip(thumb, other)) / len(thumb) <= SAME_PICTURE:
            return pid
    pid = hashlib.sha1(thumb + repr(size).encode()).hexdigest()[:16]
    seen.append((size, thumb, pid))
    return pid


def _u16(text: str) -> int:
    # The Docs API counts indices in UTF-16 code units: a character outside the BMP (an emoji) takes two.
    return len(text.encode("utf-16-le")) // 2
