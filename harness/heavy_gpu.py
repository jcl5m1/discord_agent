"""heavy GPU scheduler (#1906): admission by measured GPU memory, pause on growth, deadlock breakers, health check.

User design (12-20): "The scheduler checks free memory on the GPU, and if it is enough it allows the job. If the job
grows and stalls, it is paused and resumes when more memory is available. Only allow one paused process, to prevent
the GPU from getting locked up with all paused processes."

Mode: HEAVY_GPU_SCHED = off (default) | shadow | on.
- shadow: the monitor and the health check run and log what the new rules WOULD do (admit, pause, requeue, reject,
  drop a hold). No change in behavior: the old rules (slots, declared --gpu-mem, holds) decide.
- on: the new rules decide for the classes gpu and gpu-short.

Parts:
- snapshot(): one reading of the GPU (nvidia-smi: free, total, utilization, memory of each process), the GPU jobs of
  heavy (slot files), the waiters (wait files), the paused jobs, the learned peaks.
- plan(): the admission. A waiter is admitted when max(--gpu-mem, learned peak) + margin <= measured free - memory kept
  for production builds (localizer/reconstructor reserve) - the ramp of new jobs (a job counts at its need until it
  has run HEAVY_GPU_RAMP_S or reached its need) - the reservation of the head of the queue (a GPU job that waited
  HEAVY_GPU_HEAD_S or was requeued 2 times). RAM, paging, health and priority gates stay.
- low_water(): the pause/requeue choice when free GPU memory falls below HEAVY_GPU_LOW_WATER_GIB (see DEADLOCKS).
- Monitor: a thread in every heavy process of a GPU class; one of them (flock gpu/monitor.lock) samples at 1 Hz,
  acts (mode on) or logs (shadow), and writes 10 s summaries (gpu/ticks-DAY.jsonl) and events (gpu/events-DAY.jsonl).
- check(): `heavy gpu-check`, every minute by the user timer heavy-gpu-check.timer (independent of the monitor):
  resumes or requeues paused jobs whose monitor is gone and enforces the pause limit (mode on), and writes the health
  state over the last 10 min to gpu/health.json (+ gpu/health.jsonl). placeframe ops/watchdog.py alerts on its rules.
- Pause (mode on, only jobs started with --pausable): cuda-checkpoint lock + checkpoint of each GPU process of the
  job's scope (its VRAM moves to host RAM), then SIGSTOP of the scope. Resume: SIGCONT, then restore + unlock.
  Order matters: a checkpoint of a stopped process blocks until SIGCONT (test 12-20: 399 s). The host copy counts in
  the job's MemoryMax (test 12-20: an OCR job with --mem 6G and 6 GiB VRAM was OOM-killed at the checkpoint).
- Requeue: the monitor writes gpu/requeue/<heavy pid>.json and stops the job's scope; its heavy process runs it again
  later (as a yield: back-off, max_wait), with the learned peak.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from . import heavy as H

GIB = 1024 ** 3
IDLE_PCT = 5.0  # utilization at or below this is idle (heavy.GPU_IDLE_PCT, ops/job_report.py)
TICK_S = 1.0
SUMMARY_S = 10.0
KEEP_DAYS = 7

# The deadlock and starvation scenarios (user 12-20) and the rule for each. Events in gpu/events-*.jsonl name them.
DEADLOCKS = {
    1: "paused job keeps its VRAM (SIGSTOP fallback) and a running job grows into it: requeue the youngest of the two",
    2: "paused job never gets room: pause limit HEAVY_GPU_PAUSE_MAX_S (900 s), then requeue it with its learned peak",
    3: "thrash (admit, grow, pause, resume, grow): learned peaks; after 2 requeues the job is head of the queue and "
       "needs its full peak",
    4: "big job starves behind small ones: a GPU job that waited HEAVY_GPU_HEAD_S (600 s) gets its need reserved",
    5: "job can never fit (need > total - reserve): rejected at once, never queued",
    6: "memory held outside heavy: orphans of dead heavy jobs are stopped (sweep); unknown holder > 2 GiB for 10 min: "
       "alarm",
    7: "localizer/reconstructor grows into the reserve: no admission into the reserve; on low water caused by a "
       "protected process, requeue a batch job at once",
    8: "paused job holds a lock: only --pausable jobs (no cross-job lock) pause; the pause limit is the backstop",
    9: "two jobs grow in the same second: pause the bigger pausable grower, requeue the youngest other",
    10: "cuda-checkpoint fails (checkpoint or restore): requeue",
    11: "the checkpoint copy needs host RAM: if RAM (or the job's MemoryMax) is short, requeue instead of pause",
    12: "the monitor dies while a job is paused: state on disk; heavy-gpu-check.timer resumes or requeues it",
    13: "hold with no end: end time default HEAVY_HOLD_DEFAULT_H; expired holds drop; a hold that blocks while the "
        "GPU is idle 10 min: alarm",
    14: "admission race: one admission at a time (gpu/admit.lock); a new job counts at its need for the ramp",
    15: "jobs wait on the RAM gate with the GPU idle: the idle-wait alarm, with the reason",
    16: "non-restartable job (--preempt never): admitted only on its full peak; never paused or requeued",
    17: "prod job waits behind a long low-priority job (#2357): after HEAVY_GPU_PROD_PREEMPT_MIN the lowest-priority "
        "--resumable job that frees enough is stopped and goes back into the queue at once; a job that cannot resume "
        "is never stopped for this",
    18: "a job paused by the pressure governor keeps its GPU memory and another job waits for it (#2757): after "
        "HEAVY_GPU_PAUSED_PREEMPT_MIN the paused --resumable job is stopped and goes back into the queue, behind the "
        "waiter; it never stops a job of its own rank after that (no turns)",
    19: "a --resumable job keeps RAM while the available RAM stays low (#2784, harness/heavy_ram.py; also CPU classes): "
        "it stops itself and goes back into the queue; it starts again when its RAM fits next to the low level",
}
PROD_PREEMPT = 17
PAUSED_PREEMPT = 18
RAM_PREEMPT = 19
PREEMPTS = (PROD_PREEMPT, PAUSED_PREEMPT, RAM_PREEMPT)  # the stopped job waits again at once, with no back-off


# ------------------------------------------------------------------ settings
def mode() -> str:
    """The process's mode: data/heavy/overrides.json (#1872) wins over the environment (an agent keeps the .env value
    of the harness start until the next restart)."""
    return H._gpu_mode()


_live: tuple[float, str] = (0.0, "off")


def mode_live() -> str:
    """The mode as the .env file says it now (read every 30 s), for the monitor of a long-running heavy process: a
    change to "off" in .env stops its monitor at once, without a restart. Without the line: the process's mode()."""
    global _live
    if time.time() - _live[0] < 30:
        return _live[1]
    m = mode()
    if not os.environ.get("HARNESS_NO_DOTENV"):
        try:
            from . import config
            for line in (Path(config.BASE_DIR) / ".env").read_text().splitlines():
                k, _, v = line.partition("=")
                if k.strip() == "HEAVY_GPU_SCHED":
                    v = v.strip().strip("'\"").lower()
                    m = "off" if v not in ("shadow", "on") else min(m, v, key=("off", "shadow", "on").index)
        except (OSError, AttributeError):
            pass
    _live = (time.time(), m)
    return m


def _f(name: str, default: float) -> float:
    v = H.setting(name)
    return max(0.0, v) if v is not None else default


def cfg() -> dict:
    return {"low": _f("HEAVY_GPU_LOW_WATER_GIB", 1.0), "margin": _f("HEAVY_GPU_SCHED_MARGIN_GIB", 0.5),
            "ramp_s": _f("HEAVY_GPU_RAMP_S", 120.0), "pause_max_s": _f("HEAVY_GPU_PAUSE_MAX_S", 900.0),
            "head_s": _f("HEAVY_GPU_HEAD_S", 600.0), "max_jobs": int(_f("HEAVY_GPU_MAX_JOBS", 4)),
            "default_gib": _f("HEAVY_GPU_MEM_GIB", 4.5), "requeue_max": int(_f("HEAVY_GPU_REQUEUE_MAX", 2)),
            "unknown_gib": _f("HEAVY_GPU_UNKNOWN_GIB", 2.0), "unknown_s": _f("HEAVY_GPU_UNKNOWN_S", 600.0),
            "alarm_s": _f("HEAVY_GPU_IDLE_ALARM_S", 600.0), "grow_gib": 0.1, "near_oom_gib": 0.25,
            # #2357: a prod GPU job that waited this long for GPU memory stops a resumable lower-priority job (0: off)
            "prod_preempt_s": _f("HEAVY_GPU_PROD_PREEMPT_MIN", 10.0) * 60,
            # #2757: a GPU job that waited this long for GPU memory stops a resumable job that the pressure governor
            # paused at least this long ago (0: off)
            "paused_preempt_s": _f("HEAVY_GPU_PAUSED_PREEMPT_MIN", 3.0) * 60,
            "preempt_gap_s": 60.0}  # at most one preemption for one waiter in this time (the memory frees slowly)


# ------------------------------------------------------------------ production build reserve (#2357)
# 12-27: heavy kept 4.5 GiB of a fixed 5 GiB reserve for production builds that used 0.5 GiB, and a prod job waited
# 32 min. Now the reserve is the builds' measured peak over a window + a margin, at least a floor, at most the
# configured HEAVY_GPU_BUILD_RESERVE_GIB. The monitor records the builds' use per hour in gpu/build_use.json.
def reserve_cfg() -> dict:
    return {"cap": H.gpu_build_reserve_gib(), "floor": _f("HEAVY_GPU_BUILD_RESERVE_FLOOR_GIB", 1.0),
            "margin": _f("HEAVY_GPU_BUILD_RESERVE_MARGIN_GIB", 0.5),
            "window_h": _f("HEAVY_GPU_BUILD_RESERVE_WINDOW_H", 12.0)}


def _build_use_file() -> Path:
    return gdir() / "build_use.json"


