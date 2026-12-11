"""Counts over time for the dashboard charts (GET <token>/history).

Terms: an agent is a harness session (placeframe, harness-2, ...); a subagent is a background
helper that an agent started (`agent/sub-x` in the worklog). Working and idle follow real activity.

- Work items (open, claimed, blocked): rebuilt from the worklog events. The events are replayed
  in order and the status counts are read at each point of the time grid.
- Agents (working, idle): from the idle checker's samples (harness/idlewatch.py, one line each
  minute in data/idle/<month>.jsonl, the agents that the bot on this machine runs). The worklog
  events do not tell if an agent's turn runs, so this is the only history of that.
  working = its turn runs in the foreground ("busy").
  idle = its turn only waits for subagents ("background"), idle, waits for the usage limit
  ("limit"), is signed out ("login"), or not used lately ("dormant"). A stopped agent is not counted.
  A point with no sample (the bot was off) is None.
- Subagents (working, idle): from the same replay of the worklog events. A subagent works when it
  sent a real event (worklog.is_activity: not a heartbeat, not a "waits" check-in) in the last
  SUB_WORKING_MIN. It is idle when it holds a claim, or had real activity in the last SUB_KNOWN_MIN,
  but not in the last SUB_WORKING_MIN. Only the subagents of the agents in the samples count.
  For the last point (now) the Claude task output files add to this (live_subagents): a subagent
  that has not used `wl` lately but writes its transcript works too. Only the file times are read.

No new data file: these sources already keep the history.
"""

from __future__ import annotations

import json
import math
import os
import time
from collections import Counter
from pathlib import Path

from .worklog import Worklog, event_time, is_activity

# window name -> (seconds shown, seconds between points)
WINDOWS = {"24h": (86400, 300), "7d": (7 * 86400, 1800)}
DEFAULT_WINDOW = "24h"
ITEM_STATUSES = ("open", "claimed", "blocked")
WORKING_STATES = frozenset({"busy"})
IDLE_STATES = frozenset({"background", "idle", "limit", "login", "dormant"})
SAMPLE_MAX_AGE = 180  # seconds: an agent sample older than this (or than one step) is not used for a point
SUB_WORKING_MIN = 10  # a subagent with real activity in this many minutes works
SUB_KNOWN_MIN = 30  # ... else, with real activity in this many minutes (or a claim), it is idle
TASKS_ROOT = Path("/tmp")  # Claude Code keeps /tmp/claude-<uid>/<project>/<session>/tasks/<id>.output


def grid(now: float, window: str) -> tuple[list[float], int]:
    """The times of the points (oldest first, the last one is now) and the step in seconds."""
    span, step = WINDOWS[window]
    first = math.ceil((now - span) / step) * step
    times = [float(t) for t in range(int(first), int(now), step)]
    if not times or times[-1] < now:
        times.append(float(now))
    return times, step


def replay(events, times: list[float], agents: set[str] | None = None) -> tuple[dict, dict, dict]:
    """(work items, subagents, the working subagents of each agent at the last point).

    events: (id, event dict) of the worklog, oldest first. Work items: open, claimed and blocked
    at each time. Subagents: working and idle at each time (see the module text). agents: count
    only the subagents of these agents (None: of every agent)."""
    state = Worklog()
    items: dict[str, list[int]] = {s: [] for s in ITEM_STATUSES}
    subs: dict[str, list[int]] = {"working": [], "idle": []}
    last: dict[str, float] = {}  # subagent -> its last real activity
    per_agent: dict[str, int] = {}
    i = 0

    def record(t: float):
        nonlocal per_agent
        count = Counter(task.status for task in state.tasks.values())
        for s in ITEM_STATUSES:
            items[s].append(count[s])
        holders = {task.owner for task in state.tasks.values() if task.status == "claimed" and "/" in task.owner}
        working = {w for w, at in last.items() if t - at <= SUB_WORKING_MIN * 60}
        known = {w for w, at in last.items() if t - at <= SUB_KNOWN_MIN * 60} | holders
        if agents is not None:
            working = {w for w in working if w.split("/")[0] in agents}
            known = {w for w in known if w.split("/")[0] in agents}
        subs["working"].append(len(working))
        subs["idle"].append(len(known - working))
        per_agent = dict(Counter(w.split("/")[0] for w in working))

    for event_id, ev in events:
        at = event_time(event_id)
        while i < len(times) and at > times[i]:
            record(times[i])
            i += 1
        state.apply(event_id, ev)
        by = str(ev.get("by", ""))
        if "/" in by and is_activity(ev):
            last[by] = at
    while i < len(times):
        record(times[i])
        i += 1
    return items, subs, per_agent


def item_counts(events, times: list[float]) -> dict[str, list[int]]:
    """Open, claimed and blocked work items at each time. events: (id, event dict), oldest first."""
    return replay(events, times)[0]


def sessions_of(events) -> dict[str, str]:
    """session id -> agent, from the register events (the last one wins)."""
    out = {}
    for _, ev in events:
        if ev.get("op") == "register" and ev.get("session") and "/" not in str(ev.get("by", "")):
            out[str(ev["session"])] = str(ev["by"])
    return out


