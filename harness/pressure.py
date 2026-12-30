#!/usr/bin/env python3
"""pressure: the node pressure profile (work item 2676, user 12-30).

User decisions 12-30: "Let's start pausing jobs until we are compute bound rather than memory or disk bound, make this
target profile for now." and "Use the same profile for all compute nodes, internal or rented."

Profile "compute-bound" (PROFILES): a node may run jobs only while it is not memory-bound or disk-bound.
- Over (pause one more job, start no new one): IO PSI some avg60 > io_psi_max (30 %), or memory PSI some avg60 >
  mem_psi_max (10 %), or swap in + out > swap_mbs_max (20 MB/s), or a disk is saturated: busy >= disk_busy_max (90 %)
  and await >= disk_await_max_ms (20 ms). A reason must last over_hold_s (30 s) before the node is "over".
- Calm (resume): every number below its resume level (25 %, 5 %, 5 MB/s; a disk below 70 % busy or below 20 ms
  await) for resume_hold_s (60 s). Between the two levels nothing changes (hysteresis).
- One action at a time: settle_s (60 s) between two pauses or resumes; a paused job stays paused at least
  min_pause_s (120 s).

This file has no imports outside the Python standard library, so it runs as it is on every Linux node:
- 28palomas: heavy (harness/heavy_gov.py) uses the profile for its jobs (cgroup.freeze of the job's scope).
- Remote Linux nodes (zbox, msi-gt72s): a copy at ~/agent-work/bin/pressure:
    pressure check            the numbers now; exit 0 when the node is not over the profile, 75 when it is
    pressure run -- cmd...    wait until the node is not over, then run cmd and pause it (SIGSTOP of its process
                              group) while the node is over; resume it (SIGCONT) when the node is calm again
  Overrides for a test: PRESSURE_<KEY> (e.g. PRESSURE_IO_PSI_MAX=50), PRESSURE_PROFILE=off.
- pf-mac (macOS) has no PSI: scripts/mac/macnode.sh pauses on the macOS memory pressure level and the swap rate.
- msi-gp66 and arcade-rtx5070 (Windows), Colab and Vast.ai: the rule is in the harness onboarding (fit the batch in RAM, no swap).
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

PROC = Path("/proc")
SYS_BLOCK = Path("/sys/block")
SKIP_DISKS = ("loop", "ram", "zram", "sr", "fd", "dm-", "md", "nbd")
MB = 1e6
OVER_RC = 75

# Resume levels (work item 2724), from 28palomas on 12-30, 00:00-05:50 (sar): the 10-min means of IO PSI were 17-69 %
# and of the HDD await 15-69 ms; IO PSI avg60 was below 25 % in 9 of 35 samples and below 15 % in 4. With 15 %, 10 ms
# and 180 s, the node was never calm from 01:45 to 05:48 (governor.jsonl).
PROFILES: dict[str, dict[str, float]] = {
    "compute-bound": {
        "io_psi_max": 30.0, "io_psi_resume": 25.0,  # /proc/pressure/io some avg60 %
        "mem_psi_max": 10.0, "mem_psi_resume": 5.0,  # /proc/pressure/memory some avg60 %
        "swap_mbs_max": 20.0, "swap_mbs_resume": 5.0,  # swap in + out MB/s
        "disk_busy_max": 90.0, "disk_busy_resume": 70.0,  # % of the time with IO in flight (one disk)
        "disk_await_max_ms": 20.0, "disk_await_resume_ms": 20.0,  # mean time of one IO request (one disk)
        "over_hold_s": 30.0,  # a reason must last this long before the node is over
        "resume_hold_s": 60.0,  # all numbers below the resume levels this long before the node is calm
        "settle_s": 60.0,  # between two actions (pause or resume)
        "min_pause_s": 120.0,  # a paused job stays paused at least this long
        "sample_s": 10.0,  # the disk and swap rates are measured over at least this long
        # Only heavy (harness/heavy_gov.py) uses the keys below (work item 2724).
        "io_mbs": 5.0,  # a job causes the IO load of a disk from this MB/s on it,
        "io_stall_pct": 10.0,  # or when its tasks wait for a disk this % of the time (seeks: few MB/s, much waiting),
        "io_share_pct": 15.0,  # or when its containers do this % of the IOs of the disk
        "fall_pct": 25.0,  # a pause for IO that lowers the pressure by less than this ends after min_pause_s
        "max_pause_s": 900.0,  # no job stays paused longer (except while the node really swaps)
        "cooldown_s": 1800.0,  # after a pause that did not help or reached max_pause_s: no pause for IO this long
        "min_run_s": 300.0,  # after each other resume: no pause for IO this long
    },
}
DEFAULT_PROFILE = "compute-bound"
MODES = ("compute-bound", "shadow", "off")  # shadow: measure and log, no pause, no wait


def profile(name: str = DEFAULT_PROFILE, get=None) -> dict[str, float]:
    """The thresholds of a profile; get(key) may override a key (a number or None)."""
    p = dict(PROFILES.get(name) or PROFILES[DEFAULT_PROFILE])
    if get is not None:
        for k in p:
            v = get(k)
            if v is not None:
                p[k] = float(v)
    return p


# ------------------------------------------------------------- readings
def psi(kind: str, root: Path = PROC) -> dict[str, float] | None:
    """{"avg10", "avg60", "avg300"} of the "some" line of /proc/pressure/<kind>, or None (no PSI)."""
    try:
        line = (root / "pressure" / kind).read_text().splitlines()[0]
        vals = dict(x.split("=", 1) for x in line.split()[1:])
        return {k: float(vals[k]) for k in ("avg10", "avg60", "avg300")}
    except (OSError, IndexError, KeyError, ValueError):
        return None


def swap_pages(root: Path = PROC) -> int | None:
    try:
        vals = dict(line.split()[:2] for line in (root / "vmstat").read_text().splitlines() if line.strip())
        return int(vals["pswpin"]) + int(vals["pswpout"])
    except (OSError, KeyError, ValueError):
        return None


def whole_disks(sys_block: Path = SYS_BLOCK) -> set[str] | None:
    try:
        return {p.name for p in sys_block.iterdir() if not p.name.startswith(SKIP_DISKS)}
    except OSError:
        return None


def disk_counters(root: Path = PROC, disks: set[str] | None = None) -> dict[str, list[int]]:
    """{disk: [IOs done, ms spent on IOs, ms busy]} of the physical disks (not partitions, LVM or loop devices)."""
    disks = whole_disks() if disks is None else disks
    out = {}
    try:
        lines = (root / "diskstats").read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        f = line.split()
        if len(f) < 13 or f[2].startswith(SKIP_DISKS) or (disks is not None and f[2] not in disks):
            continue
        try:
            out[f[2]] = [int(f[3]) + int(f[7]), int(f[6]) + int(f[10]), int(f[12])]
        except ValueError:
            continue
    return out


def sample(root: Path = PROC, disks: set[str] | None = None, now: float | None = None) -> dict:
    """The raw counters now (one JSON-safe dict)."""
    return {"t": time.time() if now is None else now, "swap": swap_pages(root), "disks": disk_counters(root, disks)}


def numbers(prev: dict, cur: dict, root: Path = PROC, page: int | None = None) -> dict:
    """The pressure numbers: PSI now, and the swap and disk rates between two samples."""
    page = page or (os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096)
    dt = max(1e-3, cur["t"] - prev["t"])
    io, mem = psi("io", root), psi("memory", root)
    out: dict = {"t": cur["t"], "dt": round(dt, 1),
                 "io_psi": None if io is None else io["avg60"], "io_psi10": None if io is None else io["avg10"],
                 "mem_psi": None if mem is None else mem["avg60"], "swap_mbs": None, "disks": {}}
    if prev.get("swap") is not None and cur.get("swap") is not None:
        out["swap_mbs"] = round(max(0, cur["swap"] - prev["swap"]) * page / dt / MB, 1)
    for d, c in cur.get("disks", {}).items():
        p = prev.get("disks", {}).get(d)
        if not p:
            continue
        ios, ms, busy = (max(0, a - b) for a, b in zip(c, p))
        out["disks"][d] = {"busy": round(min(100.0, 100 * busy / (dt * 1000)), 1),
                           "await_ms": round(ms / ios, 1) if ios else 0.0, "iops": round(ios / dt, 1)}
    return out


# ------------------------------------------------------------- the profile
def over_reasons(n: dict, p: dict) -> list[dict]:
    """The reasons the node is over the profile now: [{"kind": io|mem|swap|disk, "disk"?, "text"}]."""
    out = []
    if n.get("io_psi") is not None and n["io_psi"] > p["io_psi_max"]:
        out.append({"kind": "io", "text": f"IO pressure {n['io_psi']:.0f} % (avg60; max {p['io_psi_max']:g})"})
    if n.get("mem_psi") is not None and n["mem_psi"] > p["mem_psi_max"]:
        out.append({"kind": "mem", "text": f"memory pressure {n['mem_psi']:.0f} % (avg60; max {p['mem_psi_max']:g})"})
    if n.get("swap_mbs") is not None and n["swap_mbs"] > p["swap_mbs_max"]:
        out.append({"kind": "swap", "text": f"swap {n['swap_mbs']:.0f} MB/s (max {p['swap_mbs_max']:g})"})
    for d, x in sorted(n.get("disks", {}).items()):
        if x["busy"] >= p["disk_busy_max"] and x["await_ms"] >= p["disk_await_max_ms"]:
            out.append({"kind": "disk", "disk": d, "text": f"disk {d} {x['busy']:.0f} % busy, await "
                        f"{x['await_ms']:.0f} ms (max {p['disk_busy_max']:g} % and {p['disk_await_max_ms']:g} ms)"})
    return out


def not_calm(n: dict, p: dict) -> list[dict]:
    """The numbers at or above their resume levels (empty: calm)."""
    out = []
    if n.get("io_psi") is not None and n["io_psi"] >= p["io_psi_resume"]:
        out.append({"kind": "io", "text": f"IO pressure {n['io_psi']:.0f} % (resume below {p['io_psi_resume']:g})"})
    if n.get("mem_psi") is not None and n["mem_psi"] >= p["mem_psi_resume"]:
        out.append({"kind": "mem", "text": f"memory pressure {n['mem_psi']:.0f} % (resume below "
                    f"{p['mem_psi_resume']:g})"})
    if n.get("swap_mbs") is not None and n["swap_mbs"] >= p["swap_mbs_resume"]:
        out.append({"kind": "swap", "text": f"swap {n['swap_mbs']:.0f} MB/s (resume below {p['swap_mbs_resume']:g})"})
    for d, x in sorted(n.get("disks", {}).items()):
        if x["busy"] >= p["disk_busy_resume"] and x["await_ms"] >= p["disk_await_resume_ms"]:
            out.append({"kind": "disk", "disk": d, "text": f"disk {d} {x['busy']:.0f} % busy, await "
                        f"{x['await_ms']:.0f} ms (resume below {p['disk_busy_resume']:g} % or "
                        f"{p['disk_await_resume_ms']:g} ms)"})
    return out


def track(state: dict, n: dict, p: dict, now: float) -> dict:
    """The hysteresis: state {"over": bool, "pending_since", "calm_since", "over_since", "reasons", "busy"} after the
    numbers n. "reasons": over_reasons now; "busy": not_calm now. Returns a new dict."""
    s = {"over": False, **state}
    reasons, busy = over_reasons(n, p), not_calm(n, p)
    s["reasons"], s["busy"] = reasons, busy
    if not s.get("over"):
        s["calm_since"] = None
        if reasons:
            s["pending_since"] = now if s.get("pending_since") is None else s["pending_since"]
            if now - s["pending_since"] >= p["over_hold_s"]:
                s.update(over=True, over_since=now, pending_since=None)
        else:
            s["pending_since"] = None
    else:
        if busy:
            s["calm_since"] = None
        else:
            s["calm_since"] = now if s.get("calm_since") is None else s["calm_since"]
            if now - s["calm_since"] >= p["resume_hold_s"]:
                s.update(over=False, over_since=None, calm_since=None, pending_since=None)
    return s


def saturated_disks(s: dict) -> set[str]:
    """The disks named by the reasons of a node that is over (high levels now, else the resume levels)."""
    ds = {r["disk"] for r in s.get("reasons") or [] if r["kind"] == "disk"}
    return ds or {r["disk"] for r in s.get("busy") or [] if r["kind"] == "disk"}


def disk_only(s: dict) -> bool:
    """True: the node is over only because of known disks (IO pressure, a saturated disk); no memory or swap reason."""
    rs = list(s.get("reasons") or []) or list(s.get("busy") or [])
    return bool(saturated_disks(s)) and all(r["kind"] in ("io", "disk") for r in rs)


def summary(n: dict | None, s: dict | None = None) -> str:
    if not n:
        return "no reading"
    parts = [f"IO pressure {n['io_psi']:.0f} %" if n.get("io_psi") is not None else "IO pressure ?",
             f"memory pressure {n['mem_psi']:.0f} %" if n.get("mem_psi") is not None else "memory pressure ?",
             f"swap {n['swap_mbs']:.0f} MB/s" if n.get("swap_mbs") is not None else "swap ?"]
    parts += [f"{d} {x['busy']:.0f} % busy {x['await_ms']:.0f} ms await" for d, x in sorted(n.get("disks", {}).items())
              if x["busy"] >= 5]
    return ", ".join(parts)


# ------------------------------------------------------------- the CLI for nodes without heavy
def _env_get(k: str) -> float | None:
    v = os.environ.get(f"PRESSURE_{k.upper()}", "").strip()
    try:
        return float(v) if v else None
    except ValueError:
        return None


def _mode() -> str:
    m = os.environ.get("PRESSURE_PROFILE", DEFAULT_PROFILE).strip().lower()
    return m if m in MODES else DEFAULT_PROFILE


def _say(msg: str) -> None:
    print(f"pressure: {msg}", file=sys.stderr, flush=True)


def check_main(sample_s: float = 2.0) -> int:
    p = profile(get=_env_get)
    a = sample()
    time.sleep(sample_s)
    n = numbers(a, sample())
    reasons = over_reasons(n, p)
    print(json.dumps({"profile": _mode(), "over": bool(reasons), "reasons": [r["text"] for r in reasons], **n}))
    return OVER_RC if reasons and _mode() == "compute-bound" else 0


def run_main(cmd: list[str], max_wait: float = 3600.0, poll: float = 5.0) -> int:
    """Wait until the node is not over, run cmd in its own process group, pause it while the node is over."""
    mode, p = _mode(), profile(get=_env_get)
    act = mode == "compute-bound"
    prev, state = sample(), {}
    time.sleep(min(2.0, p["sample_s"]))
    t0 = time.time()
    while True:  # admission: the reasons now (no hold), so a calm node starts the job at once
        cur = sample()
        n = numbers(prev, cur)
        reasons = over_reasons(n, p)
        if not reasons or not act:
            break
        if time.time() - t0 > max_wait:
            _say(f"gave up after waiting {max_wait:.0f} s: the node is over the profile ({reasons[0]['text']})")
            return OVER_RC
        _say(f"waiting: the node is over the {mode} profile: {'; '.join(r['text'] for r in reasons)}")
        time.sleep(30)
        prev = cur
    proc = subprocess.Popen(cmd, start_new_session=True)
    paused_at: float | None = None
    last_action = 0.0

    def sig(pgid_sig):
        try:
            os.killpg(proc.pid, pgid_sig)
        except OSError:
            pass

    def on_signal(signum, frame):
        sig(signal.SIGCONT)  # a paused job must run to handle the signal
        sig(signum)

    for s_ in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s_, on_signal)
    prev = cur
    try:
        while True:
            try:
                return _rc(proc.wait(timeout=poll))
            except subprocess.TimeoutExpired:
                pass
            cur = sample()
            if cur["t"] - prev["t"] < p["sample_s"]:
                continue
            n, prev = numbers(prev, cur), cur
            now = time.time()
            state = track(state, n, p, now)
            if not act:
                continue
            if paused_at is None and state.get("over") and state["reasons"] and now - last_action >= p["settle_s"]:
                sig(signal.SIGSTOP)
                paused_at = last_action = now
                _say(f"PAUSED the job (process group {proc.pid}): {'; '.join(r['text'] for r in state['reasons'])}")
            elif paused_at is not None and not state.get("over") and now - paused_at >= p["min_pause_s"]:
                sig(signal.SIGCONT)
                _say(f"RESUMED the job after {now - paused_at:.0f} s: {summary(n)}")
                paused_at, last_action = None, now
    finally:
        if paused_at is not None:
            sig(signal.SIGCONT)


def _rc(rc: int) -> int:
    return 128 - rc if rc < 0 else rc


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["check"]:
        return check_main()
    if argv[:1] == ["run"]:
        rest = argv[1:]
        max_wait = 3600.0
        if rest[:1] == ["--max-wait"] and len(rest) > 2:
            max_wait, rest = float(rest[1]), rest[2:]
        if rest[:1] == ["--"] and len(rest) > 1:
            return run_main(rest[1:], max_wait)
    print(__doc__.split("Profile")[0].strip() + "\n\nusage: pressure check | pressure run [--max-wait S] -- cmd...",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
