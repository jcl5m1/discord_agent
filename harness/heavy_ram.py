"""heavy gives RAM back (work item 2784): when the available RAM stays low, one --resumable job stops and waits again.

12-30: 28palomas fell to 2.4 GB of available RAM while a low --resumable GPU job held 4.8 GB and the production
reconstructor grew. The admission rules start no new job then, and the pressure governor only freezes jobs, which frees
no RAM.

- Where it runs: in the poll loop of each job that may be stopped (eligible). A job stops only itself. The jobs share
  data/heavy/ram_give.json (under ram_give.lck): since when the RAM is low, and the last stops.
- Low: MemAvailable < HEAVY_RAM_PREEMPT_PCT % of the RAM (default HEALTH_WARN_PCT, the health "warn" level) without a
  break for HEAVY_RAM_PREEMPT_MIN minutes (0.5; 0: off). The default is 30 s, not 2 min: in the 7 days before 12-30 the
  RAM was low 7 times and 6 of them were shorter than 2 min.
- Victim: not prod, not a hold, not a Colab job, --resumable, not --preempt never, runs for at least MIN_RUN_S, uses at
  least HEAVY_RAM_PREEMPT_GIB (1) now (anon of the scope and its labelled containers; with unified memory also its GPU
  memory), and was stopped by this rule less than MAX_STOPS times in the last hour. The lowest rank first, then the one
  that uses the most. GPU and CPU classes both count.
- One stop per SETTLE_S for the machine. The stop is the preemption of heavy_gpu (scenario 19): SIGTERM, then the job
  waits again with no back-off. Exit 0 means done, as for the scenarios 17 and 18.
- Restart (wait_why): next to the health gate and the RAM rule, MemAvailable must cover the RAM that the job had, the
  low level and MARGIN_GIB for STEADY_S without a break. This extra wait ends after WAIT_MAX_S, so no job starves.
- Log: data/heavy/stops.jsonl, governor.jsonl (event ram_stop) and heavy status.
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
import time
from pathlib import Path

from . import config, heavy

MIN_RUN_S = 300.0  # a job runs this long before it can be stopped: it must get past its start (model load)
SETTLE_S = 120.0  # the effect of a stop shows before the next one
MAX_STOPS = 2  # per job in STOPS_S
STOPS_S = 3600.0
GAP_S = 30.0  # "low" starts again when no job read the RAM for longer than this; also the age limit of a job's use
MARGIN_GIB = 1.0
STEADY_S = 300.0
WAIT_MAX_S = 1800.0


def cfg() -> dict:
    return {"hold_s": max(0.0, heavy._num("HEAVY_RAM_PREEMPT_MIN", config.HEAVY_RAM_PREEMPT_MIN)) * 60,
            "pct": heavy._num("HEAVY_RAM_PREEMPT_PCT", config.HEALTH_WARN_PCT),
            "min_b": int(heavy._num("HEAVY_RAM_PREEMPT_GIB", config.HEAVY_RAM_PREEMPT_GIB) * heavy.GIB)}


def state_path() -> Path:
    return heavy.DIR / "ram_give.json"


def load() -> dict:
    try:
        st = json.loads(state_path().read_text())
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


class _lock:  # not *.lock: heavy.holders reads those as slots
    def __enter__(self):
        heavy.DIR.mkdir(parents=True, exist_ok=True)
        self.fd = os.open(heavy.DIR / "ram_give.lck", os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(self.fd, fcntl.LOCK_EX)

    def __exit__(self, *exc):
        os.close(self.fd)  # this also frees the flock


def _memory() -> tuple[int, int] | None:
    """(MemAvailable, MemTotal) in bytes."""
    r = heavy.ram_readings()
    a, t = r.get("MemAvailable"), r.get("MemTotal")
    return (a, t) if a is not None and t else None


def eligible(job: dict) -> bool:
    """May this rule stop the job at all (its flags; not its use and its run time)?"""
    from . import heavy_gov
    return bool(job.get("resumable")) and job.get("preempt") != "never" and not heavy_gov.exempt(job) \
        and not str(job.get("unit") or "").startswith("heavy-colab-")


def used_now(unit: str, ctrs) -> int:
    """The RAM (bytes) that a stop of the job gives back."""
    used = sum(heavy._anon(str(cg.relative_to(heavy.CGROUP_ROOT))) for cg in
               heavy.CGROUP_ROOT.glob(f"user.slice/user-*.slice/user@*.service/app.slice/{unit}.scope"))
    used += sum(heavy._anon(f"system.slice/docker-{c}.scope") for c in ctrs or ())
    return used + (heavy.gpu_ram() or {}).get(unit, 0)


def _recent(stops, now: float) -> list[float]:
    return [t for t in stops or [] if 0 <= now - t < STOPS_S]


def candidates(held: list[dict], c: dict, now: float) -> list[dict]:
    """The jobs that may be stopped now, the first one first. "ram_give": the use that each job writes to its slot
    (a job of an older heavy has none, and it can not stop itself)."""
    out = []
    for h in held:
        g = h.get("ram_give") or {}
        if eligible(h) and now - float(g.get("t") or 0) <= GAP_S and g.get("b", 0) >= c["min_b"] \
                and now - float(h.get("run_since") or now) >= MIN_RUN_S \
                and len(_recent(h.get("ram_stops"), now)) < MAX_STOPS:
            out.append(h)
    return sorted(out, key=lambda h: (heavy.rank(h), -h["ram_give"]["b"], str(h.get("unit"))))


def track(st: dict, avail: int, total: int, c: dict, now: float) -> dict:
    """The state after one reading: st["low_since"] is the start of the low time (None: the RAM is not low)."""
    low = avail < total * c["pct"] / 100
    fresh = 0 <= now - float(st.get("t") or 0) <= GAP_S
    since = ((st.get("low_since") if fresh else None) or now) if low else None
    return {**st, "t": now, "low_since": since}


def step(info: dict, slot, ctrs=None, now: float | None = None) -> dict | None:
    """One poll of a running eligible job. A dict {"scenario", "why", "bytes"}: this job must stop now."""
    from . import heavy_gpu
    c = cfg()
    if c["hold_s"] <= 0:
        return None
    mem = _memory()
    if mem is None:
        return None
    avail, total = mem
    now = time.time() if now is None else now
    if avail < total * c["pct"] / 100:  # the use is only needed, and written, while the RAM is low
        slot.update({"ram_give": {"t": now, "b": used_now(info["unit"], ctrs)}})
    with _lock():
        st = track(load(), avail, total, c, now)
        act = None
        if st["low_since"] is not None and now - st["low_since"] >= c["hold_s"] \
                and now - float(st.get("last_stop") or 0) >= SETTLE_S:
            first = next(iter(candidates(heavy.holders(), c, now)), None)
            if first is not None and first.get("unit") == info["unit"]:
                b = first["ram_give"]["b"]
                st["last_stop"] = now
                act = {"scenario": heavy_gpu.RAM_PREEMPT, "bytes": b,
                       "why": f"{avail / heavy.GIB:.1f} GiB of RAM available ({100 * avail / total:.0f} %, below "
                              f"{c['pct']:g} % for {now - st['low_since']:.0f} s); this {info.get('prio') or 'normal'} "
                              f"--resumable job gives {b / heavy.GIB:.1f} GiB back (#2784)"}
        tmp = state_path().with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(st))
            os.replace(tmp, state_path())
        except OSError:
            return None  # without the shared state there is no limit: no stop
    return act


def note_stop(info: dict, act: dict) -> None:
    """Log the stop (stops.jsonl, governor.jsonl) before it is done."""
    from . import heavy_gov, heavy_gpu
    heavy_gpu.log_preempt_stop({**act, "unit": info["unit"]})
    heavy_gov.log("ram_stop", unit=info["unit"], why=act["why"], prio=info.get("prio"), who=info.get("who"),
                  ram_gib=round(act["bytes"] / heavy.GIB, 2))


def requeued(info: dict, act: dict, now: float | None = None) -> None:
    """The stopped job waits again, behind the jobs that wait now, with the restart rule of wait_why."""
    now = time.time() if now is None else now
    info.update(queue_since=now, ram_requeued={"t": now, "b": act["bytes"]},
                ram_stops=_recent(info.get("ram_stops"), now) + [now])


def wait_why(info: dict, now: float | None = None) -> str | None:
    """Why a job that this rule stopped does not start yet (None: this rule does not stop it)."""
    r = info.get("ram_requeued")
    c = cfg()
    mem = _memory() if r and c["hold_s"] > 0 else None
    if mem is None:
        return None
    now = time.time() if now is None else now
    if now - r["t"] >= WAIT_MAX_S:
        return None
    avail, total = mem
    need = r["b"] + total * c["pct"] / 100 + MARGIN_GIB * heavy.GIB
    if avail < need:
        r["fits_since"] = None
    else:
        r["fits_since"] = r.get("fits_since") or now
        if now - r["fits_since"] >= STEADY_S:
            return None
    return (f"RAM (#2784): this job was stopped because the RAM was low; it starts when {need / heavy.GIB:.1f} GiB "
            f"stay available for {STEADY_S / 60:.0f} min, or {WAIT_MAX_S / 60:.0f} min after its stop; "
            f"{avail / heavy.GIB:.1f} GiB now")


def status_lines(now: float | None = None) -> list[str]:
    from . import heavy_gpu
    c = cfg()
    if c["hold_s"] <= 0:
        return ["RAM preemption (#2784): off (HEAVY_RAM_PREEMPT_MIN 0)"]
    now = time.time() if now is None else now
    out = [f"RAM preemption (#2784): when less than {c['pct']:g} % of the RAM is available for {c['hold_s']:.0f} s, "
           f"one --resumable job stops and waits again"]
    st, mem = load(), _memory()
    if mem and mem[0] < mem[1] * c["pct"] / 100:
        line = f"  LOW now: {mem[0] / heavy.GIB:.1f} GiB available"
        if st.get("low_since") and now - float(st.get("t") or 0) <= GAP_S:
            line += f", for {now - st['low_since']:.0f} s"
        cands = candidates(heavy.holders(), c, now)
        out.append(line + (f"; next: {cands[0]['unit']}" if cands else "; no running job may be stopped for it"))
    pre = [r for r in heavy.recent_stops() if r.get("scenario") == heavy_gpu.RAM_PREEMPT]
    if pre:
        out.append(f"  stops in 24 h: {len(pre)}; last: {pre[-1].get('unit')} {pre[-1].get('name') or ''}: "
                   f"{pre[-1].get('why')}")
    return out


def poll(info: dict, slot, proc, ctrs=None) -> dict | None:
    """step() for heavy's poll loop: never raises, and logs the stop only if the job still runs."""
    try:
        act = step(info, slot, ctrs)
        if act is None or proc.poll() is not None:
            return None
        note_stop(info, act)
        return act
    except Exception as e:  # noqa: BLE001  this rule must not fail the job
        print(f"heavy: RAM preemption: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        return None
