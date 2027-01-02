"""heavy pressure governor (work item 2676, user 12-30: "pause jobs until we are compute bound rather than memory or
disk bound"; "use the same profile for all compute nodes").

Design:
- Profile: HEAVY_PROFILE = compute-bound (default) | shadow (measure and log only) | off. The thresholds are in
  harness/pressure.py (PROFILES); HEAVY_GOV_<KEY> (e.g. HEAVY_GOV_IO_PSI_MAX) overrides one of them, also through
  data/heavy/overrides.json.
- Where it runs: in each heavy job's own heavy process (its poll loop), so it runs wherever heavy runs, with no extra
  service. The processes share one state file, data/heavy/governor.json, under data/heavy/governor.lock: the last
  counters, the pressure numbers (at most one new reading each sample_s), the hysteresis state, the paused jobs and
  the time of the last action.
- Pause: when the node is over the profile (pressure.track) and a reason itself held over_hold_s, at most one job is
  paused per settle_s. Each job checks whether it is the first candidate; only that job pauses, and it pauses only
  itself: cgroup.freeze of its own scope heavy-<class>-<pid> and SIGSTOP of all processes of the running containers
  labelled with its unit (work item 2798, "containers" below). Never prod jobs (HEAVY_GOV_EXEMPT_PRIOS, default prod), holds, Colab jobs, or jobs of an older heavy (they do
  not mark their slot "gov"). Candidates, lowest rank first (heavy.rank), then the newest:
  - memory or swap reason: every job.
  - IO pressure or a saturated disk (work item 2724): only a job that causes it in a real share, as measured in the
    last minute (heavy_use.causes): on the busy disk io_mbs (5 MB/s), or its tasks wait for a disk io_stall_pct (10 %)
    of the time (seeks), or its containers do io_share_pct (15 %) of the IOs. --disk alone is no reason, and a job
    with little IO is never paused for IO, also when no disk explains the pressure.
- Resume: one job per settle_s, each paused at least min_pause_s (120 s), the highest rank first, then the first
  paused; the order skips the jobs that may not resume yet. A job may resume when one of these is true:
  - the node is calm (every number below its resume level for resume_hold_s);
  - memory and swap are calm for resume_hold_s, and the job does not use the disks that are still busy (#2723);
  - it was paused only for IO, and the pressure did not fall by fall_pct (25 %) from its mean in the minute before the
    pause: the pause was useless (#2724);
  - it is paused for max_pause_s (15 min): no job starves (#2724).
  Never while the node really swaps (memory or swap over the maximum in the last resume_hold_s): a job then stays
  paused.
  After a useless pause or max_pause_s the job is not paused for IO for cooldown_s (30 min), after another resume for
  min_run_s (5 min). Memory and swap reasons pause it at any time.
  A paused job of an older heavy knows none of these rules. After max_pause_s a newer heavy thaws it (rescue) and keeps
  its record, marked "thawed", for cooldown_s: the older heavy does not pause a job that has a record.
  heavy thaws its scope and continues its containers before every stop (also `heavy stop`, a yield and the end of the
  job). A paused job does not time out: --max-wait applies only to the wait before the start.
- Containers (work item 2798): not `docker pause`. When a process waits for IO (state D) for over 10 s, the pause
  fails, but cgroup.freeze stays 1 and docker says Paused=false. Then docker unpause, pause, exec, update and SIGCONT
  do not thaw it (tests 12-30); only root or a kill can. SIGSTOP has no such state, and SIGCONT also clears a stop
  that waits. `docker kill --signal` reaches only PID 1, so `docker exec` sends the signal to all other processes
  (kill -1). Never kill -1 in a container that shares the PID namespace of the host or of another container: only its
  PID 1 gets the signal. The ids are in the record ("ctrs") before the first signal, so another heavy or the check can
  continue them after a crash. The resume reads the process states from /proc; a container that does not continue goes
  into "stuck" in governor.json and is tried again by its heavy and by check_containers (the self-heal loop).
  Only containers that heavy stopped get SIGCONT; a container that someone paused with docker stays paused.
- "watch" in governor.json (_watch): for each number since when it is over, and when it was last not calm after it was
  over ("hot": swap between its two levels does not count while only a disk was over).
- Yield of a disk (work item 2996, Gov.yield_step; the rules are in harness/heavy_io.py): a --prio low job also pauses
  while a job of a higher priority waits for its disk. This pause needs no "over" and no cooldown: on 01-01 a low job
  did 31 MB/s on the HDD for 100 min, because its pauses "did not help" (IO pressure is machine-wide) and because a disk
  between 70 % and 90 % busy keeps the node "over" but is no reason for a pause. Its record has "yield": the disk, and
  only its own heavy resumes it, after heavy_io.YIELD_PAUSE_S at the latest.
- Admission: a job that is not prod or a hold does not start while memory or swap is over or not calm again. While only
  a disk is busy, only the jobs that declare that disk (--disk) wait, at most max_pause_s.
- GPU memory (#2757): a paused GPU job keeps its GPU memory. The GPU scheduler stops and requeues a paused --resumable
  job when another job waits for that memory (heavy_gpu.paused_preempt). It starts again only when the node is calm.
- Log: data/heavy/governor.jsonl (over, calm, pause, resume, with the numbers; gpu_idle, gpu_busy: the GPU is idle while
  a GPU job is paused). `heavy status` shows the profile, the numbers, the reasons, the paused jobs and why each one is
  still paused, and the idle GPU.
- governor.json is shared with heavy processes that run older code: add keys, do not change the meaning of a key.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import config, heavy, heavy_use, pressure

STALE_S = 300.0  # counters older than this are not used for a rate (nobody polled)
GAP_S = 30.0  # "holds" starts again when no reading was seen for longer than this (or 3 sample_s)
HIST_S = 300.0  # the readings kept for the effect of a pause
EFFECT_S = 60.0  # avg60 shows a pause only after this long; also the time before the pause that it is compared with
GPU_IDLE_PCT = 5.0
GPU_IDLE_LOG_S = 60.0  # log the idle GPU after this long
DOCKER_S = 20.0  # timeout of one docker command for a pause or a resume
STUCK_RETRY_S = 30.0  # a container that did not continue is tried again after this; doubled each time, max 10 min
STUCK_ALERT_S = 600.0
FROZEN_S = 110.0  # work item 2798: report a container that is frozen without a pause and uses no CPU for this long
                  # (the self-heal loop looks each 120 s: the report comes after 2 to 4 min)


def state_path() -> Path:
    return heavy.DIR / "governor.json"


def log_path() -> Path:
    return heavy.DIR / "governor.jsonl"


# ------------------------------------------------------------- settings
def mode() -> str:
    v = heavy.override("HEAVY_PROFILE")
    if v is None:
        v = os.environ.get("HEAVY_PROFILE")
    m = (v if v is not None else config.HEAVY_PROFILE).strip().lower()
    return m if m in pressure.MODES else pressure.DEFAULT_PROFILE


def profile() -> dict[str, float]:
    return pressure.profile(get=lambda k: heavy.setting(f"HEAVY_GOV_{k.upper()}"))


def exempt(job: dict) -> bool:
    """Never paused and never kept waiting: prod (HEAVY_GOV_EXEMPT_PRIOS) and holds."""
    prios = {p.strip() for p in (os.environ.get("HEAVY_GOV_EXEMPT_PRIOS") or "prod").split(",") if p.strip()}
    return (job.get("prio") or "normal") in prios or heavy.is_prod(job) or \
        str(job.get("name") or "").startswith("hold:")


def device_of(disk: str | None) -> str | None:
    """The /sys/block name of a heavy disk name (HEAVY_DISK_DEVICES), e.g. hdd -> sda."""
    if not disk:
        return None
    from . import heavy_io
    return heavy_io.devices().get(disk, disk)


# ------------------------------------------------------------- shared state
class _lock:
    """governor.lock. Reentrant: heavy's signal handler (stop, then Gov.thaw) can run while Gov.step holds the lock."""
    owner: int | None = None

    def __enter__(self):
        self.nested = _lock.owner == threading.get_ident()
        if self.nested:
            return self
        heavy.DIR.mkdir(parents=True, exist_ok=True)
        self.fd = os.open(heavy.DIR / "governor.lock", os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        _lock.owner = threading.get_ident()
        return self

    def __exit__(self, *exc):
        if self.nested:
            return
        _lock.owner = None
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)


