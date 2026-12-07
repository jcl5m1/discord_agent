"""Read-only topic feed for a trusted outside computer (`wl feed-key`, GET /api/feed).

A feed key gives read access to one topic and its subtopics: its work items and the
agents that work in it. Nothing else (no mail, messages, notes, leases, other topics)
and no writes. Only the SHA-256 of a key is stored (config.FEED_KEYS_FILE); `wl feed-key
add` prints the key once.

    wl feed-key add NAME --topic placeframe
    wl feed-key list
    wl feed-key revoke NAME
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path

from . import config
from .worklog import PERSON_RE, TOPIC_DEPTH, Worklog, fmt_time, norm_topic, topic_keys, topic_leaf
from .worklog_dashboard import todo

KEY_PREFIX = "wlf_"
NAME_RE = re.compile(r"[A-Za-z0-9][\w.-]{0,63}")
# Finished work items stay in the feed this long (?days= changes it, at most FINISHED_MAX_DAYS).
FINISHED_DAYS = 7
FINISHED_MAX_DAYS = 90


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def load_keys(path: Path | None = None) -> dict[str, dict]:
    path = path or config.FEED_KEYS_FILE
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(keys: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(keys, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def add_key(name: str, topic: str, by: str = "", path: Path | None = None,
            now: float | None = None) -> str:
    """Make a key for `topic`; returns the key (shown once). A revoked name may be used again."""
    path = path or config.FEED_KEYS_FILE
    if not NAME_RE.fullmatch(name or ""):
        raise ValueError("a key name is 1-64 letters, digits, '.', '_' or '-'")
    scope = norm_topic(topic_leaf(topic))
    if not scope:
        raise ValueError("a topic is required: --topic NAME")
    keys = load_keys(path)
    if name in keys and not keys[name].get("revoked"):
        raise ValueError(f"feed key {name!r} exists; revoke it first")
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    keys[name] = {"hash": _hash(key), "topic": scope, "by": by,
                  "created": time.time() if now is None else now}
    _save(keys, path)
    return key


def revoke_key(name: str, by: str = "", path: Path | None = None, now: float | None = None) -> bool:
    path = path or config.FEED_KEYS_FILE
    keys = load_keys(path)
    if name not in keys or keys[name].get("revoked"):
        return False
    keys[name]["revoked"] = time.time() if now is None else now
    keys[name]["revoked_by"] = by
    _save(keys, path)
    return True


def lookup(key: str, path: Path | None = None) -> tuple[str, dict] | None:
    """The (name, record) of a valid, unrevoked key, else None. Compares every stored hash
    in constant time, so the time does not show which or how much of a hash matched."""
    digest = _hash(key or "")
    found = None
    for name, rec in load_keys(path).items():
        if isinstance(rec, dict) and secrets.compare_digest(digest, str(rec.get("hash", ""))) \
                and not rec.get("revoked") and found is None:
            found = (name, rec)
    return found


def command(ev: dict, path: Path | None = None) -> tuple[bool, str]:
    """Run `wl feed-key` (the event run_command returns; this machine only, no worklog event)."""
    action = ev.get("action")
    try:
        if action == "add":
            key = add_key(ev["name"], ev["topic"], ev.get("by", ""), path)
            base = public_url()
            return True, (f"feed key {ev['name']!r} for topic {norm_topic(topic_leaf(ev['topic']))} "
                          f"(and its subtopics). Copy it now; it is not shown again:\n{key}\n"
                          f"Use: curl -H 'Authorization: Bearer {key}' {base}/api/feed")
        if action == "revoke":
            if revoke_key(ev["name"], ev.get("by", ""), path):
                return True, f"feed key {ev['name']!r} revoked"
            return False, f"no active feed key {ev['name']!r}"
    except ValueError as e:
        return False, str(e)
    rows = []
    for name, rec in sorted(load_keys(path).items()):
        state = f"revoked {fmt_time(rec['revoked'])}" if rec.get("revoked") else "active"
        rows.append(f"  {name:<24} topic {rec.get('topic', ''):<20} {state:<22} "
                    f"made {fmt_time(rec.get('created', 0))} by {rec.get('by') or '?'}")
    return True, "Feed keys (this machine):\n" + ("\n".join(rows) or "  (none)")


def public_url() -> str:
    """Where the feed port is reached from outside, if known (FEED_PUBLIC_URL), else locally."""
    return os.environ.get("FEED_PUBLIC_URL", "").rstrip("/") or f"http://{config.FEED_HOST}:{config.FEED_PORT}"


# ---------------------------------------------------------------- the feed
def in_scope(state: Worklog, topic: str, scope: str) -> bool:
    """`topic` is `scope`, extends it ("placeframe-insta360"), or is below it (`wl topic-parent`)."""
    key = norm_topic(topic_leaf(topic))
    seen = 0
    while key and seen <= TOPIC_DEPTH:
        if key == scope or key.startswith(scope + "-"):
            return True
        key = state.topic_parents.get(key, "")
        seen += 1
    return False


def build(state: Worklog, scope: str, now: float | None = None, days: float = FINISHED_DAYS,
          machine: str = "") -> dict:
    """The feed for one topic. Only these fields leave the machine; add a field here with care."""
    now = time.time() if now is None else now
    blocked = {item["num"]: item for group in todo(state) for item in group["items"]}
    items = []
    for t in sorted(state.tasks.values(), key=lambda t: (t.prio, t.num)):
        if not in_scope(state, t.topic, scope):
            continue
        if t.status in ("done", "dropped") and now - t.updated > days * 86400:
            continue
        need = blocked.get(t.num)
        items.append({
            "id": t.num,
            "title": t.title,
            "topic": t.topic,
            "topic_path": state.topic_path(t.topic),
            "state": t.status,
            "prio": t.prio,
            "owner": t.owner or None,
            "status_text": (t.progress if t.status == "claimed" else t.result) or "",
            "last_checkin": t.checkin_at if t.status == "claimed" else None,
            "lapsed": t.lapsed(now),
            "created": t.created,
            "updated": t.updated,
            "waiting_on": state.waiting_on(t),
            "blocked_on_user": ({"action": need["action"], "reason": need["reason"],
                                 "answered": bool(need["answered"])} if need else None),
        })
    claims: dict[str, list[int]] = {}
    for t in state.tasks.values():
        if t.status == "claimed" and t.owner:
            claims.setdefault(t.owner, []).append(t.num)
    in_topic = {i["id"] for i in items}
    aliases = config.WORKLOG_TOPIC_ALIASES
    agents = []
    for w in sorted(state.workers.values(), key=lambda w: w.name):
        if PERSON_RE.match(w.name):
            continue
        mine = sorted(n for n in claims.get(w.name, []) if n in in_topic)
        works_here = any(in_scope(state, k, scope) for k in topic_keys(w, aliases))
        if not mine and (not works_here or state.is_gone(w.name, now)):
            continue
        stale = state.is_stale(w.name, now)
        agents.append({
            "name": w.name,
            "machine": w.machine,
            "state": "stale" if stale else "active" if claims.get(w.name) else "idle",
            # Claims in this topic only: work in other topics is not shown.
            "claims": mine,
            "last_seen": w.seen,
        })
    return {"topic": scope, "generated_at": now, "machine": machine,
            "subtopics": state.subtopics(scope), "finished_days": days,
            "items": items, "agents": agents}


def etag(feed: dict) -> str:
    """Changes only when the feed's content changes (not its generated_at)."""
    body = json.dumps({k: v for k, v in feed.items() if k != "generated_at"}, sort_keys=True)
    return '"' + hashlib.sha256(body.encode()).hexdigest()[:32] + '"'


def main(argv: list[str] | None = None) -> int:
    """`python -m harness.feed add NAME --topic T | list | revoke NAME`: as `wl feed-key`, for when
    the harness bot is down (`wl` needs it)."""
    import argparse
    import getpass
    p = argparse.ArgumentParser(prog="python -m harness.feed")
    p.add_argument("action", choices=("add", "list", "revoke"))
    p.add_argument("name", nargs="?", default="")
    p.add_argument("--topic", default="")
    a = p.parse_args(argv)
    if a.action != "list" and not a.name:
        p.error("NAME required")
    ok, text = command({"action": a.action, "name": a.name, "topic": a.topic, "by": f"human:{getpass.getuser()}"})
    print(text)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
