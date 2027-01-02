"""heavy disk IO budget (work item 2535, user 12-29: "Slot - manage budget for heavy disk jobs").

Design:
- A job declares its disk: `heavy --disk nvme|hdd|none [--io-mb N] -- <command>`. Some classes have a default disk
  (HEAVY_DISK_CLASSES, default "hdd-io=hdd,video-decode=nvme,io=nvme"; #2661: io is the one-slot class of big copies). --disk none removes the default. A job without a disk
  has no disk rules (as before).
- Budget: each disk has a machine-wide budget in MB/s (HEAVY_DISK_BUDGET, default "nvme=200,hdd=60"). Each disk job
  has a share (--io-mb, else HEAVY_DISK_JOB_MB, default "nvme=100,hdd=30"). The share is in the job's slot file.
  The holders of a class with a default disk (also in-process heavy.Lease holders) count with the default share.
- Admission: a disk job starts when the sum of the shares of the running jobs on its disk + its own share fits in the
  budget (a job alone on its disk always fits), no job of a higher rank waits for the same disk, and the disk is not
  busy: disk busy < HEAVY_DISK_BUSY_PCT (90 %), and IO pressure (/proc/pressure/io some avg10, machine-wide) <
  HEAVY_DISK_PSI_MAX (40 %) while the disk is at least 50 % busy. Prod jobs (HEAVY_DISK_EXEMPT_PRIOS) do not wait for
  the pressure, only for the budget. After HEAVY_DISK_PRESSURE_WAIT_MAX_S (900 s) of waits, the pressure does not stop the job (the budget
  still does): load outside heavy must not stop disk jobs for hours. The check and the slot take run under one lock
  per disk (data/heavy/disk/<disk>.lock), so two waiters do not take the same budget. --force skips the pressure
  rule, not the budget.
- Enforcement: each poll, heavy measures the job's IO rate: the sum of read_bytes + write_bytes of
  /proc/<pid>/task/*/io of the processes in its scope (harness.iomon) plus the io.stat of its labelled containers.
  The job may use its allowance: budget - the shares of the other disk jobs on the disk (at least its share). If the
  disk is busy and the job uses more than its allowance, heavy freezes the job's scope (cgroup.freeze) for part of
  each second: frozen fraction = 1 - allowance / (unthrottled rate), at most HEAVY_DISK_FREEZE_MAX (0.8). Never a
  kill. Prod jobs (HEAVY_DISK_EXEMPT_PRIOS) and holds are not frozen. heavy thaws the scope before a stop and at the
  end of the job.
- Docker: containers run outside the scope, so heavy can not freeze them. heavy sets HEAVY_DOCKER_IO for a disk job:
  `--device-read-bps /dev/<disk>:<share>mb --device-write-bps /dev/<disk>:<share>mb`. Use it at `docker run`
  together with a small --memory (the write limit holds only then) and --memory-swap equal to --memory (#2661: a
  container without --memory-swap may swap as much as its --memory; swap writes go to the NVMe disk outside every
  limit, and on 12-30 most NVMe writes were swap).
- Yield (work item 2996): while a job of a higher priority waits for the disk of a running --prio low job (for the
  budget, or for the pressure profile because of this disk), the low job yields. Normal and prod jobs never yield.
  - Share: the low job writes the floor HEAVY_DISK_YIELD_MB (5 MB/s; 0 or off: no yield) as "io_mb" in its slot file
    and its full share as "io_full". A heavy with older code reads "io_mb", so it counts the floor. A heavy with this
    code does not count a yielding job against a job of a higher priority: two normal shares are the full HDD budget,
    and the floor must not keep the second one out.
  - Speed: a container can not be throttled from here, so the low job is paused and runs in turns
    (heavy_gov.Gov.yield_step): YIELD_PAUSE_S paused, then a run that is long enough for the mean of its share. Only a
    job that uses the disk in a real share is paused, and only when the waiter still waits after YIELD_AFTER_S or the
    disk is busy. HEAVY_DISK_MODE admit, or HEAVY_PROFILE shadow or off: only the share shrinks.
  - Back: when no one waits, the job gets what the budget has left, up to its full share (under the disk lock).
- Measured use (work item 3007): a running job that uses much less than its share does not keep the full share against
  the waiting jobs. HEAVY_DISK_COUNT: measured (default) | declared (off: only the declared shares count).
  - Counted share: each heavy measures its own job (Count). After COUNT_WARMUP_S (5 min) of running, it writes "io_count"
    into its slot file: the peak of the 1-min means of the last 10 min x 1.5, at least 5 MB/s, at most the declared
    share. Paused time does not count, and the time that the throttle froze is taken out of the rate. When the use
    rises, the counted share rises at the next poll. "io_mb" does not change: it stays the declared share (or the floor
    of a yielding job, or a value that someone wrote by hand), and the smaller of the two counts.
  - No measure, so the declared share counts: in-process holders, holds, a heavy with older code, a job whose
    containers have no io.stat or no label (a docker client runs in the scope), and a job that never did 0.1 MB/s (its IO is
    possibly in a place that heavy does not see).
  - A start on freed room (the declared shares do not fit, the counted shares do) is a loan, with stricter rules
    (loan_block), because a HDD can be 100 % busy at a few MB/s. They hold for all priorities, also prod, with
    --force and after HEAVY_DISK_PRESSURE_WAIT_MAX_S: no pressure (as above); the mean await of the disk in
    the last 60 s is below the resume level of the pressure profile, 20 ms (heavy_gov.disk_not_calm); and no other loan started in the last
    COUNT_WARMUP_S, so its use is in the measure. The slot of the new job has "io_loan": the time of the start.
  - Throttle: the smaller counted share never slows its job: the allowance stays at least the declared share. If that
    job wants its share back while the disk is busy, the jobs on loan give way: their allowance is what the
    counted shares of the other jobs leave (not of jobs of a lower priority), at least 5 MB/s. On a calm disk no one is slowed.
  - A heavy with older code reads only "io_mb": it waits as before and can not skip the rules for a loan.
- HEAVY_DISK_MODE: on (default; admission and throttle) | admit (admission only) | off (no disk rules).
- `heavy status` shows each disk: budget, the shares in use (counted, and declared if different), the busy %, and per
  job the declared and the counted share, the measured MB/s and the frozen fraction.
"""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import time
from pathlib import Path