def load() -> dict:
    try:
        st = json.loads(state_path().read_text())
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(st: dict) -> None:
    tmp = state_path().with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(st))
        os.replace(tmp, state_path())
    except OSError:
        pass


def log(event: str, **kw) -> None:
    try:
        heavy.DIR.mkdir(parents=True, exist_ok=True)
        with log_path().open("a") as f:
            f.write(json.dumps({"ts": round(time.time(), 1), "event": event, "profile": mode(), **kw}) + "\n")
    except OSError:
        pass


def _alive(pid) -> bool:
    try:
        return b"heavy" in Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except (OSError, TypeError, ValueError):
        return False


def _by_key(reasons: list[dict]) -> dict[str, dict]:
    """The reasons by key: mem, swap, io, disk:<name>."""
    return {f"disk:{r['disk']}" if r["kind"] == "disk" else r["kind"]: r for r in reasons}


def _watch(st: dict, p: dict) -> None:
    """st["watch"] (work item 2724): {"t": the last reading, "from": the first one, "over": {key: over since}, "hot":
    {key: last not calm, for a key that was over}, "hist": [[t, io_psi, mem_psi, swap_mbs, {disk: await_ms}]]}. A
    reading by a heavy process with older code is noted by the next poll of a new one; after a gap all starts again."""
    n = st.get("numbers") or {}
    t = n.get("t")
    w = st.get("watch") or {}
    if t is None or w.get("t") == t:
        return
    if not w or not 0 <= t - w["t"] <= max(GAP_S, 3 * p["sample_s"]):
        w = {"from": t, "over": {}, "hot": {}, "hist": []}
    over, busy = _by_key(pressure.over_reasons(n, p)), _by_key(pressure.not_calm(n, p))
    hot = {k: x for k, x in w["hot"].items() if t - x < p["resume_hold_s"]}
    io = "io" in over or "io" in hot
    for k in set(over) | set(busy):
        if k in over or k in hot or (io and k.startswith("disk:")):  # a busy disk explains the IO pressure
            hot[k] = t
    disks = {d: x["await_ms"] if x["busy"] >= p["disk_busy_resume"] else 0.0 for d, x in n.get("disks", {}).items()}
    hist = [r for r in w["hist"] if t - r[0] <= HIST_S]
    hist.append([t, n.get("io_psi"), n.get("mem_psi"), n.get("swap_mbs"), disks])
    st["watch"] = {"t": t, "from": w["from"], "over": {k: w["over"].get(k, t) for k in over}, "hot": hot, "hist": hist}


def _left(st: dict, p: dict) -> dict[str, float]:
    """{key: s until it was calm for resume_hold_s} of the numbers that were over and are not calm for that long yet."""
    w = st.get("watch") or {}
    left = {k: p["resume_hold_s"] - (w["t"] - t) for k, t in (w.get("hot") or {}).items()}
    return {k: s for k, s in left.items() if s > 0}


def active_reasons(st: dict, p: dict) -> list[dict]:
    """The reasons that hold for over_hold_s each: a short swap spike is no reason while only a disk is over."""
    w = st.get("watch") or {}
    over = _by_key(pressure.over_reasons(st.get("numbers") or {}, p))
    since = w.get("over") or {}
    return [r for k, r in over.items() if k in since and w["t"] - since[k] >= p["over_hold_s"]]


def busy_disks(st: dict, p: dict) -> set[str] | None:
    """The disks that explain the IO load now or in the last resume_hold_s (None: no disk explains it)."""
    return {k[5:] for k in _left(st, p) if k.startswith("disk:")} or None


def thrash(st: dict, p: dict) -> str | None:
    """Memory or swap over its maximum in the last resume_hold_s: no job resumes into this."""
    w = st.get("watch") or {}
    for t, _io, mem, swap, _d in reversed(w.get("hist") or []):
        if w["t"] - t >= p["resume_hold_s"]:
            break
        if (swap or 0) > p["swap_mbs_max"] or (mem or 0) > p["mem_psi_max"]:
            return (f"the node thrashes (memory pressure {mem or 0:.0f} %, swap {swap or 0:.0f} MB/s, "
                    f"{w['t'] - t:.0f} s ago)")
    return None


def _iops(st: dict) -> dict[str, float]:
    return {d: x.get("iops", 0.0) for d, x in ((st.get("numbers") or {}).get("disks") or {}).items()}


