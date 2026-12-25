"""Provider usage sampling: periodic quota snapshots and limit estimates.

A background loop in the bot asks each provider in use for its quota report
(AgentProvider.usage()) every config.USAGE_SAMPLE_EVERY seconds. The parsed
window percentages ("Current session: 42% used · resets …") go to
data/usage_samples.jsonl, and worklog_service serves the summaries to the
dashboard. From the last 24 hours of samples, estimate() extrapolates when a
window reaches 100%.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime

from . import config, limits

log = logging.getLogger("discord_agent.usage")

PATH = config.DATA_DIR / "usage_samples.jsonl"
KEEP = 7 * 86400  # samples older than this are dropped on the next write
WINDOW = 24 * 3600  # the estimate uses samples this recent
RAW_MAX = 2000  # raw report kept per sample, for unparsed output
# While the disks stall, a sample waits (`claude -p /usage` reads up to 1.3 GB, #2112), but at most this long.
STALL_MAX_WAIT = 3600


def wait_for_stall(stalled: bool, waiting_since: float | None, now: float) -> bool:
    """True if the sample should wait: the disks stall, and it has waited less than STALL_MAX_WAIT."""
    return stalled and (waiting_since is None or now - waiting_since < STALL_MAX_WAIT)

# A quota line, as the CLIs report it:
# "Current week (all models): 87% used · resets Dec 3, 3pm (America/Los_Angeles)"
# "5-hour window: 12.3% used, resets 2026-12-01T15:00:00Z"
_LINE = re.compile(
    r"^\s*(?P<label>[^:\n]+?):\s*(?P<pct>\d+(?:\.\d+)?)\s*%\s*used"
    r"(?:\s*[·,]\s*resets?\s+(?P<reset>[^\n]+?))?\s*$",
    re.IGNORECASE,
)
# Claude names a date and a clock time: "Dec 3, 3pm" or "Dec 3, 3:30pm", with
# the zone in parentheses.
_CLAUDE_RESET = re.compile(
    r"([A-Z][a-z]{2})\s+(\d{1,2}),\s*(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?(?:\s*\(([^)]+)\))?",
    re.IGNORECASE,
)
_MONTHS = {m.lower(): i for i, m in enumerate(
    ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1)}


def _reset_at(text: str | None, now: float | None = None) -> float | None:
    """The reset time a quota line names, as a unix time (None if unreadable)."""
    if not text:
        return None
    text = text.strip()
    try:  # kimi: 2026-12-02T15:00:00Z
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        pass
    m = _CLAUDE_RESET.search(text)
    if m and m.group(1).lower() in _MONTHS:
        zone = None
        if m.group(6):
            try:
                from zoneinfo import ZoneInfo
                zone = ZoneInfo(m.group(6))
            except Exception:  # no tzdata (e.g. Windows), or a zone name it lacks
                zone = None
        base = datetime.fromtimestamp(now or time.time(), tz=zone)
        hour = int(m.group(3)) % 12 + (12 if m.group(5).lower() == "p" else 0)
        try:
            at = base.replace(month=_MONTHS[m.group(1).lower()], day=int(m.group(2)),
                              hour=hour, minute=int(m.group(4) or 0), second=0, microsecond=0)
        except ValueError:
            return None
        if at.timestamp() <= base.timestamp() - 3600:
            at = at.replace(year=at.year + 1)  # e.g. "Jan 2" said in December
        return at.timestamp()
    # A bare clock time ("3pm"): the limit-message parser knows that form.
    return limits.reset_from_text(f"resets {text}", now)


def parse_windows(text: str, now: float | None = None) -> list[dict]:
    """The quota windows a usage report names: label, % used, and its reset."""
    out = []
    for line in (text or "").splitlines():
        m = _LINE.match(line)
        if not m:
            continue
        resets = (m.group("reset") or "").strip() or None
        out.append({
            "label": m.group("label").strip(),
            "used_pct": float(m.group("pct")),
            "resets": resets,
            "resets_at": _reset_at(resets, now),
        })
    return out


def record(provider: str, text: str, now: float | None = None, error: str | None = None) -> dict:
    """Parse and store one provider's quota report; returns the sample."""
    now = time.time() if now is None else now
    sample = {"ts": now, "provider": provider,
              "windows": parse_windows(text, now), "raw": (text or "")[:RAW_MAX]}
    if error:
        sample["error"] = error
    lines = []
    try:
        for line in PATH.read_text().splitlines():
            try:
                old = json.loads(line)
            except ValueError:
                continue
            if now - old.get("ts", 0) <= KEEP:
                lines.append(line)
    except OSError:
        pass
    lines.append(json.dumps(sample))
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n")
    tmp.replace(PATH)
    return sample


def samples(provider: str | None = None, since: float = 0.0) -> list[dict]:
    """Stored samples, oldest first: all, or one provider's, not older than `since`."""
    out = []
    try:
        lines = PATH.read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            sample = json.loads(line)
        except ValueError:
            continue
        if sample.get("ts", 0) >= since and (provider is None or sample.get("provider") == provider):
            out.append(sample)
    return out


def _estimate(day: list[dict], label: str) -> dict | None:
    """When a window reaches 100%, from one provider's last 24h of samples.

    First-to-last over the samples since the window last reset (a drop in the
    percentage marks a reset). None without two points on a rising line.
    """
    points = [(s["ts"], w["used_pct"]) for s in day
              for w in s.get("windows") or [] if w.get("label") == label]
    start = 0
    for i in range(1, len(points)):
        if points[i][1] < points[i - 1][1]:
            start = i
    points = points[start:]
    if len(points) < 2:
        return None
    (t0, p0), (t1, p1) = points[0], points[-1]
    if t1 - t0 < 300 or p1 <= p0:
        return None
    rate = (p1 - p0) / (t1 - t0)  # % per second
    return {"at": t1 + (100.0 - p1) / rate, "rate_ph": rate * 3600}


def estimate(provider: str, label: str, now: float | None = None) -> dict | None:
    """When a provider's window reaches 100% ("at", "rate_ph"); None if not knowable."""
    now = time.time() if now is None else now
    return _estimate(samples(provider, now - WINDOW), label)


def provider_summaries(now: float | None = None) -> list[dict]:
    """For the dashboard: each provider's latest sample with the 24h estimate added."""
    now = time.time() if now is None else now
    recent = samples(since=now - KEEP)
    latest: dict[str, dict] = {}
    for sample in recent:
        name = sample.get("provider")
        if name and sample.get("ts", 0) >= (latest.get(name) or {}).get("ts", 0):
            latest[name] = sample
    out = []
    for name in sorted(latest):
        sample = latest[name]
        day = [s for s in recent if s.get("provider") == name and s.get("ts", 0) >= now - WINDOW]
        windows = []
        for w in sample.get("windows") or []:
            est = _estimate(day, w.get("label", ""))
            windows.append({**w, "limit_at": est["at"] if est else None,
                            "rate_ph": round(est["rate_ph"], 1) if est else None})
        entry = {"provider": name, "sampled_at": sample.get("ts"), "windows": windows}
        if sample.get("error"):
            entry["error"] = sample["error"]
        if not windows:
            entry["raw"] = (sample.get("raw") or "")[:400]  # a report we can't parse
        out.append(entry)
    return out