from . import config, heavy, iomon

MB = 1e6
PSI_MAX = 40.0
BUSY_PCT = 90.0
PSI_DISK_BUSY_PCT = 50.0  # IO pressure counts for a disk only while the disk is at least this busy
PRESSURE_WAIT_MAX_S = 900.0
FREEZE_MAX = 0.8
OVER = 1.1  # a job is over its allowance above this factor (noise of the samples)
PERIOD_S = 1.0  # one freeze duty cycle
SAMPLE_S = 0.5  # the first busy sample of a process waits this long for a second /proc/diskstats read
CG_ROOT = Path("/sys/fs/cgroup")
YIELD_PAUSE_S = 300.0  # work item 2996: one pause of a yielding job (the node is calm only after resume_hold_s, 60 s)
YIELD_AFTER_S = 30.0  # the smaller share alone often lets the waiter start: no pause before this
# work item 3007: the counted share of a running job
COUNT_WARMUP_S = 300.0  # no counted share before this run time; also the time between two starts on freed room
COUNT_BUCKET_S = 60.0  # the rate is smoothed over this time
COUNT_BUCKETS = 10  # the peak is taken over this many buckets
COUNT_MARGIN = 1.5
COUNT_FLOOR = 5.0  # MB/s
COUNT_SEEN = 0.1  # MB/s: a job that never did this much has no measure


# ------------------------------------------------------------- settings
def _text(name: str, default: str) -> str:
    v = heavy.override(name)
    if v is None:
        v = os.environ.get(name)
    return (default if v is None else v).strip()


def _pairs(name: str, default: str) -> dict[str, str]:
    out = {}
    for pair in _text(name, default).split(","):
        k, _, v = pair.partition("=")
        if k.strip() and v.strip():
            out[k.strip()] = v.strip()
    return out


def _nums(name: str, default: str) -> dict[str, float]:
    out = {}
    for k, v in _pairs(name, default).items():
        try:
            out[k] = float(v)
        except ValueError:
            continue
    return out


def _num(name: str, default: float) -> float:
    v = heavy.setting(name)
    return default if v is None else max(0.0, v)


def mode() -> str:
    m = _text("HEAVY_DISK_MODE", config.HEAVY_DISK_MODE).lower()
    return m if m in ("on", "admit", "off") else "on"