def _means(st: dict, keys, t0: float, t1: float) -> dict[str, float]:
    """The mean of each IO key (io: PSI, disk:<name>: await) over the readings of t0..t1 (at least 3)."""
    rows = [r for r in (st.get("watch") or {}).get("hist") or [] if t0 <= r[0] <= t1]
    if len(rows) < 3:
        return {}
    return {k: sum((r[1] if k == "io" else r[4].get(k[5:])) or 0.0 for r in rows) / len(rows) for k in keys}


def useless(rec: dict, st: dict, p: dict) -> str | None:
    """Why the pause does not help (None: it helps, not known yet, or not paused only for IO)."""
    base, since = rec.get("base") or {}, float(rec.get("since") or 0)
    if rec.get("mem", True) or not base:
        return None
    after = _means(st, base, since + EFFECT_S, float("inf"))
    if not after:
        return None
    for k, b in base.items():
        if after[k] <= b * (1 - p["fall_pct"] / 100) or \
                after[k] < (p["io_psi_resume"] if k == "io" else p["disk_await_resume_ms"]):
            return None
    return "the pause does not lower the pressure: " + ", ".join(
        f"IO pressure {b:.0f} -> {after[k]:.0f} %" if k == "io" else f"disk {k[5:]} await {b:.0f} -> {after[k]:.0f} ms"
        for k, b in base.items())


def _refresh(st: dict, p: dict, now: float, sampler, sleep) -> dict:
    """New numbers and hysteresis when the last reading is older than sample_s (changes st; under the lock)."""
    last = (st.get("numbers") or {}).get("t", 0)
    if now - last < p["sample_s"] and st.get("numbers"):
        _watch(st, p)  # the reading may come from a heavy process with older code
        return st
    prev = st.get("sample")
    cur = sampler()
    if not prev or cur["t"] - prev["t"] > STALE_S or cur["t"] - prev["t"] < 1:
        if prev and cur["t"] - prev["t"] > STALE_S:
            st["track"] = {}  # the hysteresis state is as old as the counters
        prev = cur
        sleep(1.0)
        cur = sampler()
    n = pressure.numbers(prev, cur)
    old = st.get("track") or {}
    tr = pressure.track(old, n, p, now)
    if bool(tr.get("over")) != bool(old.get("over")):
        log("over" if tr.get("over") else "calm", reasons=[r["text"] for r in tr["reasons"] or tr["busy"]],
            numbers=n)
    st.update(sample=cur, numbers=n, track=tr)
    _watch(st, p)
    _drop_gone(st)
    paused = st.get("paused") or {}
    for unit in [u for u, j in paused.items() if j.get("thawed") and now - j["thawed"] >= p["cooldown_s"]]:
        paused.pop(unit)  # a job of older code that rescue() thawed: the governor may pause it again
    st["nopause"] = {u: x for u, x in (st.get("nopause") or {}).items() if x.get("until", 0) > now}
    st["paused"] = paused
    return st


def _drop_gone(st: dict) -> list[str]:
    """Thaw each paused job whose heavy process ended hard and drop its record (changes st; under the lock)."""
    paused = st.get("paused") or {}
    gone = [u for u, j in paused.items() if not _alive(j.get("pid"))]
    for unit in gone:
        thaw_unit(unit, st)
        paused.pop(unit)
        log("gone", unit=unit)
    return gone


def refresh(now: float | None = None, sampler=pressure.sample, sleep=time.sleep) -> dict:
    """The governor state with fresh numbers (one reading per sample_s for all heavy processes)."""
    with _lock():
        st = _refresh(load(), profile(), time.time() if now is None else now, sampler, sleep)
        _save(st)
    return st


# ------------------------------------------------------------- who pauses
def candidates(held: list[dict], st: dict, p: dict | None = None, now: float | None = None) -> list[dict]:
    """The running jobs the governor may pause now, the first one first. For an IO reason, only the jobs that cause it
    ("gov_io": the measured use that a heavy with work item 2724 writes to its slot)."""
    p = p or profile()
    now = time.time() if now is None else now
    paused, nopause = st.get("paused") or {}, st.get("nopause") or {}
    kinds = {r["kind"] for r in active_reasons(st, p)}
    if not kinds:
        return []
    mem, devs, iops = bool(kinds & {"mem", "swap"}), busy_disks(st, p), _iops(st)
    out = []
    for h in held:
        unit = str(h.get("unit") or "")
        if not h.get("gov") or not heavy._JOB_UNIT.fullmatch(unit) or unit in paused or exempt(h) \
                or str(h.get("slot", "")).startswith("colab."):
            continue
        if not mem and ((nopause.get(unit) or {}).get("until", 0) > now or not h.get("gov_io")
                        or not heavy_use.causes(h["gov_io"], devs, iops, p)):
            continue
        out.append(h)
    return sorted(out, key=lambda h: (heavy.rank(h), -float(h.get("since") or 0)))


def resume_order(st: dict) -> list[str]:
    paused = st.get("paused") or {}
    return sorted((u for u in paused if not paused[u].get("thawed")),
                  key=lambda u: (-heavy.rank(paused[u]), paused[u].get("since", 0)))


def _old(rec: dict) -> bool:
    """A record of a heavy that runs code from before work item 2724."""
    return "mem" not in rec


def _io_wait(rec: dict, st: dict, p: dict) -> str | None:
    """Why the paused job must wait for the busy disks (None: it does not use them)."""
    left = _left(st, p)
    devs = busy_disks(st, p)
    if not devs and "io" not in left:
        return None
    if rec.get("io"):
        return heavy_use.causes(rec["io"], devs, _iops(st), p)
    if rec.get("disk") and (devs is None or device_of(rec["disk"]) in devs):
        return f"it declares disk {device_of(rec['disk'])} and its use before the pause is not known"
    return None


