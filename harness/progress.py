"""Claim progress: one definition for all consumers (#2328).

Three places decide if a claim makes progress: the worklog coordinator (harness/wlcoord snapshot and rules), the
idle monitor (harness/idlemon.measure, with the linked jobs of harness/linkjobs) and the worklog stall check
(WorklogService._check_stalls). Before #2328 each place had its own item-reference pattern and its own linked-job
rule; on 12-27 the differences caused 5 wrong releases (#2313). All three use this module now:

- Item references (`item_refs`): a text names item N as "#N" or "work item N" ("work items N", "work item #N"),
  any case. A git subject must not start with "#", so the agents write "(work item N)".
- Worktree folders (`worktree_item`): <repo>-wt-<N>, also with a suffix (-server, -dl, b) or "sub-".
- Linked jobs (`job_active`, `job_time`, `claim_progress`, `load_job_progress`): the poll records of
  harness/linkjobs (data/idle/linkjobs.json). An ACTIVE job is progress now, also when it is quiet (a deploy that
  waits in the lock queue writes nothing for a long time; #2313). Active: not missing (a link to nothing), not
  ended (the unit or the job ended), and not a stalled watch (a watched file has no end state: when it stops
  changing for its stall limit, only its last change counts, so a link to a dead log does not hold a claim for
  ever). An ended or stalled job counts at its last change. A poll older than JOBS_FRESH cannot say that a job is
  active now: then only the change times count.
- Link history (`LinkSpan`, `linked_at`): the spans of each `wl link` (Worklog.link_history: item, kind, target,
  machine, start, end). A span ends at `wl link N --off`, or when the item is done or dropped; a reopen starts a new
  span for the links the item still has. Done items keep their spans, so a consumer (the placeframe waste monitor)
  can ask "was unit U linked to item N at time T" after the link is gone (`wl links --json`).

Stdlib only; no harness imports (worklog.py imports this module).
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Iterable

# ------------------------------------------------------------------ item references

# 1-5 digits: the block reasons of the coordinator (and its tests) name small items too; a "#1" in a commit subject
# ("step #1") names an item that is done long ago, and only claimed items use commits as progress.
ITEM_REF = re.compile(r"(?:#|\bwork items?\s+#?)(\d{1,5})\b", re.I)
# A worktree of one item: <repo>-wt-<N>, also with a suffix (-server, -dl, b) or "sub-" (pf-wt-sub-1117).
WORKTREE_RE = re.compile(r"-wt-(?:sub-?)?(\d{2,5})(?:[a-z]|[-_.].*)?$")


def item_refs(text: str) -> set[int]:
    """The items that a text names ("#N" or "work item N")."""
    return {int(n) for n in ITEM_REF.findall(text or "")}


def item_ref_list(text: str) -> list[int]:
    """item_refs in text order, with repeats."""
    return [int(n) for n in ITEM_REF.findall(text or "")]


def worktree_item(name: str) -> int | None:
    """The item of a worktree folder name (<repo>-wt-<N>...), or None."""
    m = WORKTREE_RE.search(name)
    return int(m.group(1)) if m else None


# ------------------------------------------------------------------ linked jobs

JOBS_FRESH = 10 * 60  # seconds: a linkjobs poll this new can say that a job is active now
NO_END_KINDS = ("watch",)  # link kinds with no end state: stalled is their end


def job_active(rec: dict) -> bool:
    """A linked job (a linkjobs poll record) is active: it runs (or waits) now. See the module text."""
    if rec.get("missing") or rec.get("ended"):
        return False
    return not (rec.get("stalled") and rec.get("kind") in NO_END_KINDS)


def job_time(rec: dict, now: float) -> float:
    """The progress time of one linked job: now while it is active, else its last change. now=0: the poll is old,
    only the change time counts. A missing job is no progress (0)."""
    if rec.get("missing"):
        return 0.0
    at = float(rec.get("changed") or 0)
    return max(at, now) if job_active(rec) else at


def claim_progress(jobs: dict[str, dict] | Iterable[dict], now: float) -> dict[int, float]:
    """item -> the progress time of its linked jobs (job_time). jobs: linkjobs poll records."""
    out: dict[int, float] = {}
    for rec in (jobs.values() if isinstance(jobs, dict) else jobs):
        n = rec.get("task")
        if not isinstance(n, int) or rec.get("missing"):
            continue
        out[n] = max(out.get(n, 0.0), job_time(rec, now))
    return out


def load_jobs(path: str, now: float | None = None) -> tuple[dict[str, dict], float]:
    """(poll records, the time for job_time) of a linkjobs state file: now while the poll is fresh, else 0."""
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}, 0.0
    now = time.time() if now is None else now
    fresh = now - float(data.get("t") or 0) <= JOBS_FRESH
    return data.get("jobs", {}) or {}, (now if fresh else 0.0)


def load_job_progress(path: str, now: float | None = None) -> dict[int, float]:
    """claim_progress() of a linkjobs state file (data/idle/linkjobs.json); an old poll gives the change times."""
    jobs, at = load_jobs(path, now)
    return claim_progress(jobs, at)


# ------------------------------------------------------------------ link history

UNIT_SUFFIX = re.compile(r"\.(service|scope)$")


def unit_key(name: str) -> str:
    """A unit name with no .service/.scope suffix (a link may name it either way)."""
    return UNIT_SUFFIX.sub("", str(name or "").strip())


@dataclass
class LinkSpan:
    """One span of a `wl link`: item `task` had job (kind, target) linked from start to end (None: still linked)."""
    task: int
    kind: str
    target: str
    machine: str
    by: str
    start: float
    end: float | None = None

    def covers(self, t: float) -> bool:
        return self.start <= t and (self.end is None or t <= self.end)

    def to_dict(self) -> dict:
        return {"task": self.task, "kind": self.kind, "target": self.target, "machine": self.machine,
                "by": self.by, "start": round(self.start, 3), "end": None if self.end is None else round(self.end, 3)}

    @classmethod
    def from_dict(cls, d: dict) -> "LinkSpan":
        return cls(int(d["task"]), str(d.get("kind", "")), str(d.get("target", "")), str(d.get("machine", "")),
                   str(d.get("by", "")), float(d["start"]), None if d.get("end") is None else float(d["end"]))


def same_target(kind: str, a: str, b: str) -> bool:
    return unit_key(a) == unit_key(b) if kind == "unit" else a == b


def linked_at(spans: Iterable[LinkSpan | dict], target: str, t: float, kind: str = "unit",
              task: int | None = None, machine: str = "", margin: float = 0.0) -> list[int]:
    """The items that had job (kind, target) linked at time t (with `margin` seconds of slack on each side);
    task: only that item. machine: a span with a machine must be on it (a span with no machine fits any)."""
    out: list[int] = []
    for s in spans:
        s = LinkSpan.from_dict(s) if isinstance(s, dict) else s
        if s.kind != kind or not same_target(kind, s.target, target):
            continue
        if task is not None and s.task != task:
            continue
        if machine and s.machine and s.machine.split(".")[0].lower() != machine.split(".")[0].lower():
            continue
        if s.start - margin <= t and (s.end is None or t <= s.end + margin) and s.task not in out:
            out.append(s.task)
    return out


def spans_since(spans: Iterable[LinkSpan], since: float = 0.0, kind: str = "", task: int | None = None,
                target: str = "") -> list[LinkSpan]:
    """The spans that were live at or after `since` (filters: kind, item, target)."""
    return [s for s in spans
            if (s.end is None or s.end >= since) and (not kind or s.kind == kind)
            and (task is None or s.task == task) and (not target or same_target(s.kind, s.target, target))]


__all__ = ["ITEM_REF", "WORKTREE_RE", "item_refs", "item_ref_list", "worktree_item", "JOBS_FRESH", "job_active",
           "job_time", "claim_progress", "load_jobs", "load_job_progress", "LinkSpan", "linked_at", "spans_since",
           "unit_key", "same_target"]