def record_build_use(gib: float, now: float | None = None) -> None:
    """Keep the builds' peak GPU use of each hour (8 days); "since": the first record (the history's start)."""
    now = time.time() if now is None else now
    f = _build_use_file()
    try:
        d = json.loads(f.read_text())
    except (OSError, ValueError):
        d = {}
    hours = d.get("hours") or {}
    h = str(int(now // 3600))
    if h in hours and hours[h] >= round(gib, 2) and d.get("since"):
        return
    hours[h] = max(hours.get(h, 0.0), round(gib, 2))
    cut = int(now // 3600) - 8 * 24
    d = {"since": d.get("since") or now, "hours": {k: v for k, v in hours.items() if int(k) >= cut}}
    try:
        gdir().mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(d))
        tmp.replace(f)
    except OSError:
        pass


_reserve_cache: tuple[float, tuple[float, str]] = (0.0, (0.0, ""))


def build_reserve(now: float | None = None, use_cache: bool = True) -> tuple[float, str]:
    """(GiB kept for production builds, why) = min(cap, max(floor, measured peak over the window + margin)). The cap
    (the configured reserve) while the history is shorter than the window or has a record for less than 90 % of
    its hours (heavy-gpu-check.timer records each minute, the monitor every 10 s)."""
    global _reserve_cache
    now = time.time() if now is None else now
    if use_cache and now - _reserve_cache[0] < 30:
        return _reserve_cache[1]
    c = reserve_cfg()
    cap = c["cap"]
    try:
        d = json.loads(_build_use_file().read_text())
    except (OSError, ValueError):
        d = {}
    hours = {int(k): float(v) for k, v in (d.get("hours") or {}).items()}
    t0 = now - c["window_h"] * 3600
    if c["window_h"] <= 0 or not d.get("since") or float(d["since"]) > t0:
        out = (cap, f"the configured {cap:g} GiB: the builds' GPU use is measured for less than {c['window_h']:g} h")
    elif len([h for h in hours if (h + 1) * 3600 > t0]) < 0.9 * c["window_h"]:
        out = (cap, f"the configured {cap:g} GiB: the builds' GPU use has gaps in the last {c['window_h']:g} h")
    else:
        peak = max([v for h, v in hours.items() if (h + 1) * 3600 > t0] or [0.0])
        val = min(cap, max(c["floor"], peak + c["margin"]))
        out = (val, f"builds' peak {peak:.1f} GiB in {c['window_h']:g} h + {c['margin']:g}, floor {c['floor']:g}, "
                    f"cap {cap:g}")
    _reserve_cache = (now, out)
    return out


def gdir() -> Path:
    return H.DIR / "gpu"


# ------------------------------------------------------------------ learned peaks (I5)
def signature(cls: str, name: str, cmd: str = "") -> str:
    """class + --name (else the start of the command), ids and numbers replaced: one signature for one kind of job."""
    base = (name or cmd[:80]).strip().lower()
    base = re.sub(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", "#", base)
    base = re.sub(r"\b[0-9a-f]{6,}\b", "#", base)
    base = re.sub(r"\d+", "#", base)
    return f"{cls}:{base}"


_INTERP = {"bash", "sh", "zsh", "dash", "env", "nice", "ionice", "taskset", "nohup", "exec", "timeout", "stdbuf",
           "uv", "run", "node", "java", "sudo", "time", "chrt", "xvfb-run"}


def coarse_signature(cls: str, cmd: str) -> str | None:
    """#2141: class + the script of the command without its arguments ("gpu:~/home/.../devs1.sh"): the argument
    variants of one wrapper script (devs1.sh ft 3, devs1.sh c_g4 7) share this RAM history. None: no command."""
    words = str(cmd or "").split()
    cands: list[str] = []
    for i, w in enumerate(words):
        if w == "-m" and i + 1 < len(words):
            script = "-m " + words[i + 1]
            break
        base = os.path.basename(w)
        if w.startswith("-") or ("=" in w and "/" not in w.split("=", 1)[0]) or base in _INTERP \
                or re.fullmatch(r"python[\d.]*|pypy[\d.]*|\d+(\.\d+)?[smhd]?", base):
            continue
        cands.append(w)
        if "/" in w or re.search(r"\.(sh|py|js|rb|pl)$", w):
            script = w
            break
    else:
        script = cands[0] if cands else (words[0] if words else "")
    if not script:
        return None
    script = re.sub(r"\d+", "#", script.strip().lower())
    return f"{cls}:~{script}"


def peaks() -> dict:
    try:
        return json.loads((gdir() / "peaks.json").read_text())
    except (OSError, ValueError):
        return {}


def learn(sig: str, gpu_gib: float | None = None, ram_mib: int | None = None, ram_all_mib: int | None = None,
          ram_uma_mib: int | None = None) -> None:
    """Fold a measured peak into the signature's learned peak (the max of the last runs, newest first wins after 10:
    a job that got smaller is learned smaller after 10 runs). ram: the anon peak of the job's scope; ram_all (#2102):
    the scope's plus that of its labelled containers (the measured RAM admission uses only ram_all).
    ram_uma (#2736): with unified memory, ram_all plus the GPU memory; the RAM admission uses only this key there."""
    if not gpu_gib and not ram_mib and not ram_all_mib and not ram_uma_mib:
        return
    gdir().mkdir(parents=True, exist_ok=True)
    with open(gdir() / "peaks.lock", "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        d = peaks()
        rec = d.get(sig) or {"gpu": [], "ram": []}
        if gpu_gib:
            rec["gpu"] = ([round(float(gpu_gib), 2)] + list(rec.get("gpu") or []))[:10]
        if ram_mib:
            rec["ram"] = ([int(ram_mib)] + list(rec.get("ram") or []))[:10]
        if ram_all_mib:
            rec["ram_all"] = ([int(ram_all_mib)] + list(rec.get("ram_all") or []))[:10]
        if ram_uma_mib:
            rec["ram_uma"] = ([int(ram_uma_mib)] + list(rec.get("ram_uma") or []))[:10]
        rec["t"] = time.time()
        d[sig] = rec
        tmp = gdir() / "peaks.json.tmp"
        tmp.write_text(json.dumps(d))
        tmp.replace(gdir() / "peaks.json")


def learned_gib(sig: str, d: dict | None = None) -> float:
    rec = (peaks() if d is None else d).get(sig) or {}
    return max(rec.get("gpu") or [0.0])


def live_peak(unit: str) -> float:
    """The largest GPU memory the monitor saw for this job's unit (gpu/live_peaks.json)."""
    try:
        return float(json.loads((gdir() / "live_peaks.json").read_text()).get(unit) or 0.0)
    except (OSError, ValueError, TypeError):
        return 0.0


# ------------------------------------------------------------------ snapshot
def _gpu_totals() -> dict | None:
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.total,memory.free,utilization.gpu",
                              "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=20).stdout
        total, free, util = (x.strip() for x in out.splitlines()[0].split(","))
        if not re.match(r"\d", total) and H.unified_ram():  # #2807: gx10: "[N/A]"; the GPU memory is the system RAM
            return {"total": (H.mem_total() or 0) / GIB, "free": _mem_avail() / GIB, "util": float(util), "unified": True}
        return {"total": float(total) / 1024, "free": float(free) / 1024, "util": float(util)}
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def _cls_of(h: dict) -> str:
    return str(h.get("slot", "")).split(".")[0]


def _paused() -> list[dict]:
    out = []
    for p in sorted((gdir() / "paused").glob("*.json")) if (gdir() / "paused").exists() else []:
        try:
            out.append(json.loads(p.read_text()))
        except (OSError, ValueError):
            continue
    return out


def _gov_paused() -> dict[str, float]:
    """{unit: paused since} of the jobs that the pressure governor (heavy_gov) keeps frozen now."""
    from . import heavy_gov
    return {u: float(r.get("since") or 0) for u, r in (heavy_gov.load().get("paused") or {}).items()
            if not r.get("thawed")}


def _mem_avail() -> int:
    return H.mem_available() or 0


def _scope_room(unit: str, limit: int | None) -> int | None:
    """Bytes the job's scope may still take under its MemoryMax (None: no limit or unknown)."""
    if limit is None:
        return None
    for cg in H.CGROUP_ROOT.glob(f"user.slice/user-*.slice/user@*.service/app.slice/{unit}.scope"):
        return max(0, limit - H._current(str(cg.relative_to(H.CGROUP_ROOT))))
    return None


def snapshot(totals: dict | None = None, procs: list[dict] | None = None, held: list[dict] | None = None,
             waits: list[dict] | None = None, now: float | None = None) -> dict | None:
    """One reading of the GPU and of heavy's GPU jobs (None without nvidia-smi)."""
    now = time.time() if now is None else now
    totals = _gpu_totals() if totals is None else totals
    if totals is None:
        return None
    procs = (H.gpu_procs() or []) if procs is None else procs
    held = H.holders() if held is None else held
    waits = H.waiting() if waits is None else waits
    c = cfg()
    protect_classes = compute_cfg()["protect_classes"]
    pk = peaks()
    use: dict = {}
    ctr_units = set()
    for p in procs:
        if p.get("unit"):
            use[p["unit"]] = use.get(p["unit"], 0.0) + p["gib"]
            if p.get("container"):
                ctr_units.add(p["unit"])
    paused = {r.get("unit"): r for r in _paused()}
    gov = _gov_paused()
    jobs, holds = [], []
    for h in held:
        if _cls_of(h) not in H.GPU_CLASSES:
            continue
        if (h.get("name") or "").startswith("hold:"):
            holds.append(h)
            continue
        if not h.get("unit"):
            continue
        sig = h.get("sig") or signature(_cls_of(h), h.get("name") or "", h.get("cmd") or "")
        declared = float(h["gpu_mem"]) if isinstance(h.get("gpu_mem"), (int, float)) else c["default_gib"]
        limit = H.parse_mem(h.get("mem") or "")
        jobs.append({"unit": h["unit"], "pid": h.get("pid"), "cls": _cls_of(h), "prio": h.get("prio") or "normal",
                     "first": bool(h.get("first")),  # placeframe work item 2526: phone first in every rule
                     "since": float(h.get("run_since") or h.get("since") or now), "declared": declared,
                     "need": max(declared, learned_gib(sig, pk)), "use": use.get(h["unit"], 0.0),
                     "pausable": bool(h.get("pausable")) and h["unit"] not in ctr_units,
                     "resumable": bool(h.get("resumable")), "preempts": int(h.get("preempts") or 0),
                     "preempt": h.get("preempt") or ("never" if H.is_prod(h.get("prio")) else "requeue"),
                     "requeues": int(h.get("requeues") or 0), "sig": sig, "name": h.get("name") or h.get("cmd", "")[:60],
                     "paused": h["unit"] in paused, "gov_paused": gov.get(h["unit"]), "limit": limit, "container": h["unit"] in ctr_units})
    hs = H.holds(held)
    wl = []
    for w in waits:
        if w.get("class") not in H.GPU_CLASSES or (w.get("name") or "").startswith("hold:"):
            continue
        sig = w.get("sig") or signature(w["class"], w.get("name") or "", w.get("cmd") or "")
        declared = float(w["gpu_mem"]) if isinstance(w.get("gpu_mem"), (int, float)) else c["default_gib"]
        wl.append({"pid": w.get("pid"), "cls": w["class"], "prio": w.get("prio") or "normal",
                   "first": bool(w.get("first")),  # placeframe work item 2526
                   # #2757: a job stopped while it was paused waits again from its stop, behind the job it made room for
                   "since": float(w.get("queue_since") or w.get("since") or now),
                   "need": max(declared, learned_gib(sig, pk)), "declared": declared,
                   "gpu_wait_s": float(w.get("gpu_wait_s") or 0), "paused_stops": int(w.get("paused_stops") or 0),
                   "reason": w.get("reason") or H.wait_reason(str(w.get("why") or ""), w.get("blocked")),
                   "requeues": 0 if w.get("queue_since") else int(w.get("requeues") or 0),
                   "sig": sig, "name": w.get("name") or w.get("cmd", "")[:60],
                   "hold": hold_wait(hs, w["class"], w.get("prio"), w.get("mem"), now) if w.get("reason") == "hold"
                   else None})
    kept, _ = H.build_gpu_kept(procs, held)
    need_reserve = max([H.gpu_build_reserve_gib(), *[float(h["gpu_gib"]) for h in H.gpu_holds(held)
                                                     if isinstance(h.get("gpu_gib"), (int, float))]])
    heavy_units = {j["unit"] for j in jobs}
    # protected: containers (localizer, reconstructor) and heavy jobs of other classes (e.g. the prod ingest's GPU use)
    protected = sum(p["gib"] for p in procs if p.get("unit") not in heavy_units and (p.get("container") or p.get("unit")))
    unknown = [{"pid": p["pid"], "gib": round(p["gib"], 2), "name": p.get("name"), "unit": p.get("unit")}
               for p in procs if not p.get("container") and not p.get("unit")
               and not any(str(h.get("cgroup") or "~").rstrip("/") in (p.get("cgroup") or "") for h in holds)]
    return {"t": now, **totals, "jobs": jobs, "waiters": wl, "holds": holds, "paused": list(paused.values()),
            "kept": kept, "reserve": need_reserve, "protected": protected, "unknown": unknown,
            "mem_avail": _mem_avail(), "build_used": H.build_gpu_used(procs, held),
            # #2509: the compute yield needs the owner of each GPU process
            "procs": procs, "unit_prio": {h["unit"]: h.get("prio") or "normal" for h in held if h.get("unit")},
            # placeframe work item 2526: the "first" mark of each unit (phone first also in the compute yield)
            "unit_first": {h["unit"]: True for h in held if h.get("unit") and h.get("first")},
            # #2807: the units with burst protection (--protect-compute, or their class has it)
            "unit_protect": {h["unit"]: True for h in held if h.get("unit") and
                             (h.get("protect_compute") or _cls_of(h) in protect_classes)}}


# ------------------------------------------------------------------ admission (plan)
NEW_GATES = ("slot", "gpu-mem", "hold")  # waits the new rule decides itself; ram, paging, health, prio, backoff stay
# #2000: waits for the machine (RAM rule, paging, system health), not for the GPU. The GPU idle while every waiter waits
# for one of them is a correct wait: idle_wait does not fire on it (the seconds stay in idle_wait_s and its reasons).
MACHINE_GATES = ("ram", "paging", "health")


def ramp_pending(j: dict, now: float, c: dict) -> float:
    """GiB a running job may still take in its ramp: its need until it ran ramp_s or reached the need (14)."""
    if j.get("paused") or now - j["since"] >= c["ramp_s"] or j["use"] >= j["need"]:
        return 0.0
    return max(0.0, j["need"] - j["use"])


def queue(waiters: list[dict], now: float, c: dict) -> list[dict]:
    """Queue order: priority, then jobs requeued requeue_max times (3), then the oldest."""
    return sorted(waiters, key=lambda w: (-H.rank(w), -(w["requeues"] >= c["requeue_max"]),
                                          w["since"]))


def plan(s: dict, c: dict | None = None, now: float | None = None) -> list[dict]:
    """The verdict for each GPU waiter, in queue order: {pid, verdict: admit|wait|reject, why, scenario}.
    Admitted waiters take their need from the room of the ones after them (a greedy pass)."""
    c = cfg() if c is None else c
    now = s["t"] if now is None else now
    pending = sum(ramp_pending(j, now, c) for j in s["jobs"])
    room = s["free"] - s["kept"] - pending - c["low"]  # a job at its peak leaves margin + low water free
    running = {cls: sum(1 for j in s["jobs"] if j["cls"] == cls) for cls in H.GPU_CLASSES}
    out, head_reserved = [], False
    for w in queue(s["waiters"], now, c):
        need = w["need"] + c["margin"]
        v = {"pid": w["pid"], "cls": w["cls"], "need": round(w["need"], 2), "name": w["name"], "reason": w["reason"]}
        if need > s["total"] - s["reserve"]:
            out.append({**v, "verdict": "reject", "scenario": 5,
                        "why": f"needs {need:.1f} GiB, more than the GPU has without the reserve "
                               f"({s['total']:.1f} - {s['reserve']:.1f} GiB)"})
            continue
        if w["reason"] not in NEW_GATES:
            out.append({**v, "verdict": "wait", "why": f"old gate: {w['reason']}"})
            continue
        if w["reason"] == "hold" and w.get("hold"):
            out.append({**v, "verdict": "wait", "why": f"hold: {w['hold']}"})
            continue
        if s["paused"]:
            out.append({**v, "verdict": "wait", "why": "a job is paused: no new GPU admissions until it resumes"})
            continue
        if running.get(w["cls"], 0) >= c["max_jobs"]:
            out.append({**v, "verdict": "wait", "why": f"{c['max_jobs']} {w['cls']} jobs run (HEAVY_GPU_MAX_JOBS)"})
            continue
        if need <= room:
            room -= need
            running[w["cls"]] = running.get(w["cls"], 0) + 1
            out.append({**v, "verdict": "admit", "why": f"fits: {need:.1f} GiB <= {room + need:.1f} GiB room"})
            continue
        head = now - w["since"] >= c["head_s"] or w["requeues"] >= c["requeue_max"]
        if head and not head_reserved:  # 4: the head's need is kept free for it; others start only next to it
            head_reserved = True
            room -= need
            out.append({**v, "verdict": "wait", "scenario": 4,
                        "why": f"head of the queue: {need:.1f} GiB reserved for it (room {room + need:.1f} GiB)"})
            continue
        out.append({**v, "verdict": "wait", "why": f"GPU memory: needs {need:.1f} GiB, room {max(room, 0):.1f} GiB "
                                                   f"(free {s['free']:.1f} - kept {s['kept']:.1f} - ramp {pending:.1f} - low water {c['low']:.1f})"})
    return out


# ------------------------------------------------------------------ low water (pause / requeue choice)
def _victims(s: dict, c: dict) -> list[dict]:
    """Jobs that may be requeued, youngest first (I4): not prod, not --preempt never, not requeued requeue_max times."""
    vs = [j for j in s["jobs"] if not H.is_prod(j["prio"]) and j["preempt"] != "never" and j["requeues"] < c["requeue_max"]]
    return sorted(vs, key=lambda j: -j["since"])


def ckpt_ram_ok(j: dict, s: dict, c: dict) -> bool:
    """11: the checkpoint copy (the job's VRAM) fits in the host RAM (MemAvailable - 2 GiB) and in its MemoryMax."""
    b = j["use"] * GIB
    if s["mem_avail"] - b < 2 * GIB:
        return False
    room = j.get("scope_room")
    return room is None or room >= b + 0.5 * GIB


def low_water(s: dict, prev: dict | None, c: dict | None = None) -> list[dict]:
    """The actions when free GPU memory is below the low-water mark: [{action: pause|requeue|resume|none, unit,
    scenario, why}]. prev: the snapshot of about 5 s before (growth). Also the pause limit (2) and the resume."""
    c = cfg() if c is None else c
    now, acts = s["t"], []
    paused = s["paused"]
    for p in paused:  # 2: pause limit
        if now - float(p.get("t") or now) > c["pause_max_s"]:
            acts.append({"action": "requeue", "unit": p["unit"], "scenario": 2,
                         "why": f"paused {now - float(p['t']):.0f} s > {c['pause_max_s']:.0f} s"})
    if s["free"] >= c["low"]:
        for p in paused:  # resume when its VRAM fits again (no admission meanwhile)
            if not any(a["unit"] == p["unit"] for a in acts) and \
                    s["free"] - c["margin"] - c["low"] >= float(p.get("vram_gib") or 0) and p.get("method") == "ckpt":
                acts.append({"action": "resume", "unit": p["unit"], "scenario": 0,
                             "why": f"{s['free']:.1f} GiB free >= its {float(p.get('vram_gib') or 0):.1f} GiB + margin"})
            elif p.get("method") == "sigstop" and s["free"] >= c["low"] + c["margin"]:
                acts.append({"action": "resume", "unit": p["unit"], "scenario": 0, "why": "room again"})
        return acts
    before = {j["unit"]: j["use"] for j in (prev or {}).get("jobs", [])}
    growers = [j for j in s["jobs"] if not j["paused"] and j["use"] - before.get(j["unit"], j["use"]) > c["grow_gib"]]
    prot_grew = s["protected"] - (prev or {}).get("protected", s["protected"]) > c["grow_gib"]
    victims = _victims(s, c)
    vic_units = {v["unit"] for v in victims}
    why = f"free {s['free']:.2f} GiB < low water {c['low']:.1f} GiB"
    if prot_grew or (not growers and s["protected"] > (prev or {}).get("protected", s["protected"])):
        v = next((v for v in victims if not v["paused"] or any(p.get("method") == "sigstop" and p["unit"] == v["unit"]
                                                                for p in paused)), None)
        return acts + [{"action": "requeue" if v else "none", "unit": v["unit"] if v else None, "scenario": 7,
                        "why": why + "; a protected process (localizer/reconstructor) grew"}]
    if paused:  # the pause token is in use (1, 9): requeue the youngest of the growers and a paused job with VRAM
        cands = [v for v in victims if v["unit"] in {g["unit"] for g in growers}
                 or any(p["unit"] == v["unit"] and p.get("method") == "sigstop" for p in paused)]
        v = cands[0] if cands else (victims[0] if victims else None)
        return acts + [{"action": "requeue" if v else "none", "unit": v["unit"] if v else None, "scenario": 1,
                        "why": why + "; a job is paused already (one paused job at most)"}]
    growers.sort(key=lambda j: -(j["use"] - before.get(j["unit"], j["use"])))
    pausable = [g for g in growers if g["pausable"] and g["preempt"] != "never" and not H.is_prod(g["prio"])
                and g["requeues"] < c["requeue_max"]]  # I4: after 2 requeues it runs on its full peak
    left = s["free"]
    if pausable:
        g = pausable[0]
        if ckpt_ram_ok(g, s, c):
            acts.append({"action": "pause", "unit": g["unit"], "scenario": 9 if len(growers) > 1 else 0,
                         "why": why + f"; it grows ({before.get(g['unit'], 0):.1f} -> {g['use']:.1f} GiB)",
                         "vram_gib": round(g["use"], 2)})
            left += g["use"]
        else:
            acts.append({"action": "requeue" if g["unit"] in vic_units else "none", "unit": g["unit"], "scenario": 11,
                         "why": why + f"; no host RAM for its {g['use']:.1f} GiB checkpoint"})
            left += g["use"] if g["unit"] in vic_units else 0
    if left < c["low"]:
        done = {a["unit"] for a in acts}
        rest = [v for v in victims if v["unit"] in {g["unit"] for g in growers} and v["unit"] not in done] or \
               [v for v in victims if v["unit"] not in done]
        v = rest[0] if rest else None
        acts.append({"action": "requeue" if v else "none", "unit": v["unit"] if v else None,
                     "scenario": 9 if growers and len(growers) > 1 else 0,
                     "why": why + ("; the youngest job that may be requeued" if v else
                                   "; no job may be paused or requeued (prod, --preempt never, or requeued 2 times)")})
    return acts


# ------------------------------------------------------------------ preemption (#2357, #2757)
def _short_of_memory(v: dict) -> bool:
    """The verdict of plan() is a wait for GPU memory (not a hold, the RAM, a memory-paused job, the job limit)."""
    return v.get("verdict") == "wait" and (v.get("scenario") == 4 or str(v.get("why", "")).startswith("GPU memory"))


def prod_preempt(s: dict, verdicts: list[dict], c: dict | None = None, now: float | None = None) -> list[dict]:
    """17: the oldest prod GPU waiter that waited prod_preempt_s and does not fit by GPU memory. Stop the
    lowest-priority running --resumable job (not prod, not --preempt never) whose GPU use frees enough; of those, the
    one that uses the least. A job that cannot resume is never stopped for this. [] or one requeue action."""
    c = cfg() if c is None else c
    now = s["t"] if now is None else now
    if c["prod_preempt_s"] <= 0:
        return []
    by_pid = {v["pid"]: v for v in verdicts}
    pending = sum(ramp_pending(j, now, c) for j in s["jobs"])
    room = s["free"] - s["kept"] - pending - c["low"]
    for w in sorted(s["waiters"], key=lambda w: w["since"]):
        v = by_pid.get(w["pid"]) or {}
        if not H.is_prod(w["prio"]) or now - w["since"] < c["prod_preempt_s"] or not _short_of_memory(v):
            continue  # not long enough, or it waits for something else: a stop would not help
        short = w["need"] + c["margin"] - room
        if short <= 0:
            continue
        cands = [j for j in s["jobs"] if j.get("resumable") and not H.is_prod(j["prio"]) and j["preempt"] != "never"
                 and not j["paused"] and j["use"] >= short]
        if not cands:
            return [{"action": "none", "unit": None, "scenario": PROD_PREEMPT, "waiter": w["pid"],
                     "why": f"prod job {w['name']} waited {(now - w['since']) / 60:.0f} min for {short:.1f} GiB more; "
                            "no resumable lower-priority job frees enough"}]
        j = min(cands, key=lambda j: (H.rank(j), j["use"], -j["since"]))
        return [{"action": "requeue", "unit": j["unit"], "scenario": PROD_PREEMPT, "waiter": w["pid"],
                 "victim": j["name"], "victim_prio": j["prio"], "victim_gib": round(j["use"], 2),
                 "why": f"prod job {w['name']} waited {(now - w['since']) / 60:.0f} min for GPU memory "
                        f"({short:.1f} GiB short); this {j['prio']} --resumable job frees {j['use']:.1f} GiB and "
                        "goes back into the queue at once"}]
    return []


def _slot_free(w: dict, s: dict, gone: set) -> bool:
    """A slot for the waiter after the jobs "gone" stopped: a normal one, or an extra one (plan() checks their number)."""
    used = sum(1 for j in s["jobs"] if j["cls"] == w["cls"] and j["unit"] not in gone) + \
        sum(1 for h in s["holds"] if _cls_of(h) == w["cls"])
    sl = H.slots()
    return used < sl.get(w["cls"], sl["default"]) or extra_slot_blocked(w["cls"], w, held=s["holds"]) is None


def paused_preempt(s: dict, verdicts: list[dict], c: dict | None = None, now: float | None = None,
                   skip=()) -> list[dict]:
    """18 (#2757): the requeue actions for the first waiter (queue order) that waited paused_preempt_s for GPU memory
    and starts when paused jobs give theirs back. A victim is paused by the pressure governor for paused_preempt_s,
    --resumable, not prod, not --preempt never, holds GPU memory and does not outrank the waiter.
    - "Starts": plan() of the GPU without the victims admits the waiter (so a job ahead of it in the queue counts),
      and it has a slot. Its reason is gpu-mem only after the RAM, governor, priority and disk gates let it pass.
    - No turns: the victim waits again behind the waiter ("queue_since"), and a job that this rule stopped
      ("paused_stops") stops only jobs of a lower rank.
    skip: units that are stopped already."""
    c = cfg() if c is None else c
    now = s["t"] if now is None else now
    limit = c["paused_preempt_s"]
    if limit <= 0:
        return []
    cands = [j for j in s["jobs"] if j.get("gov_paused") and now - j["gov_paused"] >= limit and j.get("resumable")
             and not H.is_prod(j["prio"]) and j["preempt"] != "never" and not j["paused"] and j["use"] > 0
             and j["unit"] not in skip]
    if not cands:
        return []
    by_pid = {v["pid"]: v for v in verdicts}

    def starts(w: dict, vs: list[dict]) -> bool:
        gone = {j["unit"] for j in vs}
        after = {**s, "free": s["free"] + sum(j["use"] for j in vs),
                 "jobs": [j for j in s["jobs"] if j["unit"] not in gone]}
        v = next(v for v in plan(after, c, now) if v["pid"] == w["pid"])
        return v["verdict"] == "admit" and _slot_free(w, s, gone)

    for w in queue(s["waiters"], now, c):
        if w["reason"] != "gpu-mem" or w.get("gpu_wait_s", 0) < limit or not _short_of_memory(by_pid.get(w["pid"]) or {}):
            continue
        mine = sorted((j for j in cands if not H.outranks(j, w)
                       and (not w.get("paused_stops") or H.outranks(w, j))), key=lambda j: (H.rank(j), j["use"]))
        vs = next(([j] for j in mine if starts(w, [j])), None)
        if vs is None and len(mine) > 1 and starts(w, mine):  # one is not enough: all, less those that are not needed
            vs = mine
            for j in reversed(mine):
                fewer = [x for x in vs if x is not j]
                if fewer and starts(w, fewer):
                    vs = fewer
        if vs:
            return [{"action": "requeue", "unit": j["unit"], "scenario": PAUSED_PREEMPT, "waiter": w["pid"],
                     "victim": j["name"], "victim_prio": j["prio"], "victim_gib": round(j["use"], 2),
                     "why": f"{w['prio']} job {w['name']} waited {w['gpu_wait_s'] / 60:.0f} min for GPU memory; this "
                            f"{j['prio']} --resumable job is paused by the pressure governor for "
                            f"{(now - j['gov_paused']) / 60:.0f} min and holds {j['use']:.1f} GiB; it goes back into "
                            "the queue behind that job (#2757)"} for j in vs]
    return []


def log_preempt_stop(a: dict, held: list[dict] | None = None) -> None:
    """A preemption in heavy's stops log (stops.jsonl, `heavy status`), as a `heavy stop` would write it."""
    h = next((h for h in (H.holders() if held is None else held) if h.get("unit") == a["unit"]), {})
    paused = a["scenario"] == PAUSED_PREEMPT
    rec = {"ts": time.time(), "by": "heavy RAM rule (#2784)" if a["scenario"] == RAM_PREEMPT else
           f"heavy gpu scheduler ({'#2757' if paused else '#2357'})", "why": a["why"], "unit": a["unit"],
           "pid": h.get("pid"), "class": str(h.get("slot", "")).split(".")[0] or None, "prio": h.get("prio"),
           "who": h.get("who"), "name": h.get("name"), "cmd": h.get("cmd"),
           "state": "paused" if paused else "running",
           "rerun": "automatic: back in the queue at once (resumable)", "scenario": a["scenario"]}
    try:
        H.DIR.mkdir(parents=True, exist_ok=True)
        with H._stops().open("a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass


# ------------------------------------------------------------------ actions (mode on)
def _cc() -> str | None:
    return shutil.which("cuda-checkpoint") or (str(p) if (p := Path.home() / ".local/bin/cuda-checkpoint").exists()
                                               else None)


def _cc_run(args: list[str], timeout: float = 120) -> bool:
    cc = _cc()
    if not cc:
        return False
    try:
        return subprocess.run([cc, *args], capture_output=True, timeout=timeout).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _signal_scope(unit: str, sig: str) -> None:
    if H._JOB_UNIT.fullmatch(unit):  # only a heavy job's own scope, by name
        subprocess.run(["systemctl", "--user", "kill", f"--signal={sig}", f"{unit}.scope"], capture_output=True,
                       timeout=30)


def _gpu_pids(unit: str) -> list[int]:
    return [p["pid"] for p in (H.gpu_procs() or []) if p.get("unit") == unit and not p.get("container")]


def pause(unit: str, why: str, vram_gib: float) -> str:
    """Pause a job: checkpoint each GPU process (lock with timeout, checkpoint), then SIGSTOP the scope. Returns
    "ckpt", "sigstop" (no cuda-checkpoint) or "" (failed: the caller requeues, 10)."""
    compute_continue(unit)  # #2509: a checkpoint of a stopped process blocks; the memory pause owns the stop now
    pids = _gpu_pids(unit)
    method = "ckpt" if _cc() else "sigstop"
    done: list[int] = []
    if method == "ckpt":
        for pid in pids:
            if _cc_run(["--action", "lock", "--pid", str(pid), "--timeout", "10000"], 30) and \
                    _cc_run(["--action", "checkpoint", "--pid", str(pid)]):
                done.append(pid)
                continue
            _cc_run(["--action", "unlock", "--pid", str(pid)], 30)
            for d in done:
                _cc_run(["--action", "restore", "--pid", str(d)]) and _cc_run(["--action", "unlock", "--pid", str(d)])
            return ""
    _signal_scope(unit, "SIGSTOP")
    rec = {"unit": unit, "t": time.time(), "why": why, "method": method, "pids": done or pids, "vram_gib": vram_gib,
           "by": os.getpid()}
    (gdir() / "paused").mkdir(parents=True, exist_ok=True)
    (gdir() / "paused" / f"{unit}.json").write_text(json.dumps(rec))
    return method


def resume(rec: dict) -> bool:
    """SIGCONT, then restore + unlock each checkpointed process. False: a restore failed (the caller requeues, 10)."""
    unit = rec["unit"]
    _signal_scope(unit, "SIGCONT")
    ok = True
    if rec.get("method") == "ckpt":
        for pid in rec.get("pids") or []:
            if Path(f"/proc/{pid}").exists():
                ok = _cc_run(["--action", "restore", "--pid", str(pid)]) and \
                    _cc_run(["--action", "unlock", "--pid", str(pid)], 30) and ok
    (gdir() / "paused" / f"{unit}.json").unlink(missing_ok=True)
    return ok


def thaw_if_paused(unit: str) -> None:
    """Before a stop: a paused job gets SIGCONT (heavy._stop_unit); its record is removed. #2509: also a job that the
    compute yield stopped."""
    compute_continue(unit)
    p = gdir() / "paused" / f"{unit}.json"
    if p.exists():
        _signal_scope(unit, "SIGCONT")
        p.unlink(missing_ok=True)


# ------------------------------------------------------------------ compute yield (#2509)
# 12-29: the low-priority signage VLM job took 61 % of the SM time and the matching of build 741fa03b ran 2.1x
# slower. The memory rules never act on compute. Now the monitor stops (SIGSTOP of the scope, as a SIGSTOP pause) a
# running GPU job of HEAVY_GPU_COMPUTE_PRIOS while a GPU process of a higher rank (heavy.PRIOS: the --prio of a heavy
# job; a container or a build hold's cgroup ranks as prod) uses the SM. The job keeps its GPU memory. A systemd stop
# of a SIGSTOPped scope works (systemd sends SIGCONT with SIGTERM); a frozen scope (systemctl freeze) refuses a stop,
# so the yield does not use the cgroup freezer. Records: gpu/compute/<unit>.json ({"stopped": true} while stopped;
# {"stopped": false, "run_until": t} for the run window after the pause limit).
def compute_cfg() -> dict:
    cf = H.config
    # overrides.json first: a running monitor takes a change at its next tick
    prios = (H.override("HEAVY_GPU_COMPUTE_PRIOS") or os.environ.get("HEAVY_GPU_COMPUTE_PRIOS")
             or cf.HEAVY_GPU_COMPUTE_PRIOS)
    # overrides.json first: the class of a service that runs already gets the protection at once
    classes = (H.override("HEAVY_GPU_PROTECT_CLASSES") or os.environ.get("HEAVY_GPU_PROTECT_CLASSES")
               or cf.HEAVY_GPU_PROTECT_CLASSES)
    return {"sm_pct": _f("HEAVY_GPU_COMPUTE_SM_PCT", cf.HEAVY_GPU_COMPUTE_SM_PCT),
            "busy_s": _f("HEAVY_GPU_COMPUTE_BUSY_S", cf.HEAVY_GPU_COMPUTE_BUSY_S),
            "quiet_s": _f("HEAVY_GPU_COMPUTE_QUIET_S", cf.HEAVY_GPU_COMPUTE_QUIET_S),
            "pause_max_s": _f("HEAVY_GPU_COMPUTE_PAUSE_MAX_S", cf.HEAVY_GPU_COMPUTE_PAUSE_MAX_S),
            "run_s": _f("HEAVY_GPU_COMPUTE_RUN_S", cf.HEAVY_GPU_COMPUTE_RUN_S),
            "prios": {x.strip().lower() for x in prios.split(",") if x.strip()},
            "protect_sm_pct": _f("HEAVY_GPU_PROTECT_SM_PCT", cf.HEAVY_GPU_PROTECT_SM_PCT),
            "protect_classes": {x.strip() for x in classes.split(",") if x.strip()}}


def sm_use() -> dict[int, float] | None:
    """The SM % of each GPU process now (nvidia-smi pmon, one sample, about 0.1 s). None: no reading."""
    try:
        out = subprocess.run(["nvidia-smi", "pmon", "-c", "1", "-s", "u"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return parse_pmon(out.stdout)


def parse_pmon(text: str) -> dict[int, float]:
    res: dict[int, float] = {}
    for line in text.splitlines():
        parts = line.split()
        if line.lstrip().startswith("#") or len(parts) < 4 or not parts[1].isdigit():
            continue
        try:
            v = float(parts[3])
        except ValueError:  # "-": no sample in this period
            v = 0.0
        res[int(parts[1])] = res.get(int(parts[1]), 0.0) + v
    return res


def prio_rank(prio: str | None, first: bool = False) -> int:
    """The rank of a --prio for the compute yield: heavy.rank (work item 2523: the one scale of all heavy rules).
    Placeframe work item 2526 (user 12-29: phone and user-review work first everywhere): the "first" mark of #2515
    counts here too (first: the job has the mark)."""
    return H.rank({"prio": prio, "first": first})


def compute_busy(s: dict, sm: dict[int, float], c: dict) -> tuple[int, str]:
    """(the highest rank of a GPU process that uses at least c["sm_pct"] % SM now, -1: none; the text of those
    processes). A process of a heavy job has the rank of its --prio; a container or a process in a build hold's cgroup
    ranks as prod; other processes do not count (unknown owner)."""
    prio_of = s.get("unit_prio") or {}
    first_of = s.get("unit_first") or {}
    hold_cgs = [str(h["cgroup"]).rstrip("/") for h in s.get("holds") or [] if h.get("cgroup")]
    best, names = -1, []
    for p in s.get("procs") or []:
        v = sm.get(p["pid"], 0.0)
        if v < c["sm_pct"] or c["sm_pct"] <= 0:
            continue
        if p.get("unit") and p["unit"] in prio_of:
            if str(prio_of[p["unit"]]).lower() in c.get("prios", ()):  # a job that yields does not count
                continue
            r = prio_rank(prio_of[p["unit"]], bool(first_of.get(p["unit"])))
        elif p.get("container"):
            r = H.rank({"container": True}, first=False)
        elif any(p.get("cgroup", "").startswith(cg) for cg in hold_cgs):
            r = H.rank({"hold": True}, first=False)
        else:
            continue
        best = max(best, r)
        names.append(f"{p.get('container') or p.get('unit') or p.get('name')} {v:.0f} % SM")
    return best, ", ".join(names)


# #2807: burst protection. Gemma on gx10 answers a caller in bursts of about 1 s with pauses. The rule above does not see
# them (half of the samples, 10 % SM), and it stops only low jobs. For a protected job one busy sample is enough, and
# every GPU job of a lower --prio stops. The "first" mark does not count here: a prod job never stops for a prod job.
def guard_rank(s: dict) -> int:
    """The highest --prio rank of a running protected job (-1: none). GPU jobs of a lower rank stop for its bursts."""
    prio_of = s.get("unit_prio") or {}
    return max((prio_rank(prio_of.get(u)) for u in s.get("unit_protect") or {}), default=-1)


def protect_busy(s: dict, sm: dict[int, float], c: dict) -> tuple[int, str]:
    """(the highest --prio rank of a protected job that uses the GPU now, -1: none; the text of those processes)."""
    prio_of, best, names = s.get("unit_prio") or {}, -1, []
    for p in s.get("procs") or []:
        v = sm.get(p["pid"], 0.0)
        if p.get("unit") in (s.get("unit_protect") or {}) and v > 0 and v >= c["protect_sm_pct"]:
            best = max(best, prio_rank(prio_of.get(p["unit"])))
            names.append(f"{p['unit']} {v:.0f} % SM (protected)")
    return best, ", ".join(names)


def _cdir() -> Path:
    return gdir() / "compute"


def compute_records() -> list[dict]:
    out = []
    for p in sorted(_cdir().glob("*.json")) if _cdir().exists() else []:
        try:
            out.append(json.loads(p.read_text()))
        except (OSError, ValueError):
            continue
    return out


def _compute_write(rec: dict) -> None:
    _cdir().mkdir(parents=True, exist_ok=True)
    tmp = _cdir() / f"{rec['unit']}.tmp"
    tmp.write_text(json.dumps(rec))
    tmp.replace(_cdir() / f"{rec['unit']}.json")


def compute_stop(unit: str, why: str, now: float | None = None) -> None:
    """Stop the job's scope for the compute yield (SIGSTOP) and keep the record."""
    _compute_write({"unit": unit, "t": time.time() if now is None else now, "why": why, "stopped": True,
                    "by": os.getpid()})
    _signal_scope(unit, "SIGSTOP")


def compute_continue(unit: str, run_until: float | None = None) -> bool:
    """SIGCONT of a job that the compute yield stopped. run_until: keep a record of the run window (no stop before
    it). True: the job was stopped."""
    p = _cdir() / f"{unit}.json"
    try:
        rec = json.loads(p.read_text())
    except (OSError, ValueError):
        return False
    stopped = bool(rec.get("stopped"))
    if stopped:
        _signal_scope(unit, "SIGCONT")
    if run_until is not None:
        _compute_write({"unit": unit, "t": rec.get("t"), "stopped": False, "run_until": run_until})
    else:
        p.unlink(missing_ok=True)
    return stopped


def compute_plan(s: dict, hist: list[tuple[float, int]], last_above: dict[int, float], own_last: dict[str, float],
                 recs: dict[str, dict], c: dict, now: float, since: float,
                 last_prot: dict[int, float] | None = None) -> list[dict]:
    """The compute yield actions of one tick: {"action": "stop" | "continue" | "window" | "drop", "unit", "why"}.
    hist: (t, rank of the busiest higher user) samples of the last busy_s; last_above[r]: the last time a process of a
    rank above r used the SM (since: the monitor's start, the default); own_last[unit]: the last time the job itself
    used the SM. last_prot[r] (#2807): the last time a protected job of a --prio rank above r used the GPU."""
    acts = []
    jobs = {j["unit"]: j for j in s["jobs"]}
    last_prot = last_prot or {}
    guard = guard_rank(s)
    for unit, rec in recs.items():
        j = jobs.get(unit)
        if j is None:  # the job ended (SIGCONT all the same: a job missing from one reading must not stay stopped)
            acts.append({"action": "continue", "unit": unit, "why": "the job is not in the GPU jobs"})
            continue
        if j.get("paused"):  # a memory pause owns its SIGSTOP now
            acts.append({"action": "drop", "unit": unit, "why": "memory pause"})
            continue
        if not rec.get("stopped"):
            if float(rec.get("run_until") or 0) <= now:
                acts.append({"action": "drop", "unit": unit, "why": "run window ended"})
            continue
        r = prio_rank(j["prio"], bool(j.get("first")))
        age = now - float(rec.get("t") or now)
        quiet = now - last_above.get(r, since)
        guarded = guard > prio_rank(j["prio"])
        if guarded:  # #2807: only the protected jobs count for a job that the normal rule never stops
            quiet_p = now - last_prot.get(prio_rank(j["prio"]), since)
            quiet = min(quiet, quiet_p) if j["prio"] in c["prios"] else quiet_p
        if c["sm_pct"] <= 0 or not (guarded or j["prio"] in c["prios"]):
            acts.append({"action": "continue", "unit": unit, "why": "the compute yield is off for this job"})
        elif quiet >= c["quiet_s"]:
            acts.append({"action": "continue", "unit": unit,
                         "why": f"no GPU use of a higher rank for {quiet:.0f} s (stopped {age:.0f} s)"})
        elif age >= c["pause_max_s"]:
            acts.append({"action": "window", "unit": unit, "run_until": now + c["run_s"],
                         "why": f"stopped {age:.0f} s (limit {c['pause_max_s']:.0f} s); it runs at least "
                                f"{c['run_s']:.0f} s now"})
    if c["sm_pct"] <= 0:
        return acts
    recent = [h for h in hist if now - h[0] <= c["busy_s"]]
    for j in s["jobs"]:
        guarded = guard > prio_rank(j["prio"])
        if j["unit"] in recs or not (guarded or j["prio"] in c["prios"]) or j.get("paused") or j.get("container"):
            continue
        if now - own_last.get(j["unit"], -1e18) > c["busy_s"]:  # it does not use the SM now: nothing to share
            continue
        ago = now - last_prot.get(prio_rank(j["prio"]), -1e18)
        if guarded and ago < c["quiet_s"]:  # #2807: also a job that starts between two bursts of a call
            acts.append({"action": "stop", "unit": j["unit"], "name": j["name"], "protect": True,
                         "why": f"a protected job of a higher priority used the GPU {ago:.0f} s ago"})
            continue
        if j["prio"] not in c["prios"]:
            continue
        r = prio_rank(j["prio"], bool(j.get("first")))
        above = [h for h in recent if h[1] > r]
        if len(recent) >= 3 and len(above) >= 0.5 * len(recent):
            acts.append({"action": "stop", "unit": j["unit"], "name": j["name"],
                         "why": f"a GPU user of a higher rank used the SM in {len(above)} of {len(recent)} samples "
                                f"of the last {c['busy_s']:.0f} s"})
    return acts


def requeue(unit: str, pid, why: str, scenario: int) -> None:
    """Mark the job for a rerun (its heavy process reads gpu/requeue/<pid>.json) and stop its scope (in a thread)."""
    try:
        (gdir() / "requeue").mkdir(parents=True, exist_ok=True)
        (gdir() / "requeue" / f"{pid}.json").write_text(json.dumps({"t": time.time(), "why": why,
                                                                     "scenario": scenario, "unit": unit}))
    except OSError:
        return
    sig = None
    try:
        sig = next((h.get("sig") for h in H.holders() if h.get("unit") == unit), None)
    except Exception:  # noqa: BLE001
        pass
    if sig:
        learn(sig, gpu_gib=live_peak(unit))
    thaw_if_paused(unit)
    threading.Thread(target=H._stop_unit, args=(unit,), daemon=True).start()


def take_requeue_mark(pid: int) -> dict | None:
    p = gdir() / "requeue" / f"{pid}.json"
    try:
        rec = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    p.unlink(missing_ok=True)
    return rec


# ------------------------------------------------------------------ logs
def _day(t: float) -> str:
    return time.strftime("%Y%m%d", time.localtime(t))


def _append(kind: str, rec: dict) -> None:
    try:
        gdir().mkdir(parents=True, exist_ok=True)
        with open(gdir() / f"{kind}-{_day(rec.get('t') or time.time())}.jsonl", "a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass


def event(rec: dict) -> None:
    _append("events", {"t": time.time(), "mode": mode(), **rec})


def _prune() -> None:
    cut = _day(time.time() - KEEP_DAYS * 86400)
    for p in gdir().glob("*-*.jsonl") if gdir().exists() else []:
        m = re.search(r"-(\d{8})\.jsonl$", p.name)
        if m and m.group(1) < cut:
            p.unlink(missing_ok=True)


def read_lines(kind: str, t0: float, t1: float) -> list[dict]:
    out, t = [], max(t0, t1 - (KEEP_DAYS + 1) * 86400) - 86400
    days = []
    while t <= t1 + 86400:
        if _day(t) not in days:
            days.append(_day(t))
        t += 3600
    for d in days:
        try:
            for line in (gdir() / f"{kind}-{d}.jsonl").read_text().splitlines():
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if t0 <= float(r.get("t") or 0) < t1:
                    out.append(r)
        except OSError:
            continue
    return out


# ------------------------------------------------------------------ the monitor (1 Hz)
class Monitor:
    """One per machine (flock gpu/monitor.lock), in a thread of a heavy process of a GPU class. Mode on: acts;
    shadow: logs what it would do. Writes a summary every SUMMARY_S and an event for each decision."""

    def __init__(self):
        self.hist: list[dict] = []  # snapshots of the last ~6 s
        self.acc = self._zero()
        self.live_peaks: dict = {}
        self.virtual: dict = {}  # shadow: waiters the new rule would have admitted: pid -> {need, until}
        self.last_act = 0.0
        self.seen: dict = {}
        self.unknown_since: dict = {}
        self.events_seen: dict = {}
        self.preempted: dict = {}  # #2357: waiter pid (#2757: also the stopped unit) -> time of its last preemption
        # #2509 compute yield: (t, rank of the busiest higher GPU user) samples, last use above each rank, own use
        self.cy_since = time.time()
        self.cy_hist: list[tuple[float, int]] = []
        self.cy_above: dict[int, float] = {}
        self.cy_own: dict[str, float] = {}
        self.cy_prot: dict[int, float] = {}  # #2807: last use of a protected job above each rank, and its text
        self.cy_pwho = ""

    @staticmethod
    def _zero() -> dict:
        return {"t0": time.time(), "n": 0, "util": 0.0, "used": 0.0, "free_min": None, "idle_s": 0, "waiters": 0,
                "wait_s": 0, "idle_wait_s": 0, "idle_gpu_wait_s": 0, "wait_fit_s": 0, "idle_fit_s": 0,
                "idle_wait_reason_s": {}, "hold_block_idle_s": 0, "would_admit": 0, "would_reject": 0, "paused_s": 0,
                "low_s": 0, "near_oom_s": 0, "virt_low_s": 0, "virt_oom_s": 0, "jobs_max": 0}

    def tick(self, s: dict) -> None:
        c = cfg()
        m = mode()
        now = s["t"]
        prev = next((h for h in self.hist if now - h["t"] >= 4.5), self.hist[0] if self.hist else None)
        self.hist = [h for h in self.hist if now - h["t"] <= 6] + [s]
        for j in s["jobs"]:
            self.live_peaks[j["unit"]] = max(self.live_peaks.get(j["unit"], 0.0), round(j["use"], 2))
            j["scope_room"] = _scope_room(j["unit"], j.get("limit"))
        uni = bool(s.get("unified"))  # #2807: the GPU memory is RAM: the RAM rules decide, here only the compute yield
        verdicts = [] if uni else plan(s, c)
        # shadow simulation: what the would-be admitted jobs would use (their need), until they start or end
        for v in verdicts:
            if v["verdict"] == "admit" and v["pid"] not in self.virtual and m == "shadow":
                w = next(w for w in s["waiters"] if w["pid"] == v["pid"])
                dur = self._median_wall(w["sig"])
                self.virtual[v["pid"]] = {"need": w["need"], "until": now + dur, "name": w["name"]}
                self._event("would_admit", {"pid": v["pid"], "name": v["name"], "need": v["need"],
                                            "reason": v["reason"], "why": v["why"], "est_run_s": round(dur)})
            if v["verdict"] == "reject":
                self._event("reject", {"pid": v["pid"], "name": v["name"], "scenario": 5, "why": v["why"]},
                            key=f"reject-{v['pid']}")
        waiting_pids = {w["pid"] for w in s["waiters"]}
        for pid in list(self.virtual):  # the real job started (it is not waiting) or the estimate ran out
            if pid not in waiting_pids or self.virtual[pid]["until"] < now:
                self.virtual.pop(pid)
        virt = sum(v["need"] for v in self.virtual.values())
        acts = [] if uni else low_water(s, prev, c)
        if not uni and not any(a["action"] != "none" for a in acts):  # #2357: no low-water action this tick
            pre = [a for a in prod_preempt(s, verdicts, c, now)
                   if now - self.preempted.get(a["waiter"], 0) >= c["preempt_gap_s"]]
            if pre and pre[0]["action"] == "none":
                self._event("no_preempt_victim", pre[0], key=f"no-preempt-{pre[0]['waiter']}", every=600)
                pre = []
            if not pre:  # #2757: a job that the pressure governor paused gives its GPU memory to a waiter
                done = {k for k, t in self.preempted.items() if now - t < c["preempt_gap_s"]}
                pre = [a for a in paused_preempt(s, verdicts, c, now, skip=done) if a["waiter"] not in done]
                if pre and not {a["unit"] for a in pre} <= set(_gov_paused()):
                    pre = []  # one resumed since the snapshot
            if pre and m != "on":
                for a in pre:
                    self._event("would_preempt", a, key=f"preempt-{a['unit']}", every=300)
                pre = []
            elif now - self.last_act >= 5.0:
                for a in pre:
                    self.preempted[a["waiter"]] = self.preempted[a["unit"]] = now
                    log_preempt_stop(a)
            acts = acts + pre
        if m == "on":
            if now - self.last_act >= 5.0 and acts:  # an action needs a few seconds to show in the free memory
                self.last_act = now
                self._act(acts, s)
        else:
            for a in acts:
                if a["action"] != "none" or s["free"] < c["low"]:
                    self._event("would_" + a["action"], a, key=f"{a['action']}-{a.get('unit')}-{a['scenario']}")
            if virt and s["free"] - virt < c["low"]:  # a would-be admitted job would push free under low water
                self._event("would_low_water", {"free": round(s["free"], 2), "virtual_gib": round(virt, 2),
                                                "jobs": [v["name"] for v in self.virtual.values()]},
                            key="virt-low", every=60)
        self._compute(s, m)
        self._unknown(s, c)
        self._account(s, verdicts, virt, c)
        if now - self.acc["t0"] >= SUMMARY_S:
            self._flush(s)

    def _compute(self, s: dict, m: str) -> None:
        """#2509: the compute yield. Mode on: stop and continue low jobs (#2807: and each job below a protected one);
        shadow: log what it would do and continue the jobs that are still stopped."""
        c = compute_cfg()
        now = s["t"]
        recs = {r["unit"]: r for r in compute_records()}
        guard = guard_rank(s)
        cand = [j for j in s["jobs"] if not j.get("container")
                and (j["prio"] in c["prios"] or guard > prio_rank(j["prio"]))]
        who = ""
        if c["sm_pct"] > 0 and s.get("procs") and (cand or recs):  # pmon only while such a job runs or is stopped
            sm = sm_use() or {}
            rank, who = compute_busy(s, sm, c)
            self.cy_hist = [h for h in self.cy_hist if now - h[0] <= c["busy_s"]] + [(now, rank)]
            for r in range(rank):  # a job of rank r sees a GPU user above its rank
                self.cy_above[r] = now
            prank, pwho = protect_busy(s, sm, c)
            self.cy_pwho = pwho or self.cy_pwho
            for r in range(prank):
                self.cy_prot[r] = now
            for p in s.get("procs") or []:
                if p.get("unit") and sm.get(p["pid"], 0.0) > 0:
                    self.cy_own[p["unit"]] = now
        else:
            self.cy_hist = []
        live = {j["unit"] for j in s["jobs"]}
        self.cy_own = {u: t for u, t in self.cy_own.items() if u in live}
        acts = compute_plan(s, self.cy_hist, self.cy_above, self.cy_own, recs,
                            c if m == "on" else {**c, "sm_pct": 0.0}, now, self.cy_since, self.cy_prot)
        if m != "on":
            for a in compute_plan(s, self.cy_hist, self.cy_above, self.cy_own, {}, c, now, self.cy_since,
                                  self.cy_prot):
                self._event("would_compute_stop", {**a, "busy": self.cy_pwho if a.get("protect") else who}, key=f"would-cstop-{a['unit']}", every=300)
        for a in acts:
            rec = {**a, "busy": self.cy_pwho if a.get("protect") else who}
            if a["action"] == "stop":
                compute_stop(a["unit"], f"{a['why']} ({rec['busy']})", now)
                self._event("compute_stop", rec, every=0)
            elif a["action"] == "continue":
                if compute_continue(a["unit"]):
                    self._event("compute_continue", rec, every=0)
            elif a["action"] == "window":
                compute_continue(a["unit"], run_until=a["run_until"])
                self._event("compute_continue", rec, every=0)
            elif a["action"] == "drop":
                (_cdir() / f"{a['unit']}.json").unlink(missing_ok=True)
        if any(r.get("stopped") for r in compute_records()):
            self.acc["compute_stopped_s"] = self.acc.get("compute_stopped_s", 0) + 1

    def _median_wall(self, sig: str) -> float:
        walls = sorted(float(j.get("wall_s") or 0) for j in _recent_jobs() if j.get("sig") == sig)
        return walls[len(walls) // 2] if walls else 600.0

    def _event(self, kind: str, rec: dict, key: str | None = None, every: float = 300.0) -> None:
        k = key or kind
        if time.time() - self.events_seen.get(k, 0) < every:
            return
        self.events_seen[k] = time.time()
        event({"event": kind, **rec})

    def _act(self, acts: list[dict], s: dict) -> None:
        by_unit = {j["unit"]: j for j in s["jobs"]}
        for a in acts:
            j = by_unit.get(a.get("unit") or "")
            if a["action"] == "pause" and j:
                method = pause(j["unit"], a["why"], a.get("vram_gib") or j["use"])
                if not method:  # 10: the checkpoint failed
                    self._event("requeue", {**a, "scenario": 10, "why": "cuda-checkpoint failed"}, key=None, every=0)
                    requeue(j["unit"], j["pid"], "cuda-checkpoint failed", 10)
                else:
                    self._event("pause", {**a, "method": method}, every=0)
            elif a["action"] == "resume":
                rec = next((p for p in s["paused"] if p["unit"] == a["unit"]), None)
                if rec and not resume(rec):
                    pid = next((h.get("pid") for h in H.holders() if h.get("unit") == a["unit"]), None)
                    self._event("requeue", {**a, "scenario": 10, "why": "restore failed"}, every=0)
                    if pid:
                        requeue(a["unit"], pid, "cuda-checkpoint restore failed", 10)
                else:
                    self._event("resume", a, every=0)
            elif a["action"] == "requeue":
                pid = j["pid"] if j else next((h.get("pid") for h in H.holders() if h.get("unit") == a["unit"]), None)
                if pid:
                    requeue(a["unit"], pid, a["why"], a["scenario"])
                    self._event("requeue", a, every=0)
            elif a["action"] == "none":
                self._event("no_victim", a, key="no-victim", every=60)

    def _unknown(self, s: dict, c: dict) -> None:
        now = s["t"]
        seen = {u["pid"] for u in s["unknown"] if u["gib"] >= c["unknown_gib"]}
        for pid in list(self.unknown_since):
            if pid not in seen:
                self.unknown_since.pop(pid)
        for u in s["unknown"]:
            if u["gib"] >= c["unknown_gib"]:
                self.unknown_since.setdefault(u["pid"], now)
                u["age_s"] = round(now - self.unknown_since[u["pid"]])
                if u["age_s"] >= c["unknown_s"]:
                    self._event("unknown_holder", {"scenario": 6, **u}, key=f"unknown-{u['pid']}", every=3600)

    def _account(self, s: dict, verdicts: list[dict], virt: float, c: dict) -> None:
        a = self.acc
        a["n"] += 1
        idle = s["util"] <= IDLE_PCT
        a["util"] += s["util"]
        a["used"] += s["total"] - s["free"]
        a["free_min"] = s["free"] if a["free_min"] is None else min(a["free_min"], s["free"])
        a["idle_s"] += idle
        a["jobs_max"] = max(a["jobs_max"], len(s["jobs"]))
        a["build_max"] = max(a.get("build_max", 0.0), float(s.get("build_used") or 0.0))
        w = s["waiters"]
        a["waiters"] = max(a["waiters"], len(w))
        if w:
            a["wait_s"] += 1
            if idle:
                a["idle_wait_s"] += 1
                for r in {x["reason"] for x in w}:
                    a["idle_wait_reason_s"][r] = a["idle_wait_reason_s"].get(r, 0) + 1
                if any(x["reason"] == "hold" for x in w):
                    a["hold_block_idle_s"] += 1
                if any(x["reason"] not in MACHINE_GATES for x in w):
                    a["idle_gpu_wait_s"] += 1
        fit = any(v["verdict"] == "admit" for v in verdicts)
        a["wait_fit_s"] += fit
        a["idle_fit_s"] += fit and idle
        a["would_admit"] = max(a["would_admit"], sum(v["verdict"] == "admit" for v in verdicts))
        a["would_reject"] = max(a["would_reject"], sum(v["verdict"] == "reject" for v in verdicts))
        a["paused_s"] += bool(s["paused"])
        a["low_s"] += s["free"] < c["low"]
        a["near_oom_s"] += s["free"] < c["near_oom_gib"]
        a["virt_low_s"] += bool(virt) and s["free"] - virt < c["low"]
        a["virt_oom_s"] += bool(virt) and s["free"] - virt < c["near_oom_gib"]

    def _flush(self, s: dict) -> None:
        a, n = self.acc, max(1, self.acc["n"])
        now = time.time()
        rec = {"t": now, "dt": round(now - a["t0"], 1), "mode": mode(), "n": a["n"],
               "util_mean": round(a["util"] / n, 1), "used_mean": round(a["used"] / n, 2),
               "free_min": round(a["free_min"] or 0, 2), "total": round(s["total"], 2),
               **{k: a[k] for k in ("idle_s", "waiters", "wait_s", "idle_wait_s", "idle_gpu_wait_s", "wait_fit_s",
                                    "idle_fit_s", "idle_wait_reason_s", "hold_block_idle_s", "would_admit",
                                    "would_reject", "paused_s", "low_s", "near_oom_s", "virt_low_s", "virt_oom_s",
                                    "jobs_max")},
               "paused": [{"unit": p["unit"], "age_s": round(now - float(p["t"]))} for p in s["paused"]],
               "unknown": [u for u in s["unknown"] if u.get("age_s") is not None],
               "holds": [{"name": h.get("name"), "until": h.get("until"), "block_prio": h.get("block_prio"),
                          "block_classes": h.get("block_classes")} for h in s["holds"]],
               "monitor": os.getpid()}
        rec["build_gib_max"] = round(a.get("build_max", 0.0), 2)
        rec["compute_stopped_s"] = a.get("compute_stopped_s", 0)  # #2509
        _append("ticks", rec)
        record_build_use(a.get("build_max", 0.0), now)  # #2357: the measured production build reserve
        self.acc = self._zero()
        try:  # a unit stays 10 min after it was last seen: its heavy process reads it at the job's end
            for j in s["jobs"]:
                self.seen[j["unit"]] = now
            self.live_peaks = {u: g for u, g in self.live_peaks.items() if now - self.seen.get(u, now) < 600}
            tmp = gdir() / "live_peaks.json.tmp"
            tmp.write_text(json.dumps(self.live_peaks))
            tmp.replace(gdir() / "live_peaks.json")
        except OSError:
            pass


_recent_cache: tuple[float, list] = (0.0, [])


def _recent_jobs() -> list[dict]:
    """The GPU-class lines of heavy's job log of the last 7 days (cached 10 min), with their signature."""
    global _recent_cache
    if time.time() - _recent_cache[0] < 600:
        return _recent_cache[1]
    out = []
    try:
        with H.LOG.open() as f:
            lines = f.readlines()[-20000:]
    except OSError:
        lines = []
    cut = time.time() - 7 * 86400
    for line in lines:
        try:
            j = json.loads(line)
        except ValueError:
            continue
        if j.get("class") in H.GPU_CLASSES and float(j.get("end") or 0) >= cut:
            j.setdefault("sig", signature(j["class"], j.get("name") or "", j.get("cmd") or ""))
            out.append(j)
    _recent_cache = (time.time(), out)
    return out


_started = False


def start_monitor() -> None:
    """Start the monitor thread in this heavy process (once). It runs only while it holds gpu/monitor.lock; the
    others try again every 5 s, so the monitor moves on when its process ends."""
    global _started
    if _started or mode() == "off":
        return
    _started = True
    threading.Thread(target=_monitor_loop, name="heavy-gpu-monitor", daemon=True).start()


def _code_stamp() -> tuple:
    """(path, mtime_ns, size) of heavy.py and heavy_gpu.py on disk (#2366)."""
    out = []
    for f in (Path(H.__file__), Path(__file__)):
        try:
            st = f.stat()
            out.append((str(f), st.st_mtime_ns, st.st_size))
        except OSError:
            out.append((str(f), None, None))
    return tuple(out)


_CODE = _code_stamp()  # the code this process runs (read at import)
CODE_CHECK_S = 30.0


def code_changed() -> bool:
    """#2366: heavy.py or heavy_gpu.py changed on disk since this process imported them (a harness update)."""
    return _code_stamp() != _CODE


def _monitor_loop(idle_exit_s: float | None = None) -> None:
    """#2366: a process whose heavy code is older than the checkout gives up the monitor role (it never takes the
    lock, or it frees it within CODE_CHECK_S). Its job runs on. A process with the new code (a new heavy GPU job, or
    the heavy-gpu-monitor unit that heavy-gpu-check.timer starts) takes the lock."""
    if code_changed():
        return
    try:
        gdir().mkdir(parents=True, exist_ok=True)
        fd = os.open(gdir() / "monitor.lock", os.O_RDWR | os.O_CREAT, 0o644)
    except OSError:
        return
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            time.sleep(5.0)
            if code_changed():
                os.close(fd)
                return
    if code_changed():  # the code changed while it waited
        os.close(fd)
        return
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())
    mon = Monitor()
    _prune()
    last_sweep = last_busy = last_code = time.time()
    while True:
        t0 = time.time()
        if idle_exit_s is not None and t0 - last_busy > idle_exit_s:
            os.close(fd)
            return
        if t0 - last_code >= CODE_CHECK_S:
            last_code = t0
            if code_changed():
                try:
                    event({"event": "monitor_handoff", "pid": os.getpid(),
                           "why": "heavy code changed on disk: a process with the new code takes the monitor (#2366)"})
                finally:
                    os.close(fd)
                return
        try:
            if mode_live() == "off":
                time.sleep(5.0)
                continue
            s = snapshot()
            if s is not None:
                mon.tick(s)
                if s["jobs"] or s["waiters"] or s["paused"]:
                    last_busy = time.time()
            if mode() == "on" and time.time() - last_sweep > 60:  # 6: heavy's own orphans
                last_sweep = time.time()
                H.sweep()
        except Exception as e:  # noqa: BLE001  the monitor must never stop heavy
            try:
                event({"event": "monitor_error", "why": repr(e)[:300]})
            except Exception:  # noqa: BLE001
                pass
            time.sleep(5.0)
        time.sleep(max(0.05, TICK_S - (time.time() - t0)))


MONITOR_UNIT = "heavy-gpu-monitor"


def run_monitor() -> int:
    """`heavy gpu-monitor`: the monitor in its own process (started by heavy-gpu-check.timer as the transient unit
    heavy-gpu-monitor when GPU jobs run or wait and no heavy process runs a monitor). It ends after 5 min without
    GPU jobs, waiters or paused jobs."""
    if mode() == "off":
        return 0
    _monitor_loop(idle_exit_s=300.0)
    return 0


def ensure_monitor(busy: bool) -> str:
    """12: a monitor runs whenever GPU jobs run, wait or are paused (also when the heavy processes of old code run
    them, or the monitor's process died)."""
    if not busy or mode_live() == "off" or monitor_alive():
        return ""
    from . import config
    py = Path(config.BASE_DIR) / ".venv" / "bin" / "python"
    try:
        r = subprocess.run(["systemd-run", "--user", f"--unit={MONITOR_UNIT}", "--collect", "--quiet",
                            str(py if py.exists() else "python3"), str(Path(config.BASE_DIR) / "bin" / "heavy"),
                            "gpu-monitor"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        return f"monitor not started: {e}"
    return "started the monitor unit" if r.returncode == 0 else f"monitor not started: {r.stderr.strip()[:200]}"


def monitor_alive() -> bool:
    """Is a monitor running (someone holds gpu/monitor.lock)?"""
    try:
        fd = os.open(gdir() / "monitor.lock", os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except OSError:
        return True
    finally:
        os.close(fd)


# ------------------------------------------------------------------ admission in heavy's wait loop (mode on)
def admit(cls: str, info: dict, reason: str = "slot") -> tuple[bool, str, int | None]:
    """Mode on: may this waiter start now? (ok, why, scenario). One admission at a time (14): the caller holds
    admit_lock() from this check until its slot is taken. The caller passed the RAM, health and priority gates."""
    waits = [w for w in H.waiting() if w.get("pid") != info["pid"]]
    waits.append({**info, "class": cls, "reason": reason})
    s = snapshot(waits=waits)
    if s is None or s.get("unified"):
        return H.gpu_room(cls, info.get("gpu_mem"), info.get("prio") or "normal") is None, \
            "no GPU reading: the old rule decides", None
    me = next((v for v in plan(s) if v["pid"] == info["pid"]), None)
    if me is None:
        return False, "not in the queue", None
    if me["verdict"] == "admit":
        return True, me["why"], None
    return False, me["why"], me.get("scenario")


class admit_lock:
    def __enter__(self):
        gdir().mkdir(parents=True, exist_ok=True)
        self.f = open(gdir() / "admit.lock", "a")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *a):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def build_hold(cls: str, held: list[dict] | None = None) -> dict | None:
    """#2140: the hold of a big build in a GPU stage (features, matching) that holds or waits for a slot of cls."""
    for h in H.gpu_holds(held):
        if (str(h.get("slot") or "").split(".")[0] or h.get("class")) == cls:
            return h
    return None


def extra_slot_blocked(cls: str, info: dict, held: list[dict] | None = None) -> str | None:
    """#2140: why a job gets no extra slot now (None: it may take one). While a build holds a slot of the class (its
    GPU stage), only prod jobs take extra slots: the measured memory fits, but the GPU time is shared, and 4 GPU jobs
    made the matching of a user build 3.6x slower (build 1e94e1a0, 12-25). The class's own slots stay."""
    if H.is_prod(info.get("prio")):
        return None
    h = build_hold(cls, held)
    if h is None:
        return None
    reason = (h.get("name") or "hold").removeprefix("hold: ")
    return (f"GPU memory fits, but {reason} is in a GPU stage: only the normal {cls} slots, no extra slots "
            f"(HEAVY_GPU_MAX_JOBS) while a build uses the GPU (#2140)")


def take_extra_slot(cls: str, info: dict) -> "H.Slot | None":
    """Mode on: a GPU job that fits by measured memory takes a slot after the normal and idle-GPU ones, up to
    HEAVY_GPU_MAX_JOBS jobs of the class. Not while a build is in a GPU stage (extra_slot_blocked, #2140)."""
    if extra_slot_blocked(cls, info):
        return None
    n0 = H.slots().get(cls, H.slots()["default"])
    for n in range(n0, max(n0, cfg()["max_jobs"]) + H.gpu_idle_slots()):
        sl = H.Slot(cls, n)
        if sl.try_take({**info, "mem_slot": True}):
            return sl
    return None


# ------------------------------------------------------------------ holds (13)
def parse_until(v: str, now: float | None = None) -> float | None:
    """--until: a Unix time, or a duration from now (90m, 6h, 2d, or seconds)."""
    now = time.time() if now is None else now
    v = (v or "").strip()
    if not v:
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhd]?)", v)
    if not m:
        raise ValueError(f"--until: {v!r} is not a Unix time or a duration (90m, 6h, 2d)")
    x = float(m.group(1))
    if not m.group(2) and x > 1e9:
        return x
    return now + x * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def hold_default_s() -> float:
    return _f("HEAVY_HOLD_DEFAULT_H", 12.0) * 3600


def hold_expired(h: dict, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    until = h.get("until")
    if until is None:
        until = float(h.get("since") or now) + hold_default_s()
    return now >= float(until)


def hold_blocks(h: dict, cls: str, prio: str | None, now: float | None = None) -> bool:
    """New rule (13, 5 of the task): a hold's --block-prio blocks a job only while the hold is not expired and, for a
    GPU class, only when the hold names the class in --block-classes (else a job that fits the measured memory is not
    blocked)."""
    if not (prio and prio in h.get("block_prio", [])) or hold_expired(h, now):
        return False
    scope = h.get("block_classes") or []
    if cls in H.GPU_CLASSES:
        return cls in scope
    return not scope or cls in scope


def hold_wait(hs: list[dict], cls: str, prio: str | None, mem: str | None, now: float | None = None) -> str | None:
    """New rule: the hold that still blocks this job (None: no hold blocks it). --block-prio only as hold_blocks();
    a "big" hold without a declared peak blocks big jobs until it expires."""
    need = H.parse_mem(mem or "")
    big = cls in H.BIG_CLASSES or need is None or need >= H.BIG_MEM
    for h in hs:
        if hold_blocks(h, cls, prio, now):
            return h["reason"]
        if big and h.get("peak") is None and "big" in h["reason"].lower() and not hold_expired(h, now):
            return h["reason"]
    return None


# ------------------------------------------------------------------ the 1-min health check (heavy gpu-check)
def check(now: float | None = None, act: bool = True) -> dict:
    """The scheduler health over the last 10 min (gpu/health.json), and (mode on) the recovery of paused jobs whose
    monitor is gone or that are paused too long (12). Rules: idle_wait, pause_long, unknown_holder, hold_idle_block,
    monitor_missing."""
    now = time.time() if now is None else now
    c = cfg()
    win = c["alarm_s"]
    ticks = read_lines("ticks", now - win, now + 1)
    evs = read_lines("events", now - win, now + 1)
    covered = sum(float(t.get("dt") or 0) for t in ticks)
    agg = {k: sum(t.get(k) or 0 for t in ticks) for k in ("idle_s", "wait_s", "idle_wait_s", "wait_fit_s",
                                                         "idle_fit_s", "hold_block_idle_s", "paused_s", "low_s",
                                                         "near_oom_s", "virt_low_s", "virt_oom_s", "n")}
    # a tick of a monitor started before #2000 has no idle_gpu_wait_s: all its idle-wait seconds count
    agg["idle_gpu_wait_s"] = sum(t.get("idle_gpu_wait_s", t.get("idle_wait_s")) or 0 for t in ticks)
    reasons: dict = {}
    for t in ticks:
        for k, v in (t.get("idle_wait_reason_s") or {}).items():
            reasons[k] = reasons.get(k, 0) + v
    n = max(1, agg["n"])
    util = sum((t.get("util_mean") or 0) * (t.get("n") or 0) for t in ticks) / n
    used = sum((t.get("used_mean") or 0) * (t.get("n") or 0) for t in ticks) / n
    last = ticks[-1] if ticks else {}
    waits = [w for w in H.waiting() if w.get("class") in H.GPU_CLASSES and not (w.get("name") or "").startswith("hold:")]
    paused = _paused()
    rules = []
    frac = 0.9  # 90 % of the window: an episode of about the whole window

    def rule(name: str, fired: bool, text: str) -> None:
        rules.append({"rule": name, "fired": bool(fired), "text": text})
    rule("idle_wait", agg["idle_gpu_wait_s"] >= frac * win,
         f"GPU idle with GPU jobs waiting {agg['idle_wait_s']} s of the last {win / 60:.0f} min "
         f"({agg['idle_gpu_wait_s']} s of it a waiter waits for the GPU, not only for RAM, paging or health; "
         f"{agg['idle_fit_s']} s a waiter fits by measured memory); reasons: "
         + (", ".join(f"{k} {v} s" for k, v in sorted(reasons.items(), key=lambda kv: -kv[1])) or "-"))
    oldest = max((now - float(p.get("t") or now) for p in paused), default=0.0)
    rule("pause_long", oldest > c["pause_max_s"], f"oldest pause {oldest:.0f} s (limit {c['pause_max_s']:.0f} s)")
    unk = [u for u in (last.get("unknown") or []) if (u.get("age_s") or 0) >= c["unknown_s"]]
    rule("unknown_holder", bool(unk), "GPU memory outside heavy: " + (", ".join(
        f"pid {u['pid']} {u.get('name')} {u['gib']:.1f} GiB for {u['age_s'] / 60:.0f} min" for u in unk) or "-"))
    rule("hold_idle_block", agg["hold_block_idle_s"] >= frac * win,
         f"a hold blocked GPU jobs with the GPU idle {agg['hold_block_idle_s']} s")
    expired = [h for h in H.holds() if h.get("block_prio") and hold_expired(h, now)]
    actions = []
    if act and H.gpu_build_reserve_gib() > 0:  # #2357: one measurement each minute, also when no monitor runs
        procs = H.gpu_procs()
        if procs is not None:
            record_build_use(H.build_gpu_used(procs), now)
    if act and mode() == "on":
        actions = _recover_paused(paused, now, c)
    if act:
        actions += _recover_compute(now)
    if act:
        busy = bool(waits or paused or any(_cls_of(h) in H.GPU_CLASSES for h in H.holders()))
        started = ensure_monitor(busy)
        if started:
            actions.append(started)
    if mode() != "off" and waits and not monitor_alive():
        time.sleep(2.0 if any(x.startswith("started") for x in actions) else 0.0)
    rule("monitor_missing", bool(waits) and mode() != "off" and not monitor_alive(),
         f"{len(waits)} GPU jobs wait and no heavy GPU monitor runs")
    state_fired = [r["rule"] for r in rules if r["fired"]]
    state = {"t": now, "mode": mode(), "window_s": win, "covered_s": round(covered), "util_mean": round(util, 1),
             "used_mean_gib": round(used, 2), **agg, "idle_wait_reason_s": reasons,
             "waiting": len(waits), "waiting_reasons": _count(w.get("reason") or w.get("blocked") or "?" for w in waits),
             "paused": [{"unit": p["unit"], "age_s": round(now - float(p.get("t") or now)), "method": p.get("method")}
                        for p in paused],
             "expired_holds": [h["reason"] for h in expired], "unknown": last.get("unknown") or [],
             "compute_stopped": [{"unit": r["unit"], "age_s": round(now - float(r.get("t") or now)), "why": r.get("why")}
                                 for r in compute_records() if r.get("stopped")],  # #2509
             "compute_stopped_s": sum(t.get("compute_stopped_s") or 0 for t in ticks),
             "events": _count(e.get("event") for e in evs), "rules": rules,
             "fired": state_fired, "actions": actions}
    try:
        gdir().mkdir(parents=True, exist_ok=True)
        tmp = gdir() / "health.json.tmp"
        tmp.write_text(json.dumps(state, indent=1))
        tmp.replace(gdir() / "health.json")
        _append("health", {k: v for k, v in state.items() if k != "rules"})
    except OSError:
        pass
    return state


def _count(xs) -> dict:
    out: dict = {}
    for x in xs:
        out[str(x)] = out.get(str(x), 0) + 1
    return out


def _recover_paused(paused: list[dict], now: float, c: dict) -> list[str]:
    """12: a paused job whose monitor is gone, or paused over the limit (+60 s): resume it if its VRAM fits, else
    requeue it (its heavy process reruns it)."""
    out = []
    alive = monitor_alive()
    held = H.holders()
    for p in paused:
        age = now - float(p.get("t") or now)
        if alive and age <= c["pause_max_s"] + 60:
            continue
        owner = next((h for h in held if h.get("unit") == p["unit"]), None)
        if owner is None:  # the job is gone: drop the record
            (gdir() / "paused" / f"{p['unit']}.json").unlink(missing_ok=True)
            out.append(f"dropped the pause record of {p['unit']} (the job is gone)")
            continue
        free = H.gpu_free_gib() or 0.0
        if age <= c["pause_max_s"] and free - c["margin"] - c["low"] >= float(p.get("vram_gib") or 0) and resume(p):
            out.append(f"resumed {p['unit']} (no monitor)")
            event({"event": "resume", "unit": p["unit"], "scenario": 12, "why": "no monitor; room"})
        else:
            requeue(p["unit"], owner.get("pid"), f"paused {age:.0f} s; no monitor or over the limit", 12)
            out.append(f"requeued {p['unit']}")
            event({"event": "requeue", "unit": p["unit"], "scenario": 12, "why": f"paused {age:.0f} s"})
    return out


def _recover_compute(now: float) -> list[str]:
    """#2509: continue each job that the compute yield stopped when no monitor runs, the yield is off (mode not on or
    HEAVY_GPU_COMPUTE_SM_PCT 0), or the stop is older than the pause limit + 120 s (a stuck monitor)."""
    out = []
    c = compute_cfg()
    alive = monitor_alive()
    for r in compute_records():
        age = now - float(r.get("t") or now)
        if r.get("stopped"):
            why = ("no monitor runs" if not alive else "the compute yield is off" if mode() != "on" or c["sm_pct"] <= 0
                   else f"stopped {age:.0f} s, over the limit" if age > c["pause_max_s"] + 120 else "")
            if why and compute_continue(r["unit"]):
                out.append(f"continued {r['unit']} (compute yield: {why})")
                event({"event": "compute_continue", "unit": r["unit"], "why": why, "by": "gpu-check"})
        elif float(r.get("run_until") or 0) < now - 600:
            (_cdir() / f"{r['unit']}.json").unlink(missing_ok=True)
    return out


def status_lines() -> list[str]:
    """heavy status: the scheduler mode, the paused job, the health rules that fire."""
    out = [f"gpu scheduler (#1906): {mode()}" + ("" if monitor_alive() else "; no monitor runs now")]
    if H.gpu_build_reserve_gib() > 0:
        gib, why = build_reserve()
        out.append(f"  production build reserve (#2357): {gib:.1f} GiB ({why})")
    pre = [r for r in H.recent_stops() if r.get("scenario") == PROD_PREEMPT]
    if pre:
        out.append(f"  preemptions for prod GPU jobs in 24 h (#2357): {len(pre)}; last: {pre[-1].get('unit')} "
                   f"{pre[-1].get('name') or ''}: {pre[-1].get('why')}")
    pre = [r for r in H.recent_stops() if r.get("scenario") == PAUSED_PREEMPT]
    if pre:
        out.append(f"  paused jobs stopped for a waiting GPU job in 24 h (#2757): {len(pre)}; last: "
                   f"{pre[-1].get('unit')} {pre[-1].get('name') or ''}: {pre[-1].get('why')}")
    now = time.time()
    for p in _paused():
        out.append(f"  paused {now - float(p.get('t') or now):.0f} s ({p.get('method')}): {p['unit']}: {p.get('why')}")
    for r in compute_records():  # #2509
        if r.get("stopped"):
            out.append(f"  stopped for compute {now - float(r.get('t') or now):.0f} s (#2509): {r['unit']}: {r.get('why')}")
    cc = compute_cfg()
    out.append("  compute yield (#2509): " + (f"--prio {','.join(sorted(cc['prios']))} GPU jobs stop while a higher "
                                               f"rank uses >= {cc['sm_pct']:g} % SM" if cc["sm_pct"] > 0 else "off"))
    if cc["sm_pct"] > 0 and cc["protect_classes"]:
        out.append(f"  burst protection (#2807): classes {','.join(sorted(cc['protect_classes']))}: all GPU jobs of a "
                   f"lower --prio stop while a job of these uses the GPU")
    try:
        h = json.loads((gdir() / "health.json").read_text())
        if now - float(h.get("t") or 0) < 300:
            out.append(f"  last 10 min: GPU util {h['util_mean']} %, idle with GPU jobs waiting {h['idle_wait_s']} s "
                       f"({h['idle_fit_s']} s a waiter fits by measured memory)"
                       + (f"; PROBLEMS: {', '.join(h['fired'])}" if h.get("fired") else ""))
    except (OSError, ValueError, KeyError):
        pass
    return out


# ------------------------------------------------------------------ report (heavy gpu-report)
def report(hours: float = 24.0, now: float | None = None) -> dict:
    """The numbers of a shadow (or on) period: GPU-busy time the new rule would add, pauses, requeues, would-be OOMs,
    rejects, events by scenario."""
    now = time.time() if now is None else now
    t0 = now - hours * 3600
    ticks = read_lines("ticks", t0, now)
    evs = read_lines("events", t0, now)
    sums = {k: sum(t.get(k) or 0 for t in ticks) for k in ("n", "idle_s", "wait_s", "idle_wait_s", "wait_fit_s",
                                                          "idle_fit_s", "hold_block_idle_s", "paused_s", "low_s",
                                                          "near_oom_s", "virt_low_s", "virt_oom_s")}
    reasons: dict = {}
    for t in ticks:
        for k, v in (t.get("idle_wait_reason_s") or {}).items():
            reasons[k] = reasons.get(k, 0) + v
    by_event = _count(e.get("event") for e in evs)
    by_scen = _count(f"{e.get('event')}:{e.get('scenario')}" for e in evs if e.get("scenario") is not None)
    return {"from": t0, "to": now, "hours": hours, "covered_s": round(sum(float(t.get("dt") or 0) for t in ticks)),
            **sums, "idle_wait_reason_s": reasons, "events": by_event, "events_by_scenario": by_scen,
            "would_admit_jobs": len({e.get("pid") for e in evs if e.get("event") == "would_admit"}),
            "rejects": len({e.get("pid") for e in evs if e.get("event") == "reject"})}