def resume_rule(unit: str, st: dict, p: dict, now: float) -> tuple[bool, str]:
    """(may the paused job resume, why or why not). The order of the jobs and settle_s are not checked here."""
    tr, rec = st.get("track") or {}, (st.get("paused") or {})[unit]
    if rec.get("thawed"):
        return False, "it runs: a newer heavy thawed it"
    if rec.get("yield"):  # work item 2996: Gov.yield_step of its own heavy resumes it
        from . import heavy_io
        left = heavy_io.YIELD_PAUSE_S - (now - float(rec.get("since") or now))
        return False, f"it yields the {rec['yield']} disk; it runs again in {max(0.0, left):.0f} s at the latest"
    age = now - float(rec.get("since") or now)
    if age < p["min_pause_s"]:
        return False, f"min pause ({p['min_pause_s'] - age:.0f} s left)"
    if not tr.get("over"):
        return True, "the node is calm"
    w = st.get("watch") or {}
    if not w or w["t"] - w["from"] < p["resume_hold_s"]:
        return False, f"over: the readings do not cover the last {p['resume_hold_s']:.0f} s yet"
    bad = thrash(st, p)
    if bad:
        return False, f"over: {bad}"
    if age >= p["max_pause_s"]:
        return True, f"it is paused for {p['max_pause_s'] / 60:.0f} min, the longest pause"
    limit = f"it resumes in {p['max_pause_s'] - age:.0f} s at the latest"
    if _old(rec):
        return False, f"over: its heavy runs code from before work item 2724; {limit}, if the node does not swap"
    why = useless(rec, st, p)
    if why:
        return True, why
    left = _left(st, p)
    names = {"mem": "memory pressure", "swap": "swap"}
    wait = [f"{names[k]} (calm in {left[k]:.0f} s at the earliest)" for k in names if k in left]
    if wait:
        return False, f"over: {', '.join(wait)}; {limit}"
    why = _io_wait(rec, st, p)
    if why:
        return False, f"over: {why}; {limit}"
    return True, "only disks that it does not use in a real share are busy"


def resume_block(unit: str, st: dict, p: dict, now: float) -> str | None:
    """Why the paused job may not resume yet (None: it may, in resume_order)."""
    ok, why = resume_rule(unit, st, p, now)
    return None if ok else why


def _next(st: dict, p: dict, now: float) -> str | None:
    return next((u for u in resume_order(st) if resume_rule(u, st, p, now)[0]), None)


def no_pause_s(unit: str, st: dict, p: dict, now: float) -> float:
    """How long the job is not paused for IO after its resume now."""
    rec = st["paused"][unit]
    long = now - float(rec.get("since") or now) >= p["max_pause_s"] or useless(rec, st, p)
    return p["cooldown_s"] if long else p["min_run_s"]


def decide(unit: str, st: dict, held: list[dict], p: dict, now: float) -> tuple[str | None, str]:
    """("pause" | "resume" | None, why) for the job unit (pure; the caller holds the lock)."""
    if now - float(st.get("last_action") or 0) < p["settle_s"]:
        return None, "settle"
    if unit in (st.get("paused") or {}):
        ok, why = resume_rule(unit, st, p, now)
        if not ok:
            return None, why
        if _next(st, p, now) == unit:
            return "resume", f"{why}; {pressure.summary(st.get('numbers'))}"
        return None, "another job resumes first"
    reasons = active_reasons(st, p)
    if not (st.get("track") or {}).get("over") or not reasons:
        return None, "not over"
    cands = candidates(held, st, p, now)
    if cands and cands[0].get("unit") == unit:
        why = "; ".join(r["text"] for r in reasons)
        if not {r["kind"] for r in reasons} & {"mem", "swap"}:
            why += "; " + str(heavy_use.causes(cands[0]["gov_io"], busy_disks(st, p), _iops(st), p))
        return "pause", why
    return None, "another job pauses first" if cands else "no candidate"


def rescue(st: dict, p: dict, now: float) -> str | None:
    """Thaw one paused job of an older heavy after max_pause_s (under the lock): its own code waits until the whole node
    is calm, which can take hours. Its record stays ("thawed"), else the older code pauses it again at once."""
    if now - float(st.get("last_action") or 0) < p["settle_s"] or not (st.get("track") or {}).get("over"):
        return None  # calm: the older heavy resumes it
    unit = _next(st, p, now)
    if unit is None or not _old(st["paused"][unit]):
        return None
    rec = st["paused"][unit]
    thaw_unit(unit, st)
    rec["thawed"] = st["last_action"] = now
    why = f"it was paused for {p['max_pause_s'] / 60:.0f} min or more, the longest pause; thawed by a newer heavy"
    log("resume", unit=unit, why=why, by=os.getpid(), paused_s=round(now - float(rec.get("since") or now)),
        numbers=st.get("numbers"))
    return unit


# ------------------------------------------------------------- an idle GPU while a GPU job is paused
def paused_gpu(st: dict) -> list[str]:
    return [u for u, j in (st.get("paused") or {}).items()
            if u.removeprefix("heavy-").rsplit("-", 1)[0] in heavy.GPU_CLASSES and not j.get("thawed")]


def _note_gpu(st: dict, util: float | None, now: float) -> None:
    """st["gpu_idle"] = {"since", "logged"} while the GPU is idle and a GPU job is paused; one log line at each end."""
    units, idle = paused_gpu(st), st.get("gpu_idle")
    if units and util is None:
        return
    if units and util <= GPU_IDLE_PCT:
        idle = st["gpu_idle"] = idle or {"since": now, "logged": False}
        if not idle["logged"] and now - idle["since"] >= GPU_IDLE_LOG_S:
            idle["logged"] = True
            log("gpu_idle", units=units, util=util, why=[st["paused"][u].get("why") for u in units])
    elif idle:
        st["gpu_idle"] = None
        if idle["logged"]:
            log("gpu_busy", idle_s=round(now - idle["since"]), util=util, paused=units)


# ------------------------------------------------------------- freeze and thaw
def _scope_dirs(unit: str) -> list[Path]:
    return list(heavy.CGROUP_ROOT.glob(f"user.slice/user-*.slice/user@*.service/app.slice/{unit}.scope"))


def _docker(*args: str) -> tuple[int, str]:
    """(exit code, output or error) of a docker command; -1: no docker, or a timeout. Never raises."""
    if not shutil.which("docker"):
        return -1, "no docker"
    try:
        r = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=DOCKER_S)
        return r.returncode, (r.stdout if r.returncode == 0 else r.stderr or r.stdout).strip()
    except (OSError, subprocess.SubprocessError) as e:
        return -1, str(e)[:200]


def _running(unit: str) -> list[str]:
    """The full ids of the containers labelled heavy.unit=<unit> that run (not one that someone paused)."""
    rc, out = _docker("ps", "-q", "--no-trunc", "--filter", f"label=heavy.unit={unit}", "--filter", "status=running")
    return out.split() if rc == 0 else []


def _ctr_cgroup(cid: str) -> Path:
    return heavy.CGROUP_ROOT / f"system.slice/docker-{cid}.scope"