def budgets() -> dict[str, float]:
    return _nums("HEAVY_DISK_BUDGET", config.HEAVY_DISK_BUDGET)


def job_mb() -> dict[str, float]:
    return _nums("HEAVY_DISK_JOB_MB", config.HEAVY_DISK_JOB_MB)


def devices() -> dict[str, str]:
    return _pairs("HEAVY_DISK_DEVICES", config.HEAVY_DISK_DEVICES)


def class_disk(cls: str) -> str | None:
    return _pairs("HEAVY_DISK_CLASSES", config.HEAVY_DISK_CLASSES).get(cls)


def yield_mb() -> float:
    """HEAVY_DISK_YIELD_MB (work item 2996): the smallest share of a low job that yields; 0: off."""
    v = _text("HEAVY_DISK_YIELD_MB", config.HEAVY_DISK_YIELD_MB).lower()
    try:
        return 0.0 if v == "off" else max(0.0, float(v))
    except ValueError:
        return float(config.HEAVY_DISK_YIELD_MB)


def counting() -> bool:
    """HEAVY_DISK_COUNT (work item 3007): the measured use of a job counts (measured), or its declared share."""
    return _text("HEAVY_DISK_COUNT", config.HEAVY_DISK_COUNT).lower() not in ("declared", "off", "0")


def exempt(prio: str | None) -> bool:
    return (prio or "normal") in {p.strip() for p in _text("HEAVY_DISK_EXEMPT_PRIOS", "prod").split(",")}


def job_disk(cls: str, flag: str | None) -> str | None:
    """The disk of a job: --disk (none: no disk), else the default of its class. ValueError for an unknown disk."""
    if flag is not None:
        flag = flag.strip().lower()
        if flag in ("", "none"):
            return None
        if flag not in budgets():
            raise ValueError(f"--disk {flag}: one of {', '.join([*budgets(), 'none'])} (HEAVY_DISK_BUDGET)")
        return flag
    d = class_disk(cls)
    return d if d in budgets() else None


def share(disk: str, io_mb: float | None = None) -> float:
    """A job's share of its disk budget in MB/s: --io-mb, else the default of the disk (HEAVY_DISK_JOB_MB)."""
    if io_mb is not None and io_mb > 0:
        return float(io_mb)
    return job_mb().get(disk, budgets().get(disk, 0.0) / 2)


# ------------------------------------------------------------- who holds the budget
def holder_disk(h: dict) -> tuple[str | None, float]:
    """(disk, share) of a slot holder: its declared disk, else the default disk of its class."""
    if "disk" in h:
        d = h.get("disk")
        return (d, share(d, h.get("io_mb"))) if d else (None, 0.0)
    cls = str(h.get("slot", "")).rsplit(".", 1)[0]
    d = class_disk(cls)
    return (d, share(d)) if d in budgets() else (None, 0.0)


def users(disk: str, held: list[dict] | None = None, pid: int | None = None) -> list[dict]:
    """The slot holders on a disk (not the job pid), each with "share" (declared) and "counted" (work item 3007)."""
    on = counting()
    out = []
    for h in heavy.holders() if held is None else held:
        d, s = holder_disk(h)
        if d == disk and (pid is None or h.get("pid") != pid):
            c = h.get("io_count") if on else None
            out.append({**h, "share": s, "counted": s if c is None else min(s, float(c))})
    return out


def allowance(disk: str, own: float, held: list[dict] | None = None, pid: int | None = None, loan: bool = False,
              prio: str | None = None) -> float:
    """What a running job may use: the budget less the declared shares of the other jobs on the disk, at least its
    own declared share. A job on loan (work item 3007) gives way while the declared shares do not fit: it may use what the
    counted shares of the others leave (not of the jobs that it outranks), at least COUNT_FLOOR."""
    us, budget = users(disk, held, pid), budgets().get(disk, own)
    left = budget - sum(u["share"] for u in us)
    if loan and left < own:
        left = budget - sum(u["counted"] for u in us if not heavy.outranks(prio, u, first=False))
        return min(own, max(COUNT_FLOOR, left))
    return max(own, left)


