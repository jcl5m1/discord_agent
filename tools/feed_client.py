#!/usr/bin/env python3
"""Example client for the worklog topic feed (GET /api/feed). Stdlib only: copy this one
file to the outside computer and run it from cron or a systemd timer.

    export FEED_URL=https://<machine>.<tailnet>.ts.net:8443/api/feed
    export FEED_KEY=wlf_...            # from `wl feed-key add NAME --topic placeframe`
    python3 feed_client.py --html /var/www/html/worklog.html --json /var/www/html/worklog.json

It sends If-None-Match with the last ETag (kept next to the output), so a poll with no
change costs one small 304 response; the files are then left as they are.
Exit status: 0 (written or unchanged), 1 (error).
"""

from __future__ import annotations

import argparse
import html
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

STATE_ORDER = {"blocked": 0, "claimed": 1, "open": 2, "done": 3, "dropped": 4}


def fetch(url: str, key: str, etag: str = "", timeout: float = 30) -> tuple[int, str, dict | None]:
    """(status, etag, feed or None on 304)."""
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}", "Accept": "application/json",
                                               **({"If-None-Match": etag} if etag else {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.headers.get("ETag", ""), json.load(resp)
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return 304, etag, None
        raise


def _when(t: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else ""


def render(feed: dict) -> str:
    """A plain, self-contained HTML page (no scripts) of the feed."""
    e = html.escape
    rows = []
    for item in sorted(feed["items"], key=lambda i: (STATE_ORDER.get(i["state"], 9), i["prio"], i["id"])):
        need = item.get("blocked_on_user")
        text = f"<b>Needs the user:</b> {e(need['action'])}" if need else e(item.get("status_text") or "")
        rows.append(f"<tr class='{e(item['state'])}'><td>#{item['id']}</td><td>{e(item['state'])}</td>"
                    f"<td>{e(item['title'])}</td><td>{e(item.get('topic_path') or '')}</td>"
                    f"<td>{e(item.get('owner') or '')}</td><td>{text}</td><td>{_when(item['updated'])}</td></tr>")
    agents = [f"<tr class='{e(a['state'])}'><td>{e(a['name'])}</td><td>{e(a.get('machine') or '')}</td>"
              f"<td>{e(a['state'])}</td><td>{', '.join(f'#{n}' for n in a['claims'])}</td>"
              f"<td>{_when(a['last_seen'])}</td></tr>" for a in feed["agents"]]
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta http-equiv="refresh" content="60">
<title>Worklog: {e(feed['topic'])}</title>
<style>body{{font:14px system-ui,sans-serif;margin:1em}}table{{border-collapse:collapse;width:100%}}
td,th{{border-bottom:1px solid #ddd;padding:4px;text-align:left;vertical-align:top}}
.blocked td{{background:#fff3e0}}.claimed td{{background:#e8f5e9}}.done td,.dropped td{{color:#888}}
.stale td{{color:#a00}}</style></head><body>
<h1>Worklog: {e(feed['topic'])}</h1>
<p>Updated {_when(feed['generated_at'])} from {e(feed.get('machine') or '')}.
Subtopics: {e(', '.join(feed.get('subtopics') or []) or 'none')}.</p>
<h2>Agents</h2><table><tr><th>Agent</th><th>Machine</th><th>State</th><th>Claims</th><th>Last seen</th></tr>
{''.join(agents) or '<tr><td colspan=5>none</td></tr>'}</table>
<h2>Work items</h2><table><tr><th>#</th><th>State</th><th>Title</th><th>Topic</th><th>Owner</th>
<th>Status</th><th>Updated</th></tr>
{''.join(rows) or '<tr><td colspan=7>none</td></tr>'}</table></body></html>
"""


def _write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--url", default=os.environ.get("FEED_URL", ""), help="the /api/feed URL (or FEED_URL)")
    p.add_argument("--key-file", help="a file with the key (else FEED_KEY)")
    p.add_argument("--html", type=Path, help="write the HTML page here")
    p.add_argument("--json", type=Path, help="write the feed JSON here")
    a = p.parse_args(argv)
    key = (Path(a.key_file).read_text().strip() if a.key_file else os.environ.get("FEED_KEY", "")).strip()
    if not a.url or not key:
        p.error("a URL (--url or FEED_URL) and a key (--key-file or FEED_KEY) are required")
    out = a.html or a.json
    etag_file = out.with_name(out.name + ".etag") if out else None
    etag = etag_file.read_text().strip() if etag_file and etag_file.exists() else ""
    try:
        status, tag, feed = fetch(a.url, key, etag)
    except (urllib.error.URLError, OSError, ValueError) as e:
        print(f"feed_client: {e}", file=sys.stderr)
        return 1
    if feed is None:
        return 0  # 304: nothing changed
    if a.json:
        _write(a.json, json.dumps(feed, indent=1))
    if a.html:
        _write(a.html, render(feed))
    if not out:
        json.dump(feed, sys.stdout, indent=1)
        print()
    elif tag:
        _write(etag_file, tag)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
