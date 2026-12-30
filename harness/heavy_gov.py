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
- Pause: when the node is over the profile (pressure.track: a reason held over_hold_s), at most one job is paused per
  settle_s. Each job checks whether it is the first candidate; only that job pauses, and it pauses only itself:
  cgroup.freeze of its own scope heavy-<class>-<pid> and `docker pause` of the containers labelled with its unit.
  Never prod jobs (HEAVY_GOV_EXEMPT_PRIOS, default prod), holds, Colab jobs, or jobs of an older heavy (they do not
  mark their slot "gov"). Candidates, lowest rank first (heavy.rank), then the newest: with only disk reasons and known
  saturated disks, the jobs whose --disk is on such a disk, and jobs without --disk that read or write at least
  HEAVY_GOV_IO_MBS (2) MB/s; a job with --disk on another disk or --disk none is not paused for disk pressure. With a
  memory or swap reason (or IO pressure that no disk explains): every candidate. A disk that was not calm in the last
  resume_hold_s explains IO pressure (avg60 falls later than the disk).
- Resume: when the node is calm again (every number below its resume level for resume_hold_s), one job per settle_s,
  each paused at least min_pause_s: the highest rank first, then the first paused. While the node is still over, a
  paused job also resumes when only known disks are not calm and the job does not use them (work item 2723): memory
  and swap below their resume levels for resume_hold_s, no IO pressure that no disk explains, and the job's own disk
  calm for resume_hold_s. A job without --disk counts with its IO rate from before the pause (unknown or at least
  HEAVY_GOV_IO_MBS: it waits for every disk). The order skips the jobs that may not resume yet.
  heavy thaws its scope and unpauses its containers before every stop (also `heavy stop`, a yield and the end of the
  job). A paused job does not time out: --max-wait applies only to the wait before the start.
- Admission: a job that is not prod or a hold does not start while the node is over (or a reason holds now). With only
  disk reasons, a job whose --disk is another disk, --disk none, or no --disk at all, may start (a job without --disk
  that then uses the saturated disk is paused like the others).
- Log: data/heavy/governor.jsonl (over, calm, pause, resume, with the numbers). `heavy status` shows the profile, the
  numbers, the reasons, the paused jobs and why each one is still paused.
- governor.json is shared with heavy processes that run older code: add keys, do not change the meaning of a key.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import config, heavy, pressure

STALE_S = 300.0  # counters older than this are not used for a rate (nobody polled)
GAP_S = 30.0  # "holds" starts again when no reading was seen for longer than this (or 3 sample_s)
IO_MBS = 2.0  # a job without --disk is a disk user at or above this MB/s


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


def io_mbs() -> float:
    v = heavy.setting("HEAVY_GOV_IO_MBS")
    return IO_MBS if v is None else v


def device_of(disk: str | None) -> str | None:
    """The /sys/block name of a heavy disk name (HEAVY_DISK_DEVICES), e.g. hdd -> sda."""
    if not disk:
        return None
    from . import heavy_io
    return heavy_io.devices().get(disk, disk)