# ------------------------------------------------------------- a low job yields (work item 2996)
def waits_for(w: dict, disk: str) -> bool:
    """The waiting job waits for this disk: for its budget, or for the pressure profile because this disk is busy."""
    return w.get("disk") == disk and (w.get("blocked") == "disk" or (
        w.get("blocked") == "pressure" and f"jobs with --disk {disk} start" in str(w.get("why"))))


def yields_to(disk: str, prio: str | None, waiters: list[dict] | None = None) -> dict | None:
    """The waiting job that a running job of prio yields the disk to (None: no yield). Only low jobs yield."""
    if prio != "low" or yield_mb() <= 0 or mode() == "off":
        return None
    return next((w for w in (heavy.waiting() if waiters is None else waiters)
                 if waits_for(w, disk) and heavy.outranks(w, prio, first=False)), None)


def yield_share(disk: str, full: float, now_mb: float, prio: str | None, pid: int | None = None,
                held: list[dict] | None = None, waiters: list[dict] | None = None) -> tuple[float, dict | None]:
    """(the share of a running job now, the job it yields to). full: its declared share; now_mb: its share until now."""
    floor = min(full, yield_mb())
    w = yields_to(disk, prio, waiters)
    if w:
        return floor, w
    if now_mb >= full or floor <= 0 or mode() == "off":
        return full, None
    us = users(disk, held, pid)
    left = budgets().get(disk, full) - sum(u["counted"] for u in us)
    return (min(full, max(floor, left)) if us else full), None


# ------------------------------------------------------------- disk busy
def psi_some() -> float | None:
    return iomon.psi()[0]


class Busy:
    """The busy % of the disks between two reads of /proc/diskstats (the previous call and now)."""

    def __init__(self, stats=iomon.disk_stats, clock=time.monotonic, sleep=time.sleep):
        self.stats, self.clock, self.sleep = stats, clock, sleep
        self.prev: tuple[float, dict] | None = None
        self.last: dict[str, float | None] = {}

    def pct(self, disk: str) -> float | None:
        dev = devices().get(disk)
        if not dev:
            return None
        now = self.clock()
        if self.prev is None or now - self.prev[0] > 60:
            self.prev = (now, self.stats())
            self.sleep(SAMPLE_S)
            now = self.clock()
        elif now - self.prev[0] < SAMPLE_S and disk in self.last:
            return self.last[disk]  # the second check of one admission: a window of some ms says nothing
        cur = self.stats()
        (t0, old), self.prev = self.prev, (now, cur)
        dt = now - t0
        known = dev in cur and dev in old and dt > 0
        self.last = {disk: max(0.0, min(100.0, 100 * (cur[dev][2] - old[dev][2]) / (dt * 1000))) if known else None}
        return self.last[disk]


def pressure(disk: str, busy: Busy, psi: float | None = None) -> str | None:
    """Why the disk is busy now (None: it is not): its busy %, or IO pressure while it is at least PSI_DISK_BUSY_PCT
    busy (IO pressure is machine-wide: a stall of the HDD must not stop the jobs of the NVMe disk)."""
    psi = psi_some() if psi is None else psi
    pct = busy.pct(disk)
    if psi is not None and psi >= _num("HEAVY_DISK_PSI_MAX", PSI_MAX) and (pct is None or pct >= PSI_DISK_BUSY_PCT):
        return (f"IO pressure {psi:.0f} % (HEAVY_DISK_PSI_MAX {_num('HEAVY_DISK_PSI_MAX', PSI_MAX):g})"
                + (f", {disk} {pct:.0f} % busy" if pct is not None else ""))
    if pct is not None and pct >= _num("HEAVY_DISK_BUSY_PCT", BUSY_PCT):
        return f"{disk} ({devices().get(disk)}) {pct:.0f} % busy (HEAVY_DISK_BUSY_PCT {_num('HEAVY_DISK_BUSY_PCT', BUSY_PCT):g})"
    return None


# ------------------------------------------------------------- admission
def _name(h: dict) -> str:
    return f"{h.get('who')} ({h.get('name') or str(h.get('cmd', ''))[:50]})"


def loan_block(disk: str, busy: Busy, us: list[dict]) -> str | None:
    """Why no job may start now on room that the measured use of the jobs us freed (work item 3007; None: it may)."""
    for u in us:
        age = time.time() - float(u.get("io_loan") or 0)
        if age < COUNT_WARMUP_S:
            return f"{_name(u)} started on such room {age:.0f} s ago: its use is measured for {COUNT_WARMUP_S:.0f} s first"
    why = pressure(disk, busy)
    if why is None:
        from . import heavy_gov
        try:
            why = heavy_gov.disk_not_calm(disk)
        except Exception as e:  # noqa: BLE001  no reading: no loan
            why = f"no reading of the disk ({e})"
    return f"the disk is not calm: {why}" if why else None


