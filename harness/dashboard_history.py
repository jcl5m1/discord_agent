"""Counts over time for the dashboard charts (GET <token>/history).

- Work items (open, claimed, blocked): rebuilt from the worklog events. The events are replayed
  in order and the status counts are read at each point of the time grid.
- Workers (active, idle): from the idle checker's samples (harness/idlewatch.py, one line each
  minute in data/idle/<month>.jsonl, the agents that the bot on this machine runs). The worklog
  events do not tell if an agent is busy, so this is the only history of that.
  active = busy, or its turn only waits for subagents ("background").
  idle = idle, waits for the usage limit ("limit"), or not used lately ("dormant").
  A stopped agent is not counted. A point with no sample (the bot was off) is None.

No new data file: the two sources already keep the history.
"""

from __future__ import annotations

import json
import math
import time
from collections import Counter
from pathlib import Path

from .worklog import Worklog, event_time

# window name -> (seconds shown, seconds between points)
WINDOWS = {"24h": (86400, 300), "7d": (7 * 86400, 1800)}
DEFAULT_WINDOW = "24h"
ITEM_STATUSES = ("open", "claimed", "blocked")
ACTIVE_STATES = frozenset({"busy", "background"})
IDLE_STATES = frozenset({"idle", "limit", "dormant"})
SAMPLE_MAX_AGE = 180  # seconds: a worker sample older than this (or than one step) is not used for a point


def grid(now: float, window: str) -> tuple[list[float], int]:
    """The times of the points (oldest first, the last one is now) and the step in seconds."""
    span, step = WINDOWS[window]
    first = math.ceil((now - span) / step) * step
    times = [float(t) for t in range(int(first), int(now), step)]
    if not times or times[-1] < now:
        times.append(float(now))
    return times, step


def item_counts(events, times: list[float]) -> dict[str, list[int]]:
    """Open, claimed and blocked work items at each time. events: (id, event dict), oldest first."""
    state = Worklog()
    out: dict[str, list[int]] = {s: [] for s in ITEM_STATUSES}
    i = 0

    def record():
        count = Counter(task.status for task in state.tasks.values())
        for s in ITEM_STATUSES:
            out[s].append(count[s])

    for event_id, ev in events:
        at = event_time(event_id)
        while i < len(times) and at > times[i]:
            record()
            i += 1
        state.apply(event_id, ev)
    while i < len(times):
        record()
        i += 1
    return out


def worker_counts(samples: list[tuple[float, int, int]], times: list[float], step: int) -> dict[str, list]:
    """Active and idle workers at each time: from the last sample at or before it (not too old)."""
    out: dict[str, list] = {"active": [], "idle": []}
    j = -1
    for t in times:
        while j + 1 < len(samples) and samples[j + 1][0] <= t:
            j += 1
        if j >= 0 and t - samples[j][0] <= max(step, SAMPLE_MAX_AGE):
            out["active"].append(samples[j][1])
            out["idle"].append(samples[j][2])
        else:
            out["active"].append(None)
            out["idle"].append(None)
    return out


def summarize(sample: dict) -> tuple[float, int, int] | None:
    """(time, active, idle) of one idle-checker sample, or None if it is not valid."""
    try:
        t = float(sample["t"])
        states = [a.get("s") for a in sample.get("agents", [])]
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return t, sum(s in ACTIVE_STATES for s in states), sum(s in IDLE_STATES for s in states)


class SampleReader:
    """Reads the idle checker's month files. It keeps what it read and reads only the new lines
    on the next call, so a request does not parse a week of samples again."""

    def __init__(self, folder: Path):
        self.folder = folder
        self._files: dict[Path, tuple[int, list[tuple[float, int, int]]]] = {}  # path -> (offset, rows)

    def _month_files(self, start: float, end: float) -> list[Path]:
        names, t = {time.strftime("%Y-%m", time.localtime(end))}, start
        while t < end:
            names.add(time.strftime("%Y-%m", time.localtime(t)))
            t += 86400
        return [self.folder / f"{name}.jsonl" for name in sorted(names)]

    def _read(self, path: Path) -> list[tuple[float, int, int]]:
        offset, rows = self._files.get(path, (0, []))
        try:
            with open(path, "rb") as f:
                if f.seek(0, 2) < offset:  # the file was cut or replaced
                    offset, rows = 0, []
                f.seek(offset)
                data = f.read()
        except OSError:
            self._files.pop(path, None)
            return []
        end = data.rfind(b"\n") + 1  # only complete lines; a line being written is read next time
        for line in data[:end].splitlines():
            try:
                row = summarize(json.loads(line))
            except ValueError:
                continue  # a broken line (two writers at once)
            if row is not None:
                rows.append(row)
        self._files[path] = (offset + end, rows)
        return rows

    def samples(self, start: float, end: float) -> list[tuple[float, int, int]]:
        """The (time, active, idle) rows from start - SAMPLE_MAX_AGE to end, oldest first."""
        paths = self._month_files(start - SAMPLE_MAX_AGE, end)
        for old in set(self._files) - set(paths):
            del self._files[old]  # keep only the months in use
        rows = [r for p in paths for r in self._read(p) if start - SAMPLE_MAX_AGE <= r[0] <= end]
        return sorted(rows)


def build(events, reader: SampleReader, window: str = DEFAULT_WINDOW, now: float | None = None) -> dict:
    """The data for both charts. events: (id, event dict) of the worklog, oldest first."""
    now = time.time() if now is None else now
    times, step = grid(now, window)
    return {
        "window": window,
        "windows": list(WINDOWS),
        "step": step,
        "times": [int(t) for t in times],
        "items": item_counts(events, times),
        "workers": worker_counts(reader.samples(times[0], now), times, step),
    }