def _states(cid: str, proc: Path = Path("/proc")) -> list[str] | None:
    """The state letter of each process of the container (None: the container does not run)."""
    cg = _ctr_cgroup(cid)
    if not cg.is_dir():
        return None
    out = []
    for f in cg.rglob("cgroup.procs"):
        try:
            pids = f.read_text().split()
        except OSError:
            continue
        for pid in pids:
            try:
                out.append((proc / pid / "stat").read_text().rsplit(")", 1)[1].split()[0])
            except (OSError, IndexError):
                pass
    return out


def _signal_ctr(cid: str, sig: str, user: str | None = None) -> str | None:
    """STOP or CONT to all processes of the container. None: sent to all; else what failed."""
    rc, pid_mode = _docker("inspect", "-f", "{{.HostConfig.PidMode}}", cid)
    if rc:
        return f"docker inspect: {pid_mode}"
    errs = []

    def first() -> None:
        rc, out = _docker("kill", "--signal", sig, cid)
        if rc:
            errs.append(f"docker kill: {out}")

    def others() -> None:
        if pid_mode not in ("", "private"):  # kill -1 would reach the processes of the host or of another container
            errs.append(f"PID namespace {pid_mode}: only PID 1 gets the signal")
            return
        rc, out = _docker("exec", *(["--user", user] if user else []), cid, "sh", "-c", f"kill -{sig} -1")
        if rc and "no such process" not in out.lower():  # PID 1 is the only process
            errs.append(f"docker exec: {out or rc}")

    for send in (first, others) if sig == "STOP" else (others, first):
        send()
    return "; ".join(errs)[:300] or None


def _stop_ctr(cid: str) -> str | None:
    """SIGSTOP of the whole container. None: all processes stopped; else why some still run: the caller continues it."""
    err = None
    for user in (None, None, "0"):  # again: a process can fork between the signals; "0": processes of other users
        err = _signal_ctr(cid, "STOP", user)
        if not any(s in "RS" for s in _states(cid) or []):  # D: it stops when its IO ends
            return None
    return err or "some processes still run"


def _cont_ctr(cid: str) -> str | None:
    """SIGCONT of the whole container, then a look at the process states. None: it runs (or it is gone)."""
    err = None
    for user in (None, "0"):
        if _states(cid) is None:
            return None
        err = _signal_ctr(cid, "CONT", user)
        states = _states(cid)
        if states is None or not ("T" in states or (err and "D" in states)):  # D: a stop can wait for the end of its IO
            return None
    return err or "some processes are still stopped"


def _cont_ctrs(st: dict, unit: str, ids) -> None:
    """Continue the containers; st["stuck"] keeps those that do not run (changes st; the caller saves it)."""
    stuck, now = st.setdefault("stuck", {}), time.time()
    for cid in ids:
        err = _cont_ctr(cid)
        old = stuck.pop(cid, None)
        if err:
            n = (old or {}).get("tries", 0) + 1
            stuck[cid] = {"unit": unit, "since": (old or {}).get("since", now), "t": now, "tries": n, "err": err}
            log("thaw_failed", unit=unit, container=cid[:12], tries=n, why=err)
        elif old:
            log("thaw_repaired", unit=unit, container=cid[:12], after_s=round(now - old["since"]))


def repair_stuck(unit: str | None = None) -> None:
    """Try the containers again that did not continue at a resume (of one unit, or all). Under the lock: the job must
    not be paused again meanwhile."""
    def due(st: dict) -> list[tuple[str, dict]]:
        now = time.time()
        return [(c, x) for c, x in (st.get("stuck") or {}).items() if unit in (None, x["unit"])
                and now - x["t"] >= min(600.0, STUCK_RETRY_S * 2 ** min(x["tries"] - 1, 10))]
    if not due(load()):
        return
    with _lock():
        st = load()
        for cid, x in due(st):
            _cont_ctrs(st, x["unit"], [cid])
        _save(st)


def thaw_unit(unit: str, st: dict | None = None) -> None:
    """Thaw a heavy scope (by its name heavy-<class>-<pid>, never a unit found by a pid lookup) and continue the
    containers that heavy stopped. For heavy._stop_unit (st None): a frozen scope does not handle SIGTERM."""
    if not heavy._JOB_UNIT.fullmatch(unit):
        return
    for cg in _scope_dirs(unit):
        try:
            if (cg / "cgroup.freeze").read_text().strip() == "1":
                (cg / "cgroup.freeze").write_text("0")
        except OSError:
            pass
    st = load() if st is None else st
    rec = (st.get("paused") or {}).get(unit) or {}
    if rec and "ctrs" not in rec:  # a heavy with code from before work item 2798 used docker pause
        rc, out = _docker("ps", "-q", "--filter", f"label=heavy.unit={unit}", "--filter", "status=paused")
        if rc == 0 and out:
            rc, out = _docker("unpause", *out.split())
            if rc:
                log("thaw_failed", unit=unit, why=f"docker unpause: {out[:300]}")
    stuck = [c for c, x in (st.get("stuck") or {}).items() if x["unit"] == unit]
    _cont_ctrs(st, unit, dict.fromkeys([*(rec.get("ctrs") or []), *stuck]))


def _frozen() -> list[str]:
    """The ids of the running containers with cgroup.freeze = 1 (paused by docker, or left frozen)."""
    out = []
    for f in heavy.CGROUP_ROOT.glob("system.slice/docker-*.scope/cgroup.freeze"):
        try:
            if f.read_text().strip() == "1":
                out.append(f.parent.name.removeprefix("docker-").removesuffix(".scope"))
        except OSError:
            pass
    return out


def _cpu(cid: str) -> int | None:
    """The CPU time of the container so far, in us."""
    try:
        text = (_ctr_cgroup(cid) / "cpu.stat").read_text()
        return int(dict(x.split() for x in text.splitlines())["usage_usec"])
    except (OSError, ValueError, KeyError):
        return None