# ------------------------------------------------------------- shared state
class _lock:
    def __enter__(self):
        heavy.DIR.mkdir(parents=True, exist_ok=True)
        self.fd = os.open(heavy.DIR / "governor.lock", os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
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


def _note_holds(st: dict, p: dict) -> None:
    """st["holds"]: when each number was last not calm: {"t": the last reading, "from": the first one, "last":
    {"mem" | "swap" | "io" | "disk:<name>": t}}. "io" only when no disk explains it. A reading by a heavy process with
    older code is noted by the next poll of a new one; after a gap the hold times start again."""
    t = (st.get("numbers") or {}).get("t")
    if t is None:
        return
    h = st.get("holds") or {}
    if h.get("t") == t:
        return
    if not h or not 0 <= t - h["t"] <= max(GAP_S, 3 * p["sample_s"]):
        h = {"from": t, "last": {}}
    last = dict(h["last"])
    busy = (st.get("track") or {}).get("busy") or []
    last.update({f"disk:{r['disk']}" if r["kind"] == "disk" else r["kind"]: t for r in busy if r["kind"] != "io"})
    st["holds"] = h = {"t": t, "from": h["from"], "last": last}
    if any(r["kind"] == "io" for r in busy) and not held_disks(st, p):
        last["io"] = t


def _held(st: dict, p: dict) -> dict[str, float]:
    """{number: s until it was calm for resume_hold_s} of the numbers that are not calm for that long yet."""
    h = st.get("holds") or {}
    left = {k: p["resume_hold_s"] - (h["t"] - t) for k, t in (h.get("last") or {}).items()}
    return {k: s for k, s in left.items() if s > 0}


def held_disks(st: dict, p: dict) -> set[str]:
    """The disks that were not calm in the last resume_hold_s."""
    return {k[5:] for k in _held(st, p) if k.startswith("disk:")}


def _refresh(st: dict, p: dict, now: float, sampler, sleep) -> dict:
    """New numbers and hysteresis when the last reading is older than sample_s (changes st; under the lock)."""
    last = (st.get("numbers") or {}).get("t", 0)
    if now - last < p["sample_s"] and st.get("numbers"):
        _note_holds(st, p)  # the reading may come from a heavy process with older code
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
    _note_holds(st, p)
    paused = st.get("paused") or {}
    for unit in [u for u, j in paused.items() if not _alive(j.get("pid"))]:  # the heavy process ended hard
        thaw_unit(unit)
        paused.pop(unit)
        log("gone", unit=unit)
    st["paused"] = paused
    return st


def refresh(now: float | None = None, sampler=pressure.sample, sleep=time.sleep) -> dict:
    """The governor state with fresh numbers (one reading per sample_s for all heavy processes)."""
    with _lock():
        st = _refresh(load(), profile(), time.time() if now is None else now, sampler, sleep)
        _save(st)
    return st


# ------------------------------------------------------------- who pauses
def _on(job: dict, devs: set[str]) -> bool:
    """Does the job use one of the saturated disks? Declared (--disk), else measured (io_mbs)."""
    if job.get("disk"):
        return device_of(job["disk"]) in devs
    if job.get("disk_none"):
        return False
    rate = job.get("gov_io_mbs") if job.get("gov_io_mbs") is not None else job.get("io_mbs")
    return rate is not None and rate >= io_mbs()


def candidates(held: list[dict], st: dict, p: dict | None = None) -> list[dict]:
    """The running jobs the governor may pause now, the first one first."""
    tr = st.get("track") or {}
    paused = st.get("paused") or {}
    devs = pressure.saturated_disks(tr) if pressure.disk_only(tr) else None
    reasons = tr.get("reasons") or []
    if devs is None and reasons and all(r["kind"] == "io" for r in reasons):
        devs = held_disks(st, p or profile()) or None  # the same rule as the resume, else a resumed job flaps
    out = []
    for h in held:
        unit = str(h.get("unit") or "")
        if not h.get("gov") or not heavy._JOB_UNIT.fullmatch(unit) or unit in paused or exempt(h) \
                or str(h.get("slot", "")).startswith("colab."):
            continue
        if devs is not None and not _on(h, devs):
            continue
        out.append(h)
    return sorted(out, key=lambda h: (heavy.rank(h), -float(h.get("since") or 0)))


def resume_order(st: dict) -> list[str]:
    paused = st.get("paused") or {}
    return sorted(paused, key=lambda u: (-heavy.rank(paused[u]), paused[u].get("since", 0)))


def _uses_held_disk(rec: dict, disks: set[str]) -> str | None:
    """Why the paused job (its record) must wait for the disks that are not calm (None: it does not use them)."""
    names = ", ".join(sorted(disks))
    if not disks or rec.get("disk_none"):
        return None
    if rec.get("disk"):
        return f"it uses disk {device_of(rec['disk'])}" if device_of(rec["disk"]) in disks else None
    if rec.get("io_mbs") is None:
        return f"no --disk and its IO rate before the pause is not known, so it waits for disk {names}"
    if rec["io_mbs"] >= io_mbs():
        return f"no --disk and it did {rec['io_mbs']:g} MB/s before the pause, so it waits for disk {names}"
    return None


def resume_block(unit: str, st: dict, p: dict, now: float) -> str | None:
    """Why the paused job may not resume yet (None: it may, in resume_order)."""
    tr, rec = st.get("track") or {}, (st.get("paused") or {})[unit]
    left = p["min_pause_s"] - (now - float(rec.get("since") or now))
    if tr.get("over"):
        if "disk_none" not in rec:
            return "over: its heavy runs code from before work item 2723, so it waits until the whole node is calm"
        h = st.get("holds") or {}
        if not h or h["t"] - h["from"] < p["resume_hold_s"]:
            return f"over: the readings do not cover the last {p['resume_hold_s']:.0f} s yet"
        held = _held(st, p)
        names = {"mem": "memory pressure", "swap": "swap", "io": "IO pressure that no disk explains"}
        wait = [f"{names[k]} (calm in {held[k]:.0f} s at the earliest)" for k in names if k in held]
        if wait:
            return "over: " + ", ".join(wait)
        why = _uses_held_disk(rec, held_disks(st, p))
        if why:
            return f"over: {why} (each disk must be calm for {p['resume_hold_s']:.0f} s)"
    return f"min pause ({left:.0f} s left)" if left > 0 else None


def decide(unit: str, st: dict, held: list[dict], p: dict, now: float) -> tuple[str | None, str]:
    """("pause" | "resume" | None, why) for the job unit (pure; the caller holds the lock)."""
    tr = st.get("track") or {}
    paused = st.get("paused") or {}
    if now - float(st.get("last_action") or 0) < p["settle_s"]:
        return None, "settle"
    if unit in paused:
        block = resume_block(unit, st, p, now)
        if block:
            return None, block
        if next(u for u in resume_order(st) if not resume_block(u, st, p, now)) == unit:
            text = pressure.summary(st.get("numbers"))
            if tr.get("over"):
                return "resume", f"only disk {', '.join(sorted(held_disks(st, p)))} is not calm and this job does " \
                                 f"not use it; {text}"
            return "resume", f"the node is calm; {text}"
        return None, "another job resumes first"
    if not tr.get("over") or not tr.get("reasons"):
        return None, "not over"
    cands = candidates(held, st, p)
    if cands and cands[0].get("unit") == unit:
        return "pause", "; ".join(r["text"] for r in tr["reasons"])
    return None, "another job pauses first" if cands else "no candidate"


# ------------------------------------------------------------- freeze and thaw
def _scope_dirs(unit: str) -> list[Path]:
    return list(heavy.CGROUP_ROOT.glob(f"user.slice/user-*.slice/user@*.service/app.slice/{unit}.scope"))


def _docker(action: str, unit: str, status: str | None = None) -> list[str]:
    """docker pause|unpause of the containers labelled heavy.unit=<unit> (only those). Returns their ids."""
    if not shutil.which("docker"):
        return []
    try:
        args = ["docker", "ps", "-q", "--filter", f"label=heavy.unit={unit}"]
        if status:
            args += ["--filter", f"status={status}"]
        ids = subprocess.run(args, capture_output=True, text=True, timeout=30).stdout.split()
        if ids:
            subprocess.run(["docker", action, *ids], capture_output=True, timeout=60)
        return ids
    except (OSError, subprocess.SubprocessError):
        return []


def thaw_unit(unit: str) -> None:
    """Thaw a heavy scope (by its name heavy-<class>-<pid>, never a unit found by a pid lookup) and unpause its
    labelled containers. For heavy._stop_unit: a frozen scope does not handle SIGTERM."""
    if not heavy._JOB_UNIT.fullmatch(unit):
        return
    for cg in _scope_dirs(unit):
        try:
            if (cg / "cgroup.freeze").read_text().strip() == "1":
                (cg / "cgroup.freeze").write_text("0")
        except OSError:
            pass
    _docker("unpause", unit, status="paused")


class Gov:
    """The governor part of one running job: called from heavy's poll loop."""

    def __init__(self, unit: str, info: dict, thr=None):
        from . import heavy_io
        self.unit, self.info, self.thr = unit, info, thr
        self.paused = False
        self.cg: Path | None = None
        self.meter = heavy_io.Meter()
        self.ctrs: list[str] = []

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
        m = mode()
        if m == "off":
            if self.paused:
                self.thaw("HEAVY_PROFILE off")
            return
        if self.cg is None:
            self.cg = heavy_io.scope_cgroup(pid, self.unit)
        if self.thr is None and self.cg is not None and not self.paused:  # a job without --disk: its IO rate
            ctr = sum(c.get("read", 0) + c.get("written", 0) for c in (ctrs or {}).values())
            rate = self.meter.rate(heavy_io.scope_bytes(self.cg), ctr)
            if rate is not None and slot is not None:
                slot.update({"gov_io_mbs": round(rate, 1)})
        p = profile()
        with _lock():
            now = time.time() if now is None else now
            st = _refresh(load(), p, now, pressure.sample, time.sleep)
            held = heavy.holders()
            act, why = decide(self.unit, st, held, p, now)
            if act == "pause" and m == "compute-bound" and self.cg is not None and self._freeze(True):
                self.paused = True
                self.ctrs = _docker("pause", self.unit)
                me = next((h for h in held if h.get("unit") == self.unit), {})
                rate = me.get("gov_io_mbs") if me.get("gov_io_mbs") is not None else me.get("io_mbs")
                st.setdefault("paused", {})[self.unit] = {
                    "pid": os.getpid(), "since": now, "why": why, "prio": self.info.get("prio"),
                    "first": self.info.get("first"), "who": self.info.get("who"),
                    "name": self.info.get("name") or str(self.info.get("cmd", ""))[:80],
                    "disk": self.info.get("disk"), "disk_none": bool(self.info.get("disk_none")),
                    "io_mbs": rate,  # before the pause: a frozen job reads 0
                    "containers": len(self.ctrs)}
                st["last_action"] = now
                log("pause", unit=self.unit, why=why, prio=self.info.get("prio"), who=self.info.get("who"),
                    numbers=st.get("numbers"), containers=len(self.ctrs))
                print(f"heavy: PAUSED (cgroup.freeze) by the {m} profile: {why}; it resumes when the node is calm, "
                      f"or when only disks that it does not use are busy (work items 2676, 2723)",
                      file=sys.stderr, flush=True)
                if slot is not None:
                    slot.update({"gov_paused": now, "gov_why": why})
            elif act == "pause" and m == "shadow":
                st["last_action"] = now
                log("pause", unit=self.unit, why=why, shadow=True, numbers=st.get("numbers"))
            elif act == "resume":
                since = float((st.get("paused") or {}).get(self.unit, {}).get("since") or now)
                self._thaw_now()
                st["paused"].pop(self.unit, None)
                st["last_action"] = now
                log("resume", unit=self.unit, why=why, paused_s=round(now - since), numbers=st.get("numbers"))
                print(f"heavy: RESUMED after {now - since:.0f} s paused: {why} (work item 2676)",
                      file=sys.stderr, flush=True)
                if slot is not None:
                    slot.update({"gov_paused": None, "gov_why": None})
            _save(st)

    def _thaw_now(self) -> None:
        self._freeze(False)
        _docker("unpause", self.unit, status="paused")
        self.paused = False

    def thaw(self, why: str = "the job stops") -> None:
        """Before a stop and at the end: thaw the scope and unpause the containers; drop the state record."""
        if not self.paused:
            return
        self._thaw_now()
        try:
            with _lock():
                st = load()
                rec = (st.get("paused") or {}).pop(self.unit, None)
                if rec is not None:
                    _save(st)
                    log("resume", unit=self.unit, why=why, paused_s=round(time.time() - float(rec.get("since") or 0)))
        except OSError:
            pass


# ------------------------------------------------------------- admission
def admit(info: dict, force: bool = False) -> str | None:
    """Why the job must wait for the profile (None: it may start)."""
    m = mode()
    if m == "off" or force or exempt(info):
        return None
    st = refresh()
    tr = st.get("track") or {}
    reasons = tr.get("reasons") or []
    if not tr.get("over") and not reasons:
        return None
    if pressure.disk_only(tr) and device_of(info.get("disk")) not in pressure.saturated_disks(tr):
        return None  # only known disks are saturated, and this job does not declare one of them
    why = "; ".join(r["text"] for r in reasons or tr.get("busy") or []) or "the node is not calm yet"
    text = (f"the node is over the {m} profile (work item 2676), non-prod jobs start when it is calm (resume levels "
            f"held {profile()['resume_hold_s']:.0f} s); now: {why}")
    if m == "shadow":
        return None
    return text


# ------------------------------------------------------------- status
def status_lines(st: dict | None = None) -> list[str]:
    m = mode()
    if m == "off":
        return ["pressure profile (work item 2676): off (HEAVY_PROFILE)"]
    st = refresh() if st is None else st
    tr = st.get("track") or {}
    state = "OVER: pauses jobs, non-prod jobs wait" if tr.get("over") else "calm: jobs run"
    if not tr.get("over") and tr.get("reasons"):
        state = "calm, a reason holds since " + time.strftime("%H:%M:%S", time.localtime(tr.get("pending_since") or 0))
    out = [f"pressure profile (work item 2676, HEAVY_PROFILE {m}): {state}",
           f"  now: {pressure.summary(st.get('numbers'))}"]
    out += [f"  over: {r['text']}" for r in tr.get("reasons") or []]
    if tr.get("over") and not tr.get("reasons"):
        out += [f"  not calm: {r['text']}" for r in tr.get("busy") or []]
    p, now = profile(), time.time()
    for unit, j in (st.get("paused") or {}).items():
        still = resume_block(unit, st, p, now)
        if not still:
            act, still = decide(unit, st, [], p, now)
            still = "it resumes at its next poll" if act else \
                f"one action per {p['settle_s']:.0f} s" if still == "settle" else still
        out.append(f"  paused {unit} ({j.get('prio') or 'normal'}, {j.get('who')}) for "
                   f"{(time.time() - float(j.get('since') or time.time())) / 60:.0f} min: {j.get('name')}; why: "
                   f"{j.get('why')}; still paused: {still}")
    return out
