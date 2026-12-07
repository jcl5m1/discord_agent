"""Claude token use per agent session, from the Claude Code transcripts on this machine (#576).

Each assistant message in ~/.claude/projects/<project>/<session>.jsonl carries message.usage.
A model call reads the whole context again: input + cache reads + cache writes is its context
size. "cache hit" is cache reads / (reads + writes). A "rewrite" is a call that wrote the context
again (it read less than half of the previous call's context of 20k tokens or more) after a pause of
5 min or more: the prompt cache had expired (#577). A subagent's calls are in <session>/subagents/agent-*.jsonl and count for that session's
"subagents" row. `wl usage [--hours 24]` and the dashboard's "Usage (24 h)" panel show this.
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

ROOT = Path.home() / ".claude" / "projects"


def _when(stamp: str) -> float:
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return 0.0


def collect(hours: float = 24, names: dict[str, str] | None = None, root: Path | None = None,
            now: float | None = None) -> list[dict]:
    """One row per session (and one per session's subagents) with calls in the last `hours`:
    {"agent", "session", "kind" ("main"/"subagents"), "calls", "context" (sum), "cache_read",
    "cache_write", "output", "rewrites", "rewrite_tokens"}, the biggest context sum first. names maps a session id to its agent name."""
    root = ROOT if root is None else root
    now = time.time() if now is None else now
    since = now - hours * 3600
    names = names or {}
    rows: dict[tuple[str, str], dict] = {}
    files = [(f, f.stem, "main") for f in root.glob("*/*.jsonl")]
    files += [(f, f.parent.parent.name, "subagents") for f in root.glob("*/*/subagents/*.jsonl")]
    for path, session, kind in files:
        try:
            if path.stat().st_mtime < since:
                continue
            lines = path.open("rb")
        except OSError:
            continue
        seen: set[str] = set()
        prev: tuple[float, int] | None = None  # the previous call's time and context
        with lines:
            for line in lines:
                if b'"usage"' not in line or b'"assistant"' not in line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                msg = entry.get("message") or {}
                usage = msg.get("usage")
                if entry.get("type") != "assistant" or not isinstance(usage, dict):
                    continue
                if (mid := msg.get("id")) in seen:  # one call is written as one entry per content block
                    continue
                seen.add(mid)
                when = _when(entry.get("timestamp", ""))
                read = int(usage.get("cache_read_input_tokens") or 0)
                write = int(usage.get("cache_creation_input_tokens") or 0)
                context = int(usage.get("input_tokens") or 0) + read + write
                last, prev = prev, (when, context)
                if when < since:
                    continue
                key = (session, kind)
                row = rows.get(key)
                if row is None:
                    agent = names.get(session) or f"{path.parts[-2] if kind == 'main' else path.parts[-4]}"
                    row = rows[key] = {"agent": agent, "session": session, "kind": kind, "calls": 0,
                                       "context": 0, "cache_read": 0, "cache_write": 0, "output": 0,
                                       "rewrites": 0, "rewrite_tokens": 0}
                row["calls"] += 1
                row["context"] += context
                row["cache_read"] += read
                row["cache_write"] += write
                if is_rewrite(last, when, read):
                    row["rewrites"] += 1
                    row["rewrite_tokens"] += write
                row["output"] += int(usage.get("output_tokens") or 0)
    return sorted(rows.values(), key=lambda r: -r["context"])


REWRITE_GAP_S = 300  # the 5-minute cache TTL
REWRITE_MIN = 20_000


def is_rewrite(prev: tuple[float, int] | None, when: float, read: int) -> bool:
    """A call after a pause that read less than half of the previous call's context (prev: its time
    and context): its cache had expired, so it wrote the context again."""
    return (prev is not None and prev[1] >= REWRITE_MIN and when - prev[0] >= REWRITE_GAP_S
            and read < prev[1] / 2)


def hit_rate(read: int, write: int) -> float:
    """Cache reads / (reads + writes), in percent."""
    return 100 * read / (read + write) if read + write else 0.0


def _short_project(name: str) -> str:
    """A Claude project folder ("-home-u-github-x") as its last part, for sessions with no agent name."""
    return "(" + name.rstrip("-").split("-")[-1] + ")" if name.startswith("-") else name


def _k(n: float) -> str:
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.0f}k"


def report(rows: list[dict], hours: float = 24, top: int = 25) -> str:
    """The rows as text for `wl usage`."""
    if not rows:
        return f"(no Claude model calls in the last {hours:g} h on this machine)"
    total = sum(r["context"] for r in rows) or 1
    main = sum(r["context"] for r in rows if r["kind"] == "main")
    read, write = sum(r["cache_read"] for r in rows), sum(r.get("cache_write", 0) for r in rows)
    rewrites = sum(r.get("rewrites", 0) for r in rows)
    lines = [f"Claude token use, last {hours:g} h, this machine: {sum(r['calls'] for r in rows)} calls, "
             f"{_k(total)} context tokens read ({100 * main / total:.0f}% by main sessions)",
             f"cache hit {hit_rate(read, write):.1f}% ({_k(read)} read, {_k(write)} written); "
             f"{rewrites} rewrites after a pause of 5 min or more "
             f"({_k(sum(r.get('rewrite_tokens', 0) for r in rows))} written)",
             f"{'agent':<34} {'kind':<9} {'calls':>5} {'avg ctx':>8} {'ctx sum':>8} {'cache rd':>8} {'hit':>5} "
             f"{'rewr':>4} {'output':>7} {'share':>5}"]
    for r in rows[:top]:
        agent = r["agent"] if not r["agent"].startswith("-") else _short_project(r["agent"]) + " " + r["session"][:8]
        lines.append(f"{agent[:34]:<34} {r['kind']:<9} {r['calls']:>5} {_k(r['context'] / max(1, r['calls'])):>8} "
                     f"{_k(r['context']):>8} {_k(r['cache_read']):>8} "
                     f"{hit_rate(r['cache_read'], r.get('cache_write', 0)):>4.0f}% {r.get('rewrites', 0):>4} "
                     f"{_k(r['output']):>7} {100 * r['context'] / total:>4.0f}%")
    if len(rows) > top:
        lines.append(f"(+{len(rows) - top} smaller sessions)")
    return "\n".join(lines)


def summary(rows: list[dict], top: int = 8) -> list[dict]:
    """Per agent (main and subagents together), for the dashboard: the biggest first."""
    agents: dict[str, dict] = {}
    for r in rows:
        name = r["agent"] if not r["agent"].startswith("-") else _short_project(r["agent"])
        a = agents.setdefault(name, {"agent": name, "calls": 0, "context": 0, "main_calls": 0, "main_context": 0,
                                     "output": 0})
        a["calls"] += r["calls"]
        a["context"] += r["context"]
        a["output"] += r["output"]
        if r["kind"] == "main":
            a["main_calls"] += r["calls"]
            a["main_context"] += r["context"]
    return sorted(agents.values(), key=lambda a: -a["context"])[:top]


_cache: dict = {"at": 0.0, "rows": [], "busy": False}
CACHE_S = 600  # the dashboard's numbers are at most this old


def cached_summary(names, now: float | None = None) -> list[dict]:
    """summary() of the last 24 h, recomputed in a thread at most every CACHE_S seconds (reading the
    transcripts takes about a second); names() gives the session-to-agent map. The first call
    returns [] while the thread runs."""
    import threading

    now = time.time() if now is None else now
    if now - _cache["at"] >= CACHE_S and not _cache["busy"]:
        _cache["busy"] = True

        def refresh() -> None:
            try:
                _cache["rows"] = summary(collect(24, names()))
            except Exception:  # noqa: BLE001 - the panel just stays empty
                pass
            finally:
                _cache["at"], _cache["busy"] = time.time(), False

        threading.Thread(target=refresh, name="tokenuse", daemon=True).start()
    return _cache["rows"]