def check_containers(seen: dict, now: float | None = None) -> list[dict]:
    """The regular check (selfheal.run, work item 2798). It continues the containers of a heavy that ended hard and
    those that did not continue at a resume. Returns {cid, name, unit, text} for each new problem that needs a person or an agent: a
    container that still does not continue, or one that is frozen and uses no CPU while neither docker nor the governor
    pauses it (no docker command can thaw it). seen: {id: {"since", "told", "cpu"}}, kept by the caller."""
    now = time.time() if now is None else now
    if any(not _alive(j.get("pid")) for j in (load().get("paused") or {}).values()):
        with _lock():
            st = load()
            _drop_gone(st)
            _save(st)
    repair_stuck()
    st, out = load(), []
    stuck = {c: x for c, x in (st.get("stuck") or {}).items() if now - x["since"] >= STUCK_ALERT_S}
    frozen = _frozen()
    for cid in [c for c in seen if c not in frozen and c not in stuck]:
        if seen.pop(cid)["told"]:
            log("container_ok", container=cid[:12])
    for cid in dict.fromkeys([*frozen, *stuck]):
        cpu = _cpu(cid)
        s = seen.setdefault(cid, {"since": now, "told": False, "cpu": cpu})
        if s["cpu"] != cpu:  # it ran since the last look (a short freeze by docker exec or update)
            s.update(since=now, cpu=cpu)
        if s["told"] or (cid not in stuck and now - s["since"] < FROZEN_S):
            continue
        rc, info = _docker("inspect", "-f", '{{.State.Paused}} {{.Name}} {{index .Config.Labels "heavy.unit"}}', cid)
        if rc:
            continue  # it ended, or docker does not answer: the next check looks again
        paused, name, unit = (info.split() + [""])[:3]
        name = name.lstrip("/")
        if paused == "true":  # someone paused it on purpose
            s["since"] = now
            continue
        rec = (st.get("paused") or {}).get(unit)
        if cid not in stuck and rec and not rec.get("thawed"):
            s["since"] = now  # the governor keeps this job paused now
            continue
        s["told"] = True
        who = f"container {name} ({cid[:12]}{', heavy job ' + unit if unit else ''})"
        if cid in frozen:
            why = f"cgroup.freeze is 1 for {(now - s['since']) / 60:.0f} min or more and it uses no CPU, but it is not paused"
            text = (f"{who} hangs: {why}. No docker command can thaw it (#2798). Root can: `echo 0 | sudo tee "
                    f"{_ctr_cgroup(cid)}/cgroup.freeze`. Or `docker kill {name}` ends it, and its work is lost.")
        else:
            why = f"SIGCONT failed {stuck[cid]['tries']} times: {stuck[cid].get('err')}"
            text = (f"{who} is still stopped after the resume of its job: {why}. heavy tries again (#2798).")
        log("container_hangs", container=cid[:12], name=name, unit=unit or None, why=why)
        out.append({"cid": cid, "name": name, "unit": unit, "text": text})
    return out