def room(disk: str, own: float, info: dict, busy: Busy, held: list[dict] | None = None,
         waiters: list[dict] | None = None, pressure_ok: bool = False) -> tuple[str | None, str | None]:
    """(why the disk job must wait, the kind: prio | pressure | budget), or (None, None): it may start. A start on freed
    room sets info["io_loan"] (work item 3007), which then goes into the slot file."""
    info.pop("io_loan", None)
    if mode() == "off":
        return None, None
    pid = info.get("pid")
    for w in heavy.waiting() if waiters is None else waiters:
        if w.get("disk") == disk and w.get("blocked") == "disk" and w.get("pid") != pid and heavy.outranks(w, info):
            return f"a {w.get('prio') or 'normal'} disk job waits for the {disk} budget first: {_name(w)}", "prio"
    if not pressure_ok and not exempt(info.get("prio")):  # prod jobs wait for the budget, not for the pressure
        why = pressure(disk, busy)
        if why:
            return f"the {disk} disk is busy: {why}", "pressure"
    on_disk = users(disk, held, pid)
    us = [u for u in on_disk  # work item 2996: a job that yields does not keep a higher priority out
          if not (u.get("io_full") and heavy.outranks(info, u, first=False))]
    used, budget = sum(u["share"] for u in us), budgets().get(disk, 0.0)
    if us and used + own > budget:
        counted, freed = sum(u["counted"] for u in us), ""
        if counted + own <= budget:
            no = loan_block(disk, busy, on_disk)
            if no is None:
                info["io_loan"] = time.time()
                return None, None
            freed = f"; the measured use ({counted:g} MB/s counted) leaves room, but {no} (HEAVY_DISK_COUNT)"
        who = ", ".join(f"{_name(u)} {u['share']:g}" for u in us)
        return (f"the {disk} disk budget is in use: {used:g} of {budget:g} MB/s ({who}); this job needs {own:g} "
                f"(HEAVY_DISK_BUDGET){freed}"), "budget"
    return None, None


class lock:
    """One admission at a time per disk: the budget check and the slot take under data/heavy/disk/<disk>.lock."""

    def __init__(self, disk: str):
        self.path = heavy.DIR / "disk" / f"{disk}.lock"
        self.fd: int | None = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None


def pressure_wait_max_s() -> float:
    return _num("HEAVY_DISK_PRESSURE_WAIT_MAX_S", PRESSURE_WAIT_MAX_S)


def docker_flags(disk: str, mb: float) -> str:
    """The `docker run` flags that limit a container to mb MB/s on the disk (empty: no device known)."""
    dev = devices().get(disk)
    if not dev:
        return ""
    n = max(1, int(round(mb)))
    return f"--device-read-bps /dev/{dev}:{n}mb --device-write-bps /dev/{dev}:{n}mb"


# ------------------------------------------------------------- enforcement
def freeze_frac(rate: float, allow: float, busy: bool, prev: float = 0.0, is_exempt: bool = False) -> float:
    """The frozen fraction of each second for the next poll. rate: the measured MB/s while frozen prev of the time;
    the job's unthrottled rate is rate / (1 - prev). 0 when the disk is not busy, the job is exempt or within its
    allowance."""
    if is_exempt or not busy or allow <= 0:
        return 0.0
    full = rate / max(1e-3, 1.0 - prev)
    if full <= allow * OVER:
        return 0.0
    return round(min(_num("HEAVY_DISK_FREEZE_MAX", FREEZE_MAX), 1.0 - allow / full), 2)


def scope_cgroup(pid: int, unit: str) -> Path | None:
    """The cgroup folder of the job's own scope <unit>.scope (None: the process is not in it)."""
    try:
        rel = Path(f"/proc/{pid}/cgroup").read_text().split(":", 2)[2].strip()
    except (OSError, IndexError):
        return None
    cg = CG_ROOT / rel.lstrip("/")
    return cg if cg.name == f"{unit}.scope" else None


