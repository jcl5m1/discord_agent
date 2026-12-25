"""Linked jobs: a long job (a systemd user unit, a map updater job, a watched file) linked to a work item
(`wl link N --unit U | --job ID | --watch FILE`, worklog Task.links). Placeframe #828.

A subagent that waits on a long job (a map build, a rented run, an A/B unit) links the job to its work
item instead of blocking it. Each minute the idle monitor polls the linked jobs of the claimed work items
on this machine:
- unit: `systemctl --user show` (ActiveState, SubState, Result, and the cgroup counters CPUUsageNSec,
  IOReadBytes, IOWriteBytes) and the unit's newest journal line (its cursor). A new journal line, a new
  state, or CPU time (whole seconds) or IO bytes that grew is a change (#858: a unit that logs to a file,
  not the journal, works quietly; its CPU time grows). Active with no growth for the stall limit: stalled.
  A name with no type suffix is <name>.service, else <name>.scope (#2063: a heavy job's scope); a heavy
  job (heavy-<class>-<pid>) with no scope whose heavy process runs waits for a slot: not ended.
- job: the map updater's state files (<IDLEMON_JOB_DIRS>/<id>/job.json "state", work/.done-<stage>,
  the size and last line of log.txt). A new state, a new done stage or new log output is a change.
  A job folder with no job.json is a job too (#938: a leased part, e.g. a redo "<id>-r1", runs on this
  machine while the map updater and its job.json are on the VPS): the newest mtime of log.txt and of the
  entries of work/ (top level only) is its progress, and its lease ticket (<jobs dir>/../leases/<id> or
  <part>-<id>, ticket.json "state", "part") gives its state.
  #2118: a part that runs on a rented host writes nothing to the job folder until its work tar returns (job.json
  stays "queued"). While the job's lease ticket is "leased", the ticket is progress too: a new log_tail (the
  worker sends it with each lease renewal; /api/jobs shows its last line as "progress"), a new stage or part.
  A renewal with the same log_tail is not progress (a hung worker still renews); an expired lease is said.
- watch: the size and the last line of the file (a stage or progress line). A new last line or a new
  size is a change; only a new mtime is not (a "touch" is not progress).

A change is progress on the claim: while a linked job runs and changed less than its stall limit ago
(IDLEMON_LINK_STALL_<KIND>_MIN), the claim is not idle (idlemon.measure and the worklog's stalled-claims
check read progress()). A running job with no change for its limit is stalled: the idle monitor flags it
ONCE (per last change) with the job's own evidence. A `--job` link whose job folder is not found (#850) is
no progress and is flagged at once (one message to the claim holder); so is a job that cannot be read
(never a stall). A job that ends (unit inactive or failed, job state
done or failed) is a change too; the agent gets one message, and the claim's idle clock starts then.
Only the state files and the newest log/journal line are read.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path

from . import config

DIR: Path = config.DATA_DIR / "idle"
STATE = "linkjobs.json"
FRESH = 10 * 60  # progress() uses the poll state while it is this new
TAIL = 4096  # bytes read at the end of a log or watched file
KINDS = ("unit", "job", "watch")
RUNNING_JOB = {"running", "queued"}  # other map updater job states have ended
LOG_QUIET = 10 * 60  # seconds: a job not running or queued whose log.txt changed this recently still runs
UNIT_RE = re.compile(r"^[\w@.:\\-]+$")
JOB_RE = re.compile(r"^[\w.-]+$")


def stall_limit(kind: str) -> float:
    """Seconds a running linked job of this kind may show no change before it is stalled (0: never)."""
    minutes = {"unit": config.IDLEMON_LINK_STALL_UNIT_MIN, "job": config.IDLEMON_LINK_STALL_JOB_MIN,
               "watch": config.IDLEMON_LINK_STALL_WATCH_MIN}.get(kind, 0)
    return max(0.0, float(minutes) * 60)


def key(num: int, link: dict) -> str:
    return f"{num}|{link.get('kind')}|{link.get('target')}"


def _last_line(path: Path) -> tuple[int, str]:
    """(size, last non-empty line) of a file; (-1, "") when it cannot be read."""
    try:
        with path.open("rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - TAIL))
            tail = f.read().decode(errors="replace")
    except OSError:
        return -1, ""
    lines = [x.strip() for x in tail.replace("\r", "\n").splitlines() if x.strip()]
    return size, (lines[-1][:300] if lines else "")


def _ago(t: float, now: float) -> str:
    from .idlemon import fmt_s  # local import: idlemon imports this module
    return f"{fmt_s(now - t)} ago"


def _run(argv: list[str]) -> str:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _counter(v: str | None) -> int | None:
    """A cgroup counter of `systemctl show`; None when not set ("[not set]", or 2^64-1 on older systemd)."""
    try:
        n = int(v or "")
    except ValueError:
        return None
    return n if 0 <= n < 2 ** 63 else None


UNIT_TYPES = (".service", ".scope", ".socket", ".timer", ".target", ".slice", ".mount", ".automount", ".path",
              ".swap", ".device")
HEAVY_RE = re.compile(r"^heavy-[a-z0-9-]+-(\d+)$")


def _show(unit: str, run) -> dict:
    props = {}
    for line in run(["systemctl", "--user", "show", unit, "--no-pager",
                     "-p", "LoadState,ActiveState,SubState,Result,CPUUsageNSec,IOReadBytes,IOWriteBytes"]
                    ).splitlines():
        k, _, v = line.partition("=")
        if k.strip():
            props[k.strip()] = v.strip()
    return props


def _heavy_alive(pid: int) -> bool:
    """True when process `pid` is a `heavy` run (its command line names heavy)."""
    try:
        return b"heavy" in Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False


def probe_unit(unit: str, now: float, run=_run) -> dict:
    # #2063: a name with no type suffix is a .service for systemctl and journalctl. A heavy job runs as a
    # transient scope (heavy-<class>-<pid>.scope) and its link names the unit with no suffix, so the
    # .service was "not-found" and the running job was reported as ended. Try <name>.service, then
    # <name>.scope; the first that is loaded is the unit.
    names = [unit] if unit.endswith(UNIT_TYPES) else [f"{unit}.service", f"{unit}.scope"]
    props, name = {}, unit
    for n in names:
        p = _show(n, run)
        if p and p.get("LoadState") != "not-found":
            props, name = p, n
            break
        props = props or p
    heavy = HEAVY_RE.match(unit)
    if heavy and (not props or props.get("LoadState") == "not-found") and _heavy_alive(int(heavy.group(1))):
        # A heavy job that waits for a slot (or yielded) has no scope yet; its heavy process still runs.
        state = f"waiting (heavy process {heavy.group(1)} runs, no {unit}.scope now: it waits for a slot)"
        return {"fp": f"{state}||", "ended": False, "stage": state, "evidence": f"unit {unit}: {state}"}
    unit = name
    journal = {}
    out = run(["journalctl", "--user", "-u", unit, "-n", "1", "-o", "json", "--no-pager", "-q"]).strip()
    if out:
        try:
            journal = json.loads(out.splitlines()[-1])
        except ValueError:
            journal = {}
    load, active, sub = props.get("LoadState", ""), props.get("ActiveState", ""), props.get("SubState", "")
    state = f"{active or '?'} ({sub or '?'})"
    if load == "not-found" or not props:
        state = "gone (the unit is not loaded: it ended)"
    ended = not props or load == "not-found" or active in ("inactive", "failed")
    if ended and props.get("Result") and props["Result"] != "success":
        state += f", result {props['Result']}"
    msg = journal.get("MESSAGE")
    if isinstance(msg, list):  # journald gives binary messages as a list of bytes
        msg = bytes(x for x in msg if isinstance(x, int)).decode(errors="replace")
    at = float(journal.get("__REALTIME_TIMESTAMP") or 0) / 1e6
    last = f"; last journal line {_ago(at, now)}: {str(msg or '').strip()[:200]}" if journal else "; no journal lines"
    # The cgroup counters: CPU time in whole seconds (a busy unit grows it each poll, an idle one does not)
    # and IO bytes (only when IOAccounting is on). A quiet unit that works grows them (#858).
    cpu = _counter(props.get("CPUUsageNSec"))
    io = [_counter(props.get(k)) for k in ("IOReadBytes", "IOWriteBytes")]
    io_total = None if all(x is None for x in io) else sum(x or 0 for x in io)
    usage = ""
    if not ended and cpu is not None:
        usage += f"; CPU time {cpu // 10 ** 9} s"
    if not ended and io_total is not None:
        usage += f"{', ' if usage else '; '}IO {io_total // 2 ** 20} MiB"
    counters = "" if ended else f"{'' if cpu is None else cpu // 10 ** 9}|{'' if io_total is None else io_total}"
    return {"fp": f"{state}|{journal.get('__CURSOR', '')}|{counters}", "ended": ended, "stage": state,
            "evidence": f"unit {unit}: {state}{usage}{last}"}


def _is_job(p: Path) -> bool:
    """A job folder: it has job.json, or log.txt (a leased part with no job.json here, #938)."""
    return (p / "job.json").exists() or (p / "log.txt").is_file()


def find_job(target: str) -> Path | None:
    if target.startswith("/"):
        p = Path(target)
        return p if _is_job(p) else None
    for d in config.IDLEMON_JOB_DIRS:
        p = Path(os.path.expanduser(d)) / target
        if _is_job(p):
            return p
    return None


RECON_MIN = 8  # characters: the shortest reconstruction id prefix that `--job` accepts
RECON_SCAN = 200  # job folders read (newest first) when an id is not a job folder
JOB_FORMS = ("a job id (the folder name in IDLEMON_JOB_DIRS, e.g. 0cd733e254a4)",
             "the absolute path of a job folder (it has job.json or log.txt)",
             f"a reconstruction id or its first {RECON_MIN}+ characters (work/reconstruct.json or the job's "
             "result names it)")


def _recon_ids(d: Path) -> set[str]:
    """The reconstruction ids a job folder names: work/reconstruct.json (a build that runs) and the result in
    job.json (a build that ended). Only these two small files are read."""
    out = set()
    try:
        rid = json.loads((d / "work" / "reconstruct.json").read_text()).get("reconstruction_id")
        if rid:
            out.add(str(rid).lower())
    except (OSError, ValueError, AttributeError):
        pass
    try:
        res = json.loads((d / "job.json").read_text()).get("result")
        if isinstance(res, dict) and res.get("reconstruction_id"):
            out.add(str(res["reconstruction_id"]).lower())
    except (OSError, ValueError, AttributeError):
        pass
    return out


def resolve_job(target: str) -> tuple[Path | None, str]:
    """The job folder of a `--job` id: a job id or folder (find_job), else the job whose reconstruction id is
    `target` or starts with it. (None, reason) when no job folder (or more than one) matches. Only the direct
    child folders of IDLEMON_JOB_DIRS are read, the newest RECON_SCAN first; nothing is scanned deeper."""
    d = find_job(target)
    if d is not None:
        return d, ""
    where = ", ".join(config.IDLEMON_JOB_DIRS) or "(IDLEMON_JOB_DIRS is empty)"
    t = target.lower()
    if target.startswith("/") or len(t) < RECON_MIN or not re.fullmatch(r"[0-9a-f-]+", t):
        return None, f"no job folder {target} (no job.json or log.txt) in {where}"
    folders = []
    for jd in config.IDLEMON_JOB_DIRS:
        try:
            folders += [p for p in Path(os.path.expanduser(jd)).iterdir() if p.is_dir()]
        except OSError:
            continue

    def mtime(p: Path) -> float:
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0
    hits = [p for p in sorted(folders, key=mtime, reverse=True)[:RECON_SCAN]
            if (p / "job.json").exists() and any(r == t or r.startswith(t) for r in _recon_ids(p))]
    if len(hits) == 1:
        return hits[0], f"reconstruction {target} is job {hits[0].name}"
    if hits:
        return None, f"reconstruction {target} matches {len(hits)} jobs ({', '.join(p.name for p in hits)}); give the job id"
    return None, f"no job folder {target} in {where}, and no job there names reconstruction {target}"


LEASE_DONE = {"succeeded", "failed"}  # lease ticket states that have ended (others: waiting, leased, parked)


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def _lease(d: Path) -> dict | None:
    """The newest lease ticket of a job folder: <jobs dir>/../leases/<id> or <part>-<id> (ticket.json, whose "dir"
    is the job folder's name). Only the names of the leases folder and the matching tickets are read."""
    return _lease_at(d)[0]


def _lease_at(d: Path) -> tuple[dict | None, float]:
    """_lease() and the mtime of its ticket.json (the last write: a lease renewal, a new state)."""
    leases = d.parent.parent / "leases"
    best, best_at = None, -1.0
    try:
        names = [x.name for x in leases.iterdir() if x.name == d.name or x.name.endswith("-" + d.name)]
    except OSError:
        return None, 0.0
    for name in names:
        f = leases / name / "ticket.json"
        try:
            t = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(t, dict) or (t.get("dir") or (d.name if name == d.name else None)) != d.name:
            continue  # e.g. ingest-rtest1-<id> is the job rtest1-<id>
        at = _mtime(f)
        if at > best_at:
            best, best_at = t, at
    return best, max(best_at, 0.0)


def _leased(t: dict | None, at: float, now: float) -> tuple[str, str, str]:
    """#2118: (fingerprint, stage, evidence) of a "leased" ticket; ("", "", "") for no ticket or another state.
    The fingerprint holds the part, the stage and the log_tail, not the renewal time: a renewal with no new log
    line is not progress."""
    if not t or t.get("state") != "leased":
        return "", "", ""
    tail = [str(x).strip() for x in (t.get("log_tail") or []) if str(x).strip()]
    lease = t.get("lease") if isinstance(t.get("lease"), dict) else {}
    part, stage, host = str(t.get("part") or ""), str(t.get("stage") or ""), str(lease.get("host") or "?")
    until = lease.get("until")
    expired = isinstance(until, (int, float)) and until < now
    digest = hashlib.sha1("\n".join(tail).encode(errors="replace")).hexdigest()[:12]
    fp = f"leased|{part}|{stage}|{digest}|{'expired' if expired else ''}"
    what = f"{part + ' ' if part else ''}part leased on {host}" + (f" (stage {stage})" if stage else "")
    ev = f"; ticket ({host}) updated {_ago(at, now)}" if at else f"; ticket ({host})"
    if expired:
        ev += f", lease EXPIRED {_ago(float(until), now)}"
    ev += f"; ticket log: {tail[-1][:200]}" if tail else "; no ticket log yet"
    return fp, what, ev


def _probe_no_json(d: Path, now: float, done: list[str], done_stage: str) -> dict:
    """A job folder with no job.json (#938): progress is the newest mtime of log.txt and of the entries of
    work/ (top level only); the state is the newest lease ticket's (none: it runs until it stalls)."""
    size, line = _last_line(d / "log.txt")
    log_at = _mtime(d / "log.txt")
    work_at = 0.0
    try:
        for x in (d / "work").iterdir():
            work_at = max(work_at, _mtime(x))
    except OSError:
        pass
    if size < 0 and not work_at:
        return {"fp": "missing", "ended": False, "missing": True, "stage": "cannot be read",
                "evidence": f"job {d.name}: no job.json, and neither log.txt nor work/ can be read"}
    newest = max(log_at, work_at)
    t, t_at = _lease_at(d)
    lfp, _, lev = _leased(t, t_at, now)
    lstate = str(t.get("state") or "?") if t else ""
    part = str(t.get("part") or "") if t else ""
    if t:
        stage = f"no job.json, lease {part + ' ' if part else ''}{lstate}"
        if t.get("exit_code") not in (None, 0):
            stage += f" (exit {t['exit_code']})"
    else:
        stage = "no job.json, no lease ticket"
    stage += done_stage
    # An ingest part that succeeded is followed by the build part: the job has not ended.
    ended = (lstate in LEASE_DONE and not (lstate == "succeeded" and part == "ingest")
             and now - newest >= LOG_QUIET)
    log = f"; log {_ago(log_at, now)}: {line[:200]}" if size >= 0 else "; no log.txt"
    return {"fp": f"nojson|{lstate}|{part}|{','.join(done)}|{newest:.0f}|{lfp}", "ended": ended, "stage": stage,
            "evidence": f"job {d.name}: {stage}; last change (log.txt, work/) {_ago(newest, now)}{log}{lev}"}


def probe_job(target: str, now: float) -> dict:
    d, why = resolve_job(target)
    if d is None:
        return {"fp": "missing", "ended": False, "missing": True, "stage": "not found",
                "evidence": f"job {target}: {why}"}
    if not (d / "job.json").exists():
        done = sorted(p.name[len(".done-"):] for p in (d / "work").glob(".done-*")) if (d / "work").is_dir() else []
        last = max(done, key=lambda s: _mtime(d / "work" / f".done-{s}")) if done else ""
        return _probe_no_json(d, now, done, f", {len(done)} stage(s) done" + (f" (last: {last})" if last else ""))
    try:
        state = str(json.loads((d / "job.json").read_text()).get("state") or "?")
    except (OSError, ValueError):
        state = "?"
    done = sorted(p.name[len(".done-"):] for p in (d / "work").glob(".done-*")) if (d / "work").is_dir() else []
    size, line = _last_line(d / "log.txt")
    try:
        log_at = (d / "log.txt").stat().st_mtime
    except OSError:
        log_at = 0.0
    done_at = {}
    for s in done:
        try:
            done_at[s] = (d / "work" / f".done-{s}").stat().st_mtime
        except OSError:
            done_at[s] = 0.0
    last_stage = max(done, key=lambda s: done_at[s]) if done else ""
    stage = f"{state}, {len(done)} stage(s) done" + (f" (last: {last_stage})" if last_stage else "")
    log = f"; log {_ago(log_at, now)}: {line[:200]}" if log_at else "; no log.txt"
    # #2118: job.json stays "queued" while a part runs on a worker (often a rented host that writes nothing here
    # until its work tar returns): the leased ticket's log_tail is the progress.
    lfp, lstage, lev = _leased(*_lease_at(d), now) if state in RUNNING_JOB else ("", "", "")
    if lfp:
        stage += f", {lstage}"
        if not log_at:
            log = "; no local log.txt (the part runs on its worker)"
    # A manual run in the job folder (a rerun of a failed job) writes log.txt while job.json still says "failed":
    # the job has ended only when its log is quiet too.
    ended = state not in RUNNING_JOB and state != "?" and now - log_at >= LOG_QUIET
    return {"fp": f"{state}|{','.join(done)}|{size}" + (f"|{lfp}" if lfp else ""), "ended": ended,
            "stage": stage, "evidence": f"job {d.name}: {stage}{log}{lev}"}


def probe_watch(target: str, now: float) -> dict:
    p = Path(os.path.expanduser(target))
    size, line = _last_line(p)
    if size < 0:
        return {"fp": "missing", "ended": False, "stage": "missing", "evidence": f"file {target}: missing"}
    try:
        at = p.stat().st_mtime
    except OSError:
        at = 0.0
    return {"fp": f"{size}|{line}", "ended": False, "stage": line[:120],
            "evidence": f"file {target}: changed {_ago(at, now)}, {size} bytes; last line: {line[:200]}"}


def probe(link: dict, now: float, run=_run) -> dict:
    kind, target = link.get("kind"), str(link.get("target", ""))
    if kind == "unit":
        return probe_unit(target, now, run)
    if kind == "job":
        return probe_job(target, now)
    return probe_watch(target, now)


class Poller:
    """The poll state of the linked jobs (data/idle/linkjobs.json). tick() is the idle monitor's."""

    def __init__(self, d: Path | None = None, run=_run):
        self.dir = d or DIR
        self.run = run
        try:
            s = json.loads((self.dir / STATE).read_text())
        except (OSError, ValueError):
            s = {}
        self.jobs: dict[str, dict] = s.get("jobs", {})

    def tick(self, state, machine: str, now: float) -> list[dict]:
        """Poll the linked jobs of the claimed work items on this machine. Returns the events to act on:
        {"kind": "stalled" | "ended" | "missing", "task": N, "link": {...}, "rec": {...}} (each one only once)."""
        events, live = [], set()
        for t in sorted(state.tasks.values(), key=lambda t: t.num):
            if t.status != "claimed":
                continue
            for link in t.links:
                if link.get("machine") and machine and link["machine"] != machine:
                    continue  # the machine that runs the job polls it
                k = key(t.num, link)
                live.add(k)
                try:
                    p = probe(link, now, self.run)
                except Exception as e:  # noqa: BLE001  a probe must not stop the idle monitor
                    # A job that cannot be read is said once (as not found), never a stall (#938).
                    p = {"fp": "error", "ended": False, "missing": True, "stage": "cannot be read",
                         "evidence": f"{link.get('kind')} {link.get('target')}: probe failed: {e}"}
                rec = self.jobs.get(k)
                if rec is None:  # first seen: the link itself is the start
                    rec = self.jobs[k] = {"task": t.num, "kind": link["kind"], "target": link["target"],
                                          "fp": p["fp"], "changed": now, "flagged": 0.0, "told_end": False}
                elif rec["fp"] != p["fp"]:
                    rec["fp"], rec["changed"] = p["fp"], now
                rec.update(seen=now, ended=p["ended"], stage=p["stage"], evidence=p["evidence"],
                           owner=t.owner, missing=bool(p.get("missing")))
                limit = stall_limit(link["kind"])
                if rec["missing"]:  # a link to nothing: no progress; flagged at once (once per change)
                    rec["stalled"] = False
                    if rec.get("flagged") != rec["changed"]:
                        events.append({"kind": "missing", "task": t.num, "link": link, "rec": rec})
                elif p["ended"]:
                    rec["stalled"] = False
                    if not rec.get("told_end"):
                        events.append({"kind": "ended", "task": t.num, "link": link, "rec": rec})
                else:
                    rec["told_end"] = False
                    rec["stalled"] = bool(limit) and now - rec["changed"] >= limit
                    if rec["stalled"] and rec.get("flagged") != rec["changed"]:
                        events.append({"kind": "stalled", "task": t.num, "link": link, "rec": rec})
        self.jobs = {k: v for k, v in self.jobs.items() if k in live}
        return events

    def mark(self, event: dict) -> None:
        """The event was sent: do not send it again."""
        rec = event["rec"]
        if event["kind"] == "ended":
            rec["told_end"] = True
        else:
            rec["flagged"] = rec["changed"]

    def save(self, now: float) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / (STATE + ".tmp")
        tmp.write_text(json.dumps({"t": now, "jobs": self.jobs}))
        tmp.replace(self.dir / STATE)


def claim_progress(jobs: dict[str, dict], now: float) -> dict[int, float]:
    """Per work item: the time of the last progress of its linked jobs. A running job that changed less than
    its stall limit ago counts as progress now (it works); else its last change counts."""
    out: dict[int, float] = {}
    for rec in jobs.values():
        if rec.get("missing"):
            continue  # a link to nothing (no job folder) is no progress
        at = rec.get("changed", 0.0)
        if not rec.get("ended") and not rec.get("stalled") and stall_limit(rec.get("kind", "")):
            at = now
        out[rec["task"]] = max(out.get(rec["task"], 0.0), at)
    return out


def progress(now: float | None = None, d: Path | None = None) -> dict[int, float]:
    """claim_progress() from the last poll (data/idle/linkjobs.json) while it is fresh; else {}."""
    now = time.time() if now is None else now
    try:
        s = json.loads(((d or DIR) / STATE).read_text())
    except (OSError, ValueError):
        return {}
    if now - s.get("t", 0) > FRESH:
        return {}
    return claim_progress(s.get("jobs", {}), now)


def by_task(d: Path | None = None) -> dict[int, list[dict]]:
    """The linked jobs of the last poll, per work item (for `wl agents`)."""
    try:
        jobs = json.loads(((d or DIR) / STATE).read_text()).get("jobs", {})
    except (OSError, ValueError):
        return {}
    out: dict[int, list[dict]] = {}
    for rec in jobs.values():
        out.setdefault(rec["task"], []).append(rec)
    return out