class Gov:
    """The governor part of one running job: called from heavy's poll loop."""

    def __init__(self, unit: str, info: dict, thr=None):
        from . import heavy_io
        self.unit, self.info, self.thr = unit, info, thr
        self.paused = False
        self.cg: Path | None = None
        self.meter = heavy_io.Meter()
        self.use = heavy_use.Use()
        self.io: dict | None = None  # the measured disk use (heavy_use.Use.step)
        self.ctrs: list[str] = []
        # work item 2996: the disk share now, since when a waiter wants the disk, paused for it, the last resume
        self.share: float | None = None
        self.said: tuple = ()
        self.wanted: float | None = None
        self.yielding = False
        self.since = self.ran_since = 0.0

    def _freeze(self, on: bool) -> bool:
        if self.cg is None:
            return False
        try:
            (self.cg / "cgroup.freeze").write_text("1" if on else "0")
            return True
        except OSError:
            return False

    def step(self, pid: int, slot=None, ctrs: dict | None = None, now: float | None = None) -> None:
        """One poll: measure (shared), then pause or resume this job if it is its turn."""
        from . import heavy_io
        if not self.paused:
            repair_stuck(self.unit)  # work item 2798: a container that did not continue at the last resume
        m = mode()
        if m == "off":
            if self.paused:
                self.thaw("HEAVY_PROFILE off")
            return
        if self.yielding:
            return  # work item 2996: yield_step resumes it
        if self.cg is None:
            self.cg = heavy_io.scope_cgroup(pid, self.unit)
        if self.thr is None and self.cg is not None and not self.paused:  # a job without --disk: its IO rate
            ctr = sum(c.get("read", 0) + c.get("written", 0) for c in (ctrs or {}).values())
            rate = self.meter.rate(heavy_io.scope_bytes(self.cg), ctr)
            if rate is not None and slot is not None:
                slot.update({"gov_io_mbs": round(rate, 1)})
        p = profile()
        if self.cg is not None and not self.paused:
            self.io = self.use.step(self.cg, list(ctrs or {}), p["io_mbs"] / 2, p["io_stall_pct"] / 2)
            if slot is not None:
                slot.update({"gov_io": self.io})
        util = heavy.gpu_util() if paused_gpu(load()) else None  # not under the lock: nvidia-smi can be slow
        with _lock():
            now = time.time() if now is None else now
            st = _refresh(load(), p, now, pressure.sample, time.sleep)
            _note_gpu(st, util, now)
            held = heavy.holders()
            act, why = decide(self.unit, st, held, p, now)
            if act == "pause" and m == "compute-bound" and self.cg is not None and self._freeze(True):
                kinds = {r["kind"] for r in active_reasons(st, p)}
                st["last_action"] = now
                # work item 2724: paused for memory or swap (also), and the IO numbers before the pause
                self._stopped(st, held, why, now, mem=bool(kinds & {"mem", "swap"}),
                              base=_means(st, [k for k in _by_key(active_reasons(st, p)) if k not in ("mem", "swap")],
                                          st["numbers"]["t"] - EFFECT_S, st["numbers"]["t"]))
                print(f"heavy: PAUSED (cgroup.freeze, SIGSTOP of its containers) by the {m} profile: {why}; it resumes when the node is calm, "
                      f"when the pause does not help, or after {p['max_pause_s'] / 60:.0f} min if the node does not "
                      f"swap (work items 2676, 2724)",
                      file=sys.stderr, flush=True)
                if slot is not None:
                    slot.update({"gov_paused": now, "gov_why": why})
            elif act == "pause" and m == "shadow":
                st["last_action"] = now
                log("pause", unit=self.unit, why=why, shadow=True, numbers=st.get("numbers"))
            elif act == "resume":
                since = float((st.get("paused") or {}).get(self.unit, {}).get("since") or now)
                st.setdefault("nopause", {})[self.unit] = {"until": now + no_pause_s(self.unit, st, p, now)}
                self._thaw_now(st)
                st["paused"].pop(self.unit, None)
                st["last_action"] = now
                log("resume", unit=self.unit, why=why, paused_s=round(now - since), numbers=st.get("numbers"))
                print(f"heavy: RESUMED after {now - since:.0f} s paused: {why} (work item 2676)",
                      file=sys.stderr, flush=True)
                if slot is not None:
                    slot.update({"gov_paused": None, "gov_why": None})
            elif m == "compute-bound":
                rescue(st, p, now)
            _save(st)

    def _stopped(self, st: dict, held: list[dict], why: str, now: float, **rec) -> None:
        """The scope is frozen: write the record (with the keys rec) and stop the containers (under the lock)."""
        self.paused = True
        self.ctrs = _running(self.unit)
        for cid in self.ctrs:
            (st.get("stuck") or {}).pop(cid, None)  # stopped on purpose again
        me = next((h for h in held if h.get("unit") == self.unit), {})
        rate = me.get("gov_io_mbs") if me.get("gov_io_mbs") is not None else me.get("io_mbs")
        st.setdefault("paused", {})[self.unit] = {
            "pid": os.getpid(), "since": now, "why": why, "prio": self.info.get("prio"),
            "first": self.info.get("first"), "who": self.info.get("who"),
            "name": self.info.get("name") or str(self.info.get("cmd", ""))[:80],
            "disk": self.info.get("disk"), "disk_none": bool(self.info.get("disk_none")),
            "io_mbs": rate, "io": me.get("gov_io"),  # before the pause: a frozen job reads 0
            **rec, "containers": len(self.ctrs), "ctrs": self.ctrs}
        _save(st)  # before the first signal: after a crash of this process the ids are known (#2798)
        errs = {}
        for cid in self.ctrs:
            if not self.paused:  # a signal handler stopped the job meanwhile
                break
            err = _stop_ctr(cid)
            if err:  # a known state: the whole container is stopped, or it runs
                errs[cid[:12]] = f"it runs on: {err}"
                _cont_ctrs(st, self.unit, [cid])
        log("pause", unit=self.unit, why=why, prio=self.info.get("prio"), who=self.info.get("who"),
            numbers=st.get("numbers"), containers=len(self.ctrs), io=me.get("gov_io"),
            **({"ctr_errors": errs} if errs else {}))

    def yield_step(self, slot=None, now: float | None = None) -> None:
        """One poll of a --prio low disk job (work item 2996): its share of the disk budget now, and the pause or the
        resume that keeps its mean IO at this share. The rules are in the docstring of heavy_io."""
        from . import heavy_io
        if self.thr is None or self.info.get("prio") != "low":
            return
        now = time.time() if now is None else now
        disk, full = self.thr.disk, self.thr.own
        old = full if self.share is None else self.share
        args = (disk, full, old, "low", os.getpid())
        share, w = heavy_io.yield_share(*args)
        if share > old:  # no admission between this check and the larger share in the slot file
            with heavy_io.lock(disk):
                share, w = heavy_io.yield_share(*args)
                self._say_share(slot, share, w)
        else:
            self._say_share(slot, share, w)
        self.wanted = (self.wanted or now) if w else None
        on = heavy_io.mode() == "on" and mode() == "compute-bound"
        if self.yielding:
            age = now - self.since
            if share >= full or age >= heavy_io.YIELD_PAUSE_S or not on:
                why = f"its share of the {disk} disk is {share:g} of {full:g} MB/s; " + (
                    "it runs again" if share >= full or not on else f"it runs for {self._run_s():.0f} s")
                with _lock():
                    st = load()
                    self._thaw_now(st)
                    self.ran_since = now
                    (st.get("paused") or {}).pop(self.unit, None)
                    _save(st)
                log("resume", unit=self.unit, why=why, paused_s=round(age))
                print(f"heavy: RESUMED after {age:.0f} s paused: {why} (work item 2996)", file=sys.stderr, flush=True)
                if slot is not None:
                    slot.update({"gov_paused": None, "gov_why": None})
            return
        if not on or self.paused or share >= full or self.cg is None or not self.io \
                or now - self.ran_since < self._run_s() \
                or not (self.thr.disk_busy or (w and now - self.wanted >= heavy_io.YIELD_AFTER_S)):
            return
        with _lock():
            st = load()
            use = heavy_use.causes(self.io, {device_of(disk)}, _iops(st), profile())
            if not use or not self._freeze(True):
                return
            why = f"{self.said[1]}; {use}"
            self.yielding, self.since = True, now
            self._stopped(st, heavy.holders(), why, now, mem=False, base={}, **{"yield": disk})
            _save(st)
        print(f"heavy: PAUSED (cgroup.freeze, SIGSTOP of its containers): {why}; it runs again after "
              f"{heavy_io.YIELD_PAUSE_S / 60:.0f} min at the latest (HEAVY_DISK_YIELD_MB, work item 2996)",
              file=sys.stderr, flush=True)
        if slot is not None:
            slot.update({"gov_paused": now, "gov_why": why})

    def _run_s(self) -> float:
        """How long the job runs after a pause of YIELD_PAUSE_S, so that its mean IO is its share now."""
        from . import heavy_io
        f = self.share / self.thr.own
        return heavy_io.YIELD_PAUSE_S * f / (1 - f) if f < 1 else 0.0

    def _say_share(self, slot, share: float, w: dict | None) -> None:
        """Write the share into the slot file when it changes: "io_mb" is the share that all heavy processes count."""
        self.share = share
        disk, full = self.thr.disk, self.thr.own
        why = None
        if w:
            why = (f"the {w.get('prio') or 'normal'} job {w.get('who')} ({w.get('name') or str(w.get('cmd', ''))[:50]}) "
                   f"waits for the {disk} disk")
        elif share < full:
            why = f"jobs that started meanwhile use the rest of the {disk} budget"
        if (share, why) == (self.said or (full, None)):
            return
        if (why is None) != (not self.said or self.said[1] is None):
            print(f"heavy: {disk} disk share {share:g} of {full:g} MB/s: {why or 'no job waits for the disk'} "
                  f"(HEAVY_DISK_YIELD_MB, work item 2996)", file=sys.stderr, flush=True)
        self.said = (share, why)
        if slot is not None:
            slot.update({"io_mb": share, "io_full": full if why else None, "io_yield": why})

    def _thaw_now(self, st: dict) -> None:
        self._freeze(False)
        self.paused = self.yielding = False
        self.ran_since = time.time()
        _cont_ctrs(st, self.unit, self.ctrs)
        self.use, self.io = heavy_use.Use(), None  # measure again: the paused time is not a rate

    def thaw(self, why: str = "the job stops") -> None:
        """Before a stop and at the end: thaw the scope and continue the containers; drop the state record."""
        if not self.paused:
            return
        self._freeze(False)  # also when the lock fails
        try:
            with _lock():
                st = load()
                self._thaw_now(st)
                rec = (st.get("paused") or {}).pop(self.unit, None)
                _save(st)
                if rec is not None:
                    log("resume", unit=self.unit, why=why, paused_s=round(time.time() - float(rec.get("since") or 0)))
        except OSError:
            if self.paused:
                self._thaw_now({})