def scope_bytes(cg: Path) -> int:
    """The bytes read + written (storage) of the processes in the scope: the sum of /proc/<pid>/io.

    The process files, not the thread files (iomon.proc_bytes): the kernel adds the counters of a reaped child to
    its parent, so the IO of short child processes (a shell loop of dd, cp or find) stays in the sum."""
    total = 0
    for pid in iomon.cgroup_procs(str(cg)[len(str(CG_ROOT)):], deep=True):
        try:
            r, w = iomon._io_bytes(iomon.PROC / str(pid) / "io")
        except (OSError, ValueError, KeyError):
            continue  # ended during the read
        total += r + w
    return total


def docker_client(cg: Path) -> bool:
    """A container client runs in the scope: the job does IO in containers, outside the scope."""
    for pid in iomon.cgroup_procs(str(cg)[len(str(CG_ROOT)):], deep=True):
        try:
            if (iomon.PROC / str(pid) / "comm").read_text().startswith(("docker", "podman")):
                return True
        except OSError:
            continue
    return False


class Count:
    """The counted share of a running job (work item 3007) from its measured rate; the rules are in the module docstring."""

    def __init__(self, own: float):
        self.own = own
        self.reset()

    def reset(self) -> None:
        self.ran = self.top = self.mb = self.s = 0.0  # run time, peak ever, and the MB and seconds of the open bucket
        self.means: list[float] = []

    def add(self, rate: float, dt: float) -> None:
        self.ran, self.mb, self.s = self.ran + dt, self.mb + rate * dt, self.s + dt
        self.top = max(self.top, self._open())
        if self.s >= COUNT_BUCKET_S:
            self.means = [*self.means, self._open()][-COUNT_BUCKETS:]
            self.mb = self.s = 0.0

    def _open(self) -> float:
        """The mean of the open bucket, as if the rest of it had no IO: a rise counts before the bucket ends."""
        return self.mb / max(self.s, COUNT_BUCKET_S)

    def share(self) -> float | None:
        """MB/s, or None: not measured long enough, or no IO seen at all."""
        if self.ran < COUNT_WARMUP_S or self.top < COUNT_SEEN:
            return None
        peak = max([*self.means, self._open()])
        return round(min(self.own, max(COUNT_FLOOR, peak * COUNT_MARGIN)), 1)