def live_subagents(sessions: dict[str, str], now: float, root: Path = TASKS_ROOT) -> dict[str, int]:
    """For each agent (by its session id: sessions maps session id -> agent), the number of its
    Claude Code background subagents whose task output file changed in the last SUB_WORKING_MIN.
    A subagent's output file is a link to its transcript in .../subagents/; only the time of the
    file is read, never its content. Other task files (background shell commands) do not count."""
    out: dict[str, int] = {}
    for path in root.glob("claude-*/*/*/tasks/*.output"):
        agent = sessions.get(path.parent.parent.name)
        if agent is None:
            continue
        try:
            if "/subagents/" not in os.readlink(path):
                continue
            changed = path.stat().st_mtime
        except OSError:
            continue  # not a link (a shell command's output), or its transcript is gone
        if now - changed <= SUB_WORKING_MIN * 60:
            out[agent] = out.get(agent, 0) + 1
    return out


def agent_counts(samples: list[tuple], times: list[float], step: int) -> dict[str, list]:
    """Working and idle agents at each time: from the last sample at or before it (not too old)."""
    out: dict[str, list] = {"working": [], "idle": []}
    j = -1
    for t in times:
        while j + 1 < len(samples) and samples[j + 1][0] <= t:
            j += 1
        if j >= 0 and t - samples[j][0] <= max(step, SAMPLE_MAX_AGE):
            out["working"].append(samples[j][1])
            out["idle"].append(samples[j][2])
        else:
            out["working"].append(None)
            out["idle"].append(None)
    return out


def summarize(sample: dict) -> tuple[float, int, int, tuple[str, ...]] | None:
    """(time, working, idle, the names of the agents not stopped) of one idle-checker sample,
    or None if it is not valid."""
    try:
        t = float(sample["t"])
        rows = [(a.get("s"), a.get("w") or "") for a in sample.get("agents", [])]
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return (t, sum(s in WORKING_STATES for s, _ in rows), sum(s in IDLE_STATES for s, _ in rows),
            tuple(w for s, w in rows if s != "stopped" and w))


class SampleReader:
    """Reads the idle checker's month files. It keeps what it read and reads only the new lines
    on the next call, so a request does not parse a week of samples again."""

    def __init__(self, folder: Path):
        self.folder = folder
        self._files: dict[Path, tuple[int, list[tuple]]] = {}  # path -> (offset, rows)

    def _month_files(self, start: float, end: float) -> list[Path]:
        names, t = {time.strftime("%Y-%m", time.localtime(end))}, start
        while t < end:
            names.add(time.strftime("%Y-%m", time.localtime(t)))
            t += 86400
        return [self.folder / f"{name}.jsonl" for name in sorted(names)]

    def _read(self, path: Path) -> list[tuple]:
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

    def samples(self, start: float, end: float) -> list[tuple]:
        """The (time, working, idle, agents) rows from start - SAMPLE_MAX_AGE to end, oldest first."""
        paths = self._month_files(start - SAMPLE_MAX_AGE, end)
        for old in set(self._files) - set(paths):
            del self._files[old]  # keep only the months in use
        rows = [r for p in paths for r in self._read(p) if start - SAMPLE_MAX_AGE <= r[0] <= end]
        return sorted(rows)


def build(events, reader: SampleReader, window: str = DEFAULT_WINDOW, now: float | None = None,
          sessions: dict[str, str] | None = None, root: Path = TASKS_ROOT) -> dict:
    """The data for both charts. events: (id, event dict) of the worklog, oldest first. sessions:
    session id -> agent, to count the subagents from their task output files at the last point."""
    now = time.time() if now is None else now
    times, step = grid(now, window)
    samples = reader.samples(times[0], now)
    agents = agent_counts(samples, times, step)
    names = {w for row in samples for w in row[3]} if samples else None
    items, subs, per_agent = replay(events, times, names)
    if sessions:
        files = live_subagents(sessions, now, root)
        if names is not None:
            files = {a: n for a, n in files.items() if a in names}
        extra = sum(max(0, n - per_agent.get(a, 0)) for a, n in files.items())
        if extra:  # working by its transcript but not by `wl`: no longer idle, or not seen in `wl` at all
            subs["working"][-1] += extra
            subs["idle"][-1] = max(0, subs["idle"][-1] - extra)
            for a, n in files.items():
                per_agent[a] = max(per_agent.get(a, 0), n)
    last = {k: v[-1] for k, v in agents.items()}
    totals = None
    if last["working"] is not None:
        n_agents = last["working"] + last["idle"]
        n_subs = subs["working"][-1] + subs["idle"][-1]
        totals = {"agents": n_agents, "subagents": n_subs, "working": last["working"] + subs["working"][-1],
                  "idle": last["idle"] + subs["idle"][-1], "subagents_working": dict(sorted(per_agent.items()))}
    return {
        "window": window,
        "windows": list(WINDOWS),
        "step": step,
        "times": [int(t) for t in times],
        "items": items,
        "agents": {"agents_working": agents["working"], "subagents_working": subs["working"],
                   "idle": [None if a is None else a + b for a, b in zip(agents["idle"], subs["idle"])]},
        "totals": totals,
    }