# ------------------------------------------------------------- admission
_io_blocked: dict[str, float] = {}  # unit -> the first wait of this process for a busy disk


def admit(info: dict, force: bool = False, now: float | None = None) -> str | None:
    """Why the job must wait for the profile (None: it may start). Memory and swap: every job waits. A busy disk: only
    a job that declares it (--disk), for max_pause_s at most. A job that the GPU scheduler stopped while it was paused
    ("gov_requeued", #2757) waits for all of them: it caused the load, and a start loads its model again."""
    m = mode()
    if m != "compute-bound" or force or exempt(info):
        return None
    st, p = refresh(), profile()
    now = time.time() if now is None else now
    left = _left(st, p)
    r = {**_by_key(pressure.not_calm(st.get("numbers") or {}, p)),
         **_by_key(pressure.over_reasons(st.get("numbers") or {}, p))}
    unit = str(info.get("unit") or info.get("pid"))
    if info.get("gov_requeued"):  # #2757: stopped while it was paused: it waits for the whole profile, with no limit
        if not left:
            return None
        keys, who = list(left), "a job that was stopped while it was paused starts"
    elif "mem" in left or "swap" in left:
        keys, who = [k for k in ("mem", "swap") if k in left], "non-prod jobs start"
    else:
        dev, devs = device_of(info.get("disk")), busy_disks(st, p)
        if dev is None or not left or (devs is not None and dev not in devs):
            return None
        if now - _io_blocked.setdefault(unit, now) >= p["max_pause_s"]:
            return None  # load outside heavy must not stop disk jobs for hours
        keys = [k for k in left if k in ("io", f"disk:{dev}")]
        who = f"non-prod jobs with --disk {info['disk']} start after {p['max_pause_s'] / 60:.0f} min or"
    why = "; ".join(r[k]["text"] if k in r else f"{k} is calm for less than {p['resume_hold_s']:.0f} s" for k in keys)
    return (f"the node is over the {m} profile (work item 2676), {who} when it is calm (resume levels held "
            f"{p['resume_hold_s']:.0f} s); now: {why}")


def disk_not_calm(disk: str) -> str | None:
    """Why the heavy disk was not calm for the last resume_hold_s (None: it was), also with HEAVY_PROFILE off: the
    mean await (0 for a reading below the busy resume level) is at the resume level, or there are no readings for that
    long (work item 3007). The mean, not the peak: on 01-01 almost no minute of the HDD had no reading over 20 ms."""
    st, p, dev = refresh(), profile(), device_of(disk)
    w, hold = st.get("watch") or {}, p["resume_hold_s"]
    if not w or dev not in ((st.get("numbers") or {}).get("disks") or {}):
        return f"no reading of {dev}"
    if w["t"] - w["from"] < hold:
        return f"the readings do not cover the last {hold:.0f} s yet"
    ms = [r[4].get(dev) or 0.0 for r in w["hist"] if w["t"] - r[0] < hold]
    mean = sum(ms) / max(1, len(ms))
    if mean >= p["disk_await_resume_ms"]:
        return (f"{dev} mean await {mean:.0f} ms (readings at {p['disk_busy_resume']:g} % busy or more) in the last {hold:.0f} s "
                f"(calm below {p['disk_await_resume_ms']:g} ms)")
    return None


# ------------------------------------------------------------- status
def status_lines(st: dict | None = None) -> list[str]:
    m = mode()
    if m == "off":
        return ["pressure profile (work item 2676): off (HEAVY_PROFILE)"]
    st = refresh() if st is None else st
    tr = st.get("track") or {}
    state = "OVER: pauses the jobs that cause it" if tr.get("over") else "calm: jobs run"
    if not tr.get("over") and tr.get("reasons"):
        state = "calm, a reason holds since " + time.strftime("%H:%M:%S", time.localtime(tr.get("pending_since") or 0))
    out = [f"pressure profile (work item 2676, HEAVY_PROFILE {m}): {state}",
           f"  now: {pressure.summary(st.get('numbers'))}"]
    out += [f"  over: {r['text']}" for r in tr.get("reasons") or []]
    if tr.get("over") and not tr.get("reasons"):
        out += [f"  not calm: {r['text']}" for r in tr.get("busy") or []]
    p, now = profile(), time.time()
    if tr.get("over") and active_reasons(st, p) and not candidates(heavy.holders(), st, p, now):
        out.append("  no pause now: no running heavy job causes this in a real share, or each one had its pause")
    gpu = paused_gpu(st)
    if gpu:
        util, idle = heavy.gpu_util(), st.get("gpu_idle")
        if util is not None and util <= GPU_IDLE_PCT:
            out.append(f"  GPU IDLE ({util:.0f} %) while a GPU job is paused: {', '.join(gpu)}"
                       + (f"; since {time.strftime('%H:%M:%S', time.localtime(idle['since']))}" if idle else ""))
    for unit, j in (st.get("paused") or {}).items():
        mins = (now - float(j.get("since") or now)) / 60
        if j.get("thawed"):
            out.append(f"  runs again {unit} ({j.get('prio') or 'normal'}, {j.get('who')}): a newer heavy thawed it "
                       f"{(now - j['thawed']) / 60:.0f} min ago: {j.get('name')}")
            continue
        still = resume_block(unit, st, p, now)
        if not still:
            act, still = decide(unit, st, [], p, now)
            still = "it resumes at its next poll" if act else \
                f"one action per {p['settle_s']:.0f} s" if still == "settle" else still
        out.append(f"  paused {unit} ({j.get('prio') or 'normal'}, {j.get('who')}) for {mins:.0f} min: "
                   f"{j.get('name')}; why: {j.get('why')}; still paused: {still}")
    return out