class Meter:
    """The IO rate of a job between two samples: the delta of the scope's sum (scope_bytes) plus the delta of the
    containers' cumulative bytes. A sum that drops (a process ended and nobody in the scope reaped it) gives 0."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.prev: tuple[float, int, int] | None = None
        self.dt = 0.0  # the time between the last two samples

    def rate(self, procs: int, ctr_bytes: int = 0) -> float | None:
        """MB/s since the previous call (None at the first call)."""
        now = self.clock()
        prev, self.prev = self.prev, (now, procs, ctr_bytes)
        if prev is None or now <= prev[0]:
            return None
        t0, p0, c0 = prev
        self.dt = now - t0
        return (max(0, procs - p0) + max(0, ctr_bytes - c0)) / (now - t0) / MB


class Throttle:
    """The disk rules of one running job: measure, decide the frozen fraction, and run the duty cycles."""

    def __init__(self, unit: str, disk: str, own: float, prio: str, hold: bool = False, loan: bool = False):
        self.unit, self.disk, self.own, self.prio, self.hold = unit, disk, own, prio, hold
        self.loan = loan  # work item 3007: it started on room that the measured use of other jobs freed
        self.meter, self.busy, self.count = Meter(), Busy(), Count(own)
        self.frac, self.rate, self.cg = 0.0, None, None
        self.frozen = False
        self.said = False
        self.disk_busy = False  # at the last step

    def _set(self, on: bool) -> None:
        if self.cg is None or self.frozen == on:
            return
        try:
            (self.cg / "cgroup.freeze").write_text("1" if on else "0")
            self.frozen = on
        except OSError:
            pass

    def thaw(self) -> None:
        if self.cg is not None:
            try:
                (self.cg / "cgroup.freeze").write_text("0")
            except OSError:
                pass
        self.frozen = False

    def _counted(self, ctrs: dict, paused: bool) -> float | None:
        """The counted share after the poll (work item 3007). Call it before self.frac changes."""
        if self.cg is None or self.hold or not counting():
            return None
        if any("read" not in c for c in ctrs.values()) or (not ctrs and docker_client(self.cg)):
            self.count.reset()  # IO that heavy does not see
        elif self.rate is not None and not paused:
            self.count.add(self.rate / max(1e-3, 1.0 - self.frac), self.meter.dt)
        return self.count.share()

    def step(self, pid: int, ctrs: dict, paused: bool = False) -> dict:
        """One poll: the rate since the last poll and the frozen fraction for the next one. Returns the slot fields.
        paused: the governor kept the job paused since the last poll."""
        if self.cg is None:
            self.cg = scope_cgroup(pid, self.unit)
        procs = scope_bytes(self.cg) if self.cg is not None else 0
        ctr = sum(c.get("read", 0) + c.get("written", 0) for c in ctrs.values())
        self.rate = self.meter.rate(procs, ctr)
        counted = self._counted(ctrs, paused)
        if self.rate is None or mode() != "on" or self.hold:
            self.frac = 0.0
        else:
            allow = allowance(self.disk, self.own, pid=os.getpid(), loan=self.loan, prio=self.prio)
            busy = self.disk_busy = pressure(self.disk, self.busy) is not None
            frac = freeze_frac(self.rate, allow, busy, self.frac, exempt(self.prio) or self.cg is None)
            if frac and not self.frac:
                print(f"heavy: the {self.disk} disk is busy and this job uses {self.rate:.0f} MB/s, over its "
                      f"{allow:.0f} MB/s (HEAVY_DISK_BUDGET): it is frozen {frac:.0%} of each second (work item 2535)",
                      file=sys.stderr, flush=True)
            if ctrs and not self.said and self.rate > allow * OVER:
                self.said = True
                print(f"heavy: the job's containers can not be frozen; start them with $HEAVY_DOCKER_IO "
                      f"({docker_flags(self.disk, self.own)}) and a small --memory (work item 2535)",
                      file=sys.stderr, flush=True)
            self.frac = frac
        return {"io_mbs": None if self.rate is None else round(self.rate, 1), "io_frozen": self.frac,
                "io_count": counted}

    def wait(self, proc, timeout: float) -> int:
        """proc.wait(timeout) with the duty cycles: frozen frac of each PERIOD_S. Raises TimeoutExpired."""
        if not self.frac or self.cg is None:
            return proc.wait(timeout=timeout)
        end = time.monotonic() + timeout
        try:
            while True:
                left = end - time.monotonic()
                if left <= 0:
                    raise subprocess.TimeoutExpired(proc.args, timeout)
                self._set(True)
                time.sleep(min(left, PERIOD_S * self.frac))
                self._set(False)
                left = end - time.monotonic()
                try:
                    return proc.wait(timeout=max(0.01, min(left, PERIOD_S * (1 - self.frac))))
                except subprocess.TimeoutExpired:
                    continue
        finally:
            self._set(False)


# ------------------------------------------------------------- status
def status_lines(held: list[dict] | None = None, busy: Busy | None = None) -> list[str]:
    held = heavy.holders() if held is None else held
    busy = busy or Busy()
    psi = psi_some()
    out = [f"disk budget (work item 2535, HEAVY_DISK_MODE {mode()}): IO pressure "
           + (f"{psi:.0f} %" if psi is not None else "?")]
    for disk, budget in budgets().items():
        us = users(disk, held)
        pct = busy.pct(disk)
        declared, counted = (sum(u[k] for u in us) for k in ("share", "counted"))
        out.append(f"  {disk} ({devices().get(disk, '?')}): {counted:g} of {budget:g} MB/s in use"
                   + (f" (declared {declared:g})" if counted != declared else "")
                   + (f", {pct:.0f} % busy" if pct is not None else ""))
        for u in us:
            rate = u.get("io_mbs")
            out.append(f"    {_name(u)} {u.get('unit') or 'in-process'}: share {u['share']:g} MB/s"
                       + (f", counted {u['counted']:g} MB/s" if u["counted"] != u["share"] else "")
                       + (f", measured {rate:g} MB/s" if rate is not None else "")
                       + (f", frozen {u['io_frozen']:.0%}" if u.get("io_frozen") else "")
                       + (", started on freed room" if u.get("io_loan") else "")
                       + (f"; YIELDS (full share {u['io_full']:g}): {u.get('io_yield')}" if u.get("io_full") else ""))
    return out
