"""System health: memory levels, the state file, and the last-resort action.

Memory is the cause of the hard crashes so far: programs fill the RAM and the
swap, the machine thrashes, and it freezes. Three parts work together:

- The process recorder (memmon, in the uptime monitor) samples memory every 10 s
  (every 2 s when not ok), classifies it here, and writes data/health.json.
  At `critical` it acts at once (act()): it stops a process or job that is
  safe to stop, because an agent would be too slow then. The order (#2142) is below.
- The watchdog posts a Discord alert when the level rises.
- The bot tells the health agent (HEALTH_AGENT, default: the instance that works
  in the harness repo) to take preventive measures at `warn`, before it is
  critical: find what grows, ask its owner to pause it, stop or restart jobs,
  and add memory limits.

Levels (available memory = MemAvailable, % of RAM; PSI = /proc/pressure/memory):
  warn      available < HEALTH_WARN_PCT, or swap >= 80% used with available < 30%,
            or PSI "some" avg10 >= 20%
  critical  available < HEALTH_CRIT_PCT, or PSI "full" avg10 >= 30%

Cause (cause()): "io" (a disk stall) when IO PSI "some" avg10 >= HEALTH_IO_PSI_PCT and available
>= 2 x HEALTH_WARN_PCT. A saturated disk makes tasks wait in page-cache reclaim, so memory PSI rises
while the RAM is plentiful. Then the reasons say "disk stall", the state lists the top IO users
(iomon.py), and the monitor takes no memory action. Else the cause is "memory".

Quiet stall (local_stall, #1530): a WARN whose only reason is memory PSI, while available >= 2 x
HEALTH_WARN_PCT, is a false alarm if the stall is brief (PSI some avg300 < BRIEF_AVG300) or local (one
hot cgroup with its own memory limit: a heavy job's scope or a capped container reclaims at its own
limit). Then the level stays ok, the state has "quiet" (with the cgroup's owner), and the monitor only
logs it. If that cgroup is near its cap and is a heavy job, the bot tells the job's owner (worklog send).

Victim order (Actor.act, #2142):
  0. Large scripts that an agent started outside heavy (HEALTH_SCRIPT_GIB or more, harness/rogue.py, #2834), biggest
     first, until they free enough. No heavy job stops in that round. The agent gets one message. HEALTH_SCRIPT_FIRST=0:
     off. At warn or worse the agent gets one warning per script (Actor.warn_scripts).
  1. Non-prod heavy jobs (prio not prod; holds are not jobs), biggest first, with the `heavy stop`
     semantic (the job's scope and its labelled containers; heavy logs the stop and the rerun command).
     One action stops as many as are needed to free enough (need_mib: MemAvailable back to
     HEALTH_WARN_PCT), but they are taken only if they free enough or are bigger than the biggest
     other target (else a runaway process is the better choice).
  2. The biggest other process that is safe to stop (the old rule).
  3. Processes of prod heavy jobs.
  4. Last: a process whose memory is covered by an active heavy hold with a declared peak >= the
     memory that the hold's cgroup uses now (e.g. the reconstructor container that runs a user build in
     "hold: big reconstruction ... up to 15 GiB"; on 12-25 the monitor restarted it and the build was lost).
  The link from a process to a hold: the process's cgroup is in the hold's "cgroup" (slot info; the map
  updater writes the reconstructor container's cgroup). Else, if the hold has no cgroup, its "unit" is
  the process's heavy unit or the heavy.unit label of its container. A hold without a declared peak, or
  that uses more than its peak, does not cover the process. Limit: a hold that records neither a cgroup
  nor a unit that its container carries as heavy.unit cannot be linked; its container is then an
  ordinary target. The action line and event say why the target was chosen.
  The harness, the agents, the desktop, sshd and the databases are never targets (protected()).

Containers (Actor): the monitor restarts a container only if it grows (a capped container that is
flat is skipped: reclaim at its own limit is not a runaway). After the restart it verifies that the
container runs, and starts it again if not (in a thread, off the sampler's path); if it cannot, it
posts a loud alert with the command to start it.

A repeat WARN turn is held back (repeat_hold) while one capped owner stays the top user and
nothing else changes; a reminder still goes every HEALTH_WARN_REPEAT_MIN minutes.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from . import config

log = logging.getLogger("health")

STATE_PATH: Path = config.DATA_DIR / "health.json"
LEVELS = ("ok", "warn", "critical")
MIN_TARGET_MIB = 1024  # never act on a process smaller than this
KILL_AFTER = 15.0  # seconds after SIGTERM before SIGKILL, if memory is still critical (a namespace PID 1
# without a SIGTERM handler gets SIGKILL at once: see ns_init_without_term)
# Never stopped by the harness: the agents, the desktop, remote access, databases, container daemons.
PROTECTED_NAMES = {
    "claude", "kimi", "muse", "node", "systemd", "sshd", "sshd-session", "dbus-daemon", "dbus-broker",
    "Xorg", "Xwayland", "gnome-shell", "gdm", "pipewire", "wireplumber", "pulseaudio", "postgres",
    "dockerd", "containerd", "containerd-shim", "containerd-shim-runc-v2", "tailscaled", "cloudflared",
    "earlyoom", "journald", "systemd-journald", "NetworkManager", "polkitd",
}
PROTECTED_CMD = re.compile(r"-m harness\.(bot|uptime|watchdog)\b|harness/(bot|uptime|watchdog)\.py")
CONTAINER = re.compile(r"docker[-/]([0-9a-f]{64})")
HEAVY_UNIT = re.compile(r"\b(heavy-[a-z0-9-]+-\d+)\.scope\b")  # a heavy job's own scope heavy-<class>-<pid>
RESTOP_S = 120.0  # seconds a heavy job that the monitor stopped is not chosen again
WARN_SCRIPTS_S = 10.0  # seconds between two searches for large scripts to warn about (#2834)
CG_ROOT = Path("/sys/fs/cgroup")
GROW_WINDOW = 300.0  # seconds of memory history used to tell if a container grows
GROW_MIB = 512  # a container that grew less than this in GROW_WINDOW is flat
RESTART_TIMEOUT = 60  # seconds for `docker restart`
VERIFY_S = 60  # seconds to wait for the container to run after the restart
START_DELAYS = (0, 60, 120)  # `docker start` tries, seconds after the verify (3 tries over 3 min)
START_VERIFY_S = 30  # seconds to wait for the container to run after each `docker start`


def cause(avail_pct: float, io_some: float | None) -> str:
    """"io" if the disk is saturated and the RAM is plentiful (a disk stall), else "memory"."""
    if io_some is not None and io_some >= config.HEALTH_IO_PSI_PCT and avail_pct >= 2 * config.HEALTH_WARN_PCT:
        return "io"
    return "memory"


def classify(avail_pct: float, swap_pct: float | None, psi_some: float | None,
             psi_full: float | None, io_some: float | None = None) -> tuple[str, list[str]]:
    """(level, reasons) for one memory sample (with io_some: IO PSI some avg10, for the cause)."""
    level, reasons = _classify(avail_pct, swap_pct, psi_some, psi_full)
    if level != "ok" and cause(avail_pct, io_some) == "io":
        mem = ", ".join(f"{k} {v:.0f}%" for k, v in (("some", psi_some), ("full", psi_full)) if v is not None)
        reasons = [f"disk stall: tasks waited for disk IO {io_some:.0f}% of the time, {avail_pct:.1f}% of RAM "
                   f"available; the memory pressure ({mem}) comes from the disk, not from a lack of RAM"]
    return level, reasons


BRIEF_AVG300 = 10.0  # memory PSI "some" avg300 under this: the stall is short (#1530)
HOT_MIN = 5.0  # a cgroup's own memory PSI "some" avg10 at or above this (and half the system value) is hot
NEAR_CAP = 0.9  # a cgroup that uses this share of its own limit is near its cap


def psi_some(path: Path) -> tuple[float | None, float | None]:
    """(some avg10, some avg300) of a memory.pressure file, or (None, None)."""
    for line in _read(path).splitlines():
        if line.startswith("some"):
            try:
                vals = dict(x.split("=", 1) for x in line.split()[1:])
                return float(vals.get("avg10", 0)), float(vals.get("avg300", 0))
            except ValueError:
                break
    return None, None


def _limit(cg: Path) -> int | None:
    """The cgroup's own memory limit in MiB (the lower of memory.max and memory.high), or None."""
    vals = [v for v in (_mib(_read(cg / "memory.max")), _mib(_read(cg / "memory.high"))) if v is not None]
    return min(vals) if vals else None


def hot_cgroups(system_some: float, root: Path | None = None, depth: int = 10) -> list[dict]:
    """The deepest cgroups whose own memory pressure explains the system pressure: own "some" avg10 at
    least HOT_MIN and half of system_some, and no child that is hot too. A parent's pressure includes its
    children's, so only hot cgroups are walked. Each: cg (path under root), some, current and limit (MiB)."""
    root = CG_ROOT if root is None else root
    floor = max(HOT_MIN, system_some / 2)
    out: list[dict] = []

    def walk(d: Path, left: int) -> bool:
        hot = False
        try:
            subs = sorted(c for c in d.iterdir() if c.is_dir())
        except OSError:
            subs = []
        for c in subs:
            some, _ = psi_some(c / "memory.pressure")
            if some is None or some < floor:
                continue
            hot = True
            if left <= 0 or not walk(c, left - 1):
                out.append({"cg": "/" + str(c.relative_to(root)), "some": some,
                            "current": _mib(_read(c / "memory.current")), "limit": _limit(c)})
        return hot

    walk(root, depth)
    return out


def local_stall(level: str, reasons: list[str], avail_pct: float, psi_some: float | None,
                psi_some300: float | None, hot) -> dict | None:
    """A memory WARN that is a false alarm (#1530), as {"kind", "text", ...}, or None for a real WARN.

    Only a WARN whose sole reason is memory pressure (PSI some), while RAM is plentiful (available
    >= 2 x HEALTH_WARN_PCT), can be quiet:
      brief  PSI some avg300 < BRIEF_AVG300: a short stall, not a trend.
      local  exactly one hot cgroup (hot_cgroups) and it has its own memory limit: the stall is its own
             reclaim at its limit (a heavy job's scope, a container), not a lack of RAM. "near_cap" is
             True if it uses NEAR_CAP of its limit or more (then its owner may be told).
    Pressure spread over several cgroups, or in a cgroup without its own limit, stays a WARN.
    hot: the hot cgroups, or a function that returns them (called only when needed)."""
    if level != "warn" or psi_some is None or avail_pct < 2 * config.HEALTH_WARN_PCT:
        return None
    if [r for r in reasons if not r.startswith("tasks waited for memory")]:
        return None  # low available RAM or swap: a real WARN
    if psi_some300 is not None and psi_some300 < BRIEF_AVG300:
        return {"kind": "brief", "text": (f"brief memory stall: tasks waited for memory {psi_some:.0f}% of the "
                                          f"last 10 s but {psi_some300:.0f}% of the last 5 min; "
                                          f"{avail_pct:.1f}% of RAM available")}
    cgs = hot() if callable(hot) else hot
    if len(cgs) != 1 or cgs[0].get("limit") is None:
        return None
    h = cgs[0]
    cur, lim = h.get("current"), h["limit"]
    near = cur is not None and cur >= NEAR_CAP * lim
    return {"kind": "local", "cg": h["cg"], "some": h["some"], "current": cur, "limit": lim, "near_cap": near,
            "text": (f"local memory stall: the pressure ({psi_some:.0f}%) is inside one capped cgroup {h['cg']} "
                     f"(own pressure {h['some']:.0f}%, uses {cur if cur is not None else '?'} of {lim} MiB"
                     f"{', near its cap' if near else ''}); {avail_pct:.1f}% of RAM available")}


def _classify(avail_pct: float, swap_pct: float | None, psi_some: float | None,
              psi_full: float | None) -> tuple[str, list[str]]:
    crit, warn = [], []
    if avail_pct < config.HEALTH_CRIT_PCT:
        crit.append(f"only {avail_pct:.1f}% of RAM available")
    if psi_full is not None and psi_full >= 30:
        crit.append(f"all tasks stalled on memory {psi_full:.0f}% of the time")
    if crit:
        return "critical", crit
    if avail_pct < config.HEALTH_WARN_PCT:
        warn.append(f"{avail_pct:.1f}% of RAM available")
    if swap_pct is not None and swap_pct >= 80 and avail_pct < 30:
        warn.append(f"swap {swap_pct:.0f}% used, {avail_pct:.1f}% of RAM available")
    if psi_some is not None and psi_some >= 20:
        warn.append(f"tasks waited for memory {psi_some:.0f}% of the time")
    return ("warn", warn) if warn else ("ok", [])


_HEAVY_OWNER = re.compile(r"^heavy \S+ job of (\S+)$")


def name_owner(quiet: dict, cache: dict[str, tuple[str, str | None]] | None = None) -> dict:
    """The quiet note with the owner of its cgroup (owners.owner) and, for a heavy job, its worker
    (the agent to tell). cache: cgroup -> (owner, worker), so docker is not asked at each sample."""
    cg = quiet.get("cg")
    if not cg:
        return quiet
    if cache is None or cg not in cache:
        from . import owners
        try:
            who = owners.owner(0, owners.Context(), cg=cg)
        except Exception:
            who = "?"
        m = _HEAVY_OWNER.match(who)
        got = (who, m.group(1) if m and m.group(1) != "?" else None)
        if cache is None:
            return {**quiet, "owner": got[0], "worker": got[1]}
        cache[cg] = got
    who, worker = cache[cg]
    return {**quiet, "owner": who, "worker": worker, "text": quiet["text"].replace(cg, f"{cg} [{who}]", 1)}


def capped(owner: str) -> bool:
    """True if the owner has a memory cap: a container or unit with MemoryMax, or a heavy job (always capped)."""
    return "(MemoryMax " in owner or owner.startswith("heavy ")


_NUMBERED = re.compile(r"^((?:container|unit) )(\S+?)(?:[-_.]?\d+)+(?=$|[\s,])")


def owner_group(owner: str) -> str:
    """The owner without the number of its instance: "container pf-off482" and "container pf-off445"
    are both "container pf-off*"; a memory limit or the starting agent stays in the name."""
    return _NUMBERED.sub(r"\1\2*", owner)


def owner_sizes(top_mem: list[dict], group: bool = False) -> dict[str, int]:
    """MiB (RSS + swap) per owner (per owner group with group=True) in the top list, biggest first."""
    sizes: dict[str, int] = {}
    for p in top_mem:
        o = p.get("owner") or ("pid ?" if group else f"pid {p.get('pid')}")
        o = owner_group(o) if group else o
        sizes[o] = sizes.get(o, 0) + p.get("rss_mib", 0) + p.get("swap_mib", 0)
    return dict(sorted(sizes.items(), key=lambda kv: -kv[1]))


def warn_snapshot(state: dict) -> dict:
    """What a sent WARN saw; repeat_hold compares the next WARNs with it."""
    return {"ts": state.get("ts", time.time()), "avail_pct": state.get("avail_pct", 0.0),
            "swap_used_pct": state.get("swap_used_pct") or 0.0,
            "owners": owner_sizes(state.get("top_mem", []), group=True)}


def repeat_hold(state: dict, last: dict | None, now: float, repeat_s: float) -> str | None:
    """Why a repeat WARN turn is not needed (the reason to log), or None to send it.

    Hold it only while the level is warn, the top owner is the same capped owner as at the last
    WARN, no other owner grew 1 GiB or entered the top 3 (at 1 GiB or more), available RAM did not
    fall 3 points, swap did not rise 5 points, and the last WARN is less than repeat_s old.
    Owners are compared by group (owner_group): a new container or unit of the same kind
    ("container pf-off*") is not a change. A critical level is never held."""
    if state.get("level") != "warn" or not last:
        return None
    if now - last["ts"] >= repeat_s:
        return None
    sizes, before = owner_sizes(state.get("top_mem", []), group=True), last.get("owners", {})
    if not sizes or not before:
        return None
    top = next(iter(sizes))
    if top != next(iter(before)) or not capped(top):
        return None
    if any(o not in list(before)[:3] and mib >= 1024 for o, mib in list(sizes.items())[:3]):
        return None
    if any(o != top and mib - before.get(o, 0) > 1024 for o, mib in sizes.items()):
        return None
    avail, swap = state.get("avail_pct", 0.0), state.get("swap_used_pct") or 0.0
    if last["avail_pct"] - avail >= 3 or swap - last["swap_used_pct"] >= 5:
        return None
    return (f"steady: top user {top} is capped, {avail:.1f}% available (was {last['avail_pct']:.1f}%), "
            f"swap {swap:.0f}% (was {last['swap_used_pct']:.0f}%), no other owner grew; "
            f"next reminder in {(repeat_s - (now - last['ts'])) / 60:.0f} min")


def write_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(STATE_PATH)


def read_state() -> dict | None:
    try:
        return json.loads(STATE_PATH.read_text())
    except (OSError, ValueError):
        return None


def _name(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return ""


def _uid(pid: int) -> int | None:
    try:
        return Path(f"/proc/{pid}").stat().st_uid
    except OSError:
        return None


def container_of(pid: int) -> str | None:
    """The Docker container id of a process, if it runs in one."""
    try:
        m = CONTAINER.search(Path(f"/proc/{pid}/cgroup").read_text())
    except OSError:
        return None
    return m.group(1) if m else None


def ns_init_without_term(pid: int) -> bool:
    """True if pid is PID 1 in its own PID namespace (e.g. a container's main process) and has no SIGTERM handler.

    The kernel drops SIGTERM to such a process (12-27: `osmium extract` as a container's PID 1 stayed up);
    only SIGKILL stops it. The host init (pid 1) is never this case."""
    if pid == 1:
        return False
    try:
        status = Path(f"/proc/{pid}/status").read_text()
    except OSError:
        return False
    m = re.search(r"^NSpid:\s*(.+)$", status, re.M)
    ids = m.group(1).split() if m else []
    if len(ids) < 2 or ids[-1] != "1":
        return False
    caught = re.search(r"^SigCgt:\s*([0-9a-fA-F]+)$", status, re.M)
    return not (caught and int(caught.group(1), 16) & (1 << (signal.SIGTERM - 1)))


def protected(pid: int, cmd: str, extra: set[int] = frozenset()) -> bool:
    return (pid in extra or pid == os.getpid() or _name(pid) in PROTECTED_NAMES
            or bool(PROTECTED_CMD.search(cmd)))


def pick_target(top_mem: list[dict], extra_protected: set[int] = frozenset(), skip=None) -> dict | None:
    """The biggest process that is safe to stop (at least MIN_TARGET_MIB).

    skip(process) returns a reason not to act on it (e.g. a flat capped container), or None."""
    for p in top_mem:
        size = p.get("rss_mib", 0) + p.get("swap_mib", 0)
        if size < MIN_TARGET_MIB:
            return None
        if not protected(p["pid"], p.get("cmd", ""), extra_protected) and not (skip and skip(p)):
            return {**p, "size_mib": size}
    return None


def _scope(cid: str) -> Path:
    return CG_ROOT / "system.slice" / f"docker-{cid}.scope"


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def _mib(text: str) -> int | None:
    try:
        return int(text) // (1 << 20)
    except ValueError:
        return None


def container_memory(cid: str) -> dict:
    """The container cgroup's own memory: current and max (MiB; max None if no cap), the events
    (oom, max: times it hit its cap) and its own memory pressure (full avg10)."""
    cg = _scope(cid)
    events = dict(line.split() for line in _read(cg / "memory.events").splitlines() if len(line.split()) == 2)
    full = None
    for line in _read(cg / "memory.pressure").splitlines():
        if line.startswith("full"):
            try:
                full = float(dict(x.split("=", 1) for x in line.split()[1:]).get("avg10", 0))
            except ValueError:
                pass
    return {"current": _mib(_read(cg / "memory.current")), "max": _mib(_read(cg / "memory.max")),
            "max_events": int(events.get("max", 0) or 0), "oom": int(events.get("oom", 0) or 0), "psi_full": full}


def docker_state(cid: str) -> str:
    """The container's state (running, exited, restarting, ...), or the error."""
    try:
        r = subprocess.run(["docker", "inspect", "-f", "{{.State.Status}}", cid],
                           capture_output=True, text=True, timeout=20)
        return r.stdout.strip() if r.returncode == 0 else f"? {(r.stderr.strip() or f'rc {r.returncode}')[:120]}"
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"? {str(e)[:120]}"


def _docker(*args: str, timeout: float) -> str:
    """"ok", or the error of a docker command."""
    try:
        r = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
        return "ok" if r.returncode == 0 else (r.stderr.strip() or f"rc {r.returncode}")[:200]
    except (OSError, subprocess.TimeoutExpired) as e:
        return str(e)[:200]


def post_alert(text: str) -> None:
    """A loud alert in the last active channel (as the watchdog posts: REST, no gateway)."""
    try:
        from . import watchdog
        channels = watchdog._alert_channels(json.loads(config.HEARTBEAT_PATH.read_text()))
        watchdog._post_all(channels[:1] or channels, text[:1900])
    except Exception:
        log.exception("health: could not post the alert")


def need_mib(meminfo: Path = Path("/proc/meminfo")) -> int | None:
    """MiB to free so that MemAvailable is HEALTH_WARN_PCT of RAM again: 0 if it is already at or above that
    level, None if /proc/meminfo is unreadable (then Actor.act acts as before #2396)."""
    try:
        m = {k: int(v.split()[0]) for k, v in (ln.split(":", 1) for ln in meminfo.read_text().splitlines() if ":" in ln)}
        return max(0, int((m["MemTotal"] * config.HEALTH_WARN_PCT / 100 - m["MemAvailable"]) / 1024))
    except (OSError, ValueError, KeyError, IndexError):
        return None


def proc_cgroup(pid: int) -> str:
    """The cgroup v2 path of a process, without the leading "/" ("" if unknown)."""
    try:
        for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
            if line.startswith("0::"):
                return line[3:].strip().lstrip("/")
    except OSError:
        pass
    return ""


def _cg_mib(rel: str) -> int | None:
    return _mib(_read(CG_ROOT / rel.lstrip("/") / "memory.current")) if rel else None


def _unit_labels() -> dict[str, str]:
    """container id -> its heavy.unit label (one docker call)."""
    if not shutil.which("docker"):
        return {}
    try:
        out = subprocess.run(["docker", "ps", "--no-trunc", "--filter", "label=heavy.unit",
                              "--format", '{{.ID}} {{.Label "heavy.unit"}}'],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    return {cid: unit.strip() for cid, _, unit in (ln.partition(" ") for ln in out.splitlines()) if cid and unit.strip()}


def heavy_view() -> dict:
    """What act() needs from heavy (read only): {"jobs": running heavy jobs of this user (not holds), biggest first,
    {unit, prio, cls, who, name, size_mib, job}; "holds": [{unit, reason, cgroup, peak_mib, used_mib}];
    "labels": container id -> heavy.unit; "pids": all processes that hold a slot}.
    size_mib: memory.current of the job's scope + its labelled containers."""
    from . import heavy
    held = heavy.holders()
    labels = _unit_labels() if held else {}
    by_unit: dict[str, list[str]] = {}
    for cid, unit in labels.items():
        by_unit.setdefault(unit, []).append(cid)
    jobs, holds, seen = [], [], set()
    for h in held:
        name, unit = str(h.get("name") or ""), str(h.get("unit") or "")
        if name.startswith("hold:"):
            key = (h.get("pid"), name)
            if key in seen:
                continue
            seen.add(key)
            peak = h.get("peak_gib")
            if peak is None:
                m = re.search(r"up to (\d+(?:\.\d+)?)\s*GiB", name, re.I)
                peak = m.group(1) if m else None
            try:
                peak_mib = None if peak is None else int(float(peak) * 1024)
            except (TypeError, ValueError):
                peak_mib = None
            cg = str(h.get("cgroup") or "").lstrip("/")
            holds.append({"unit": unit, "reason": name.removeprefix("hold:").strip(), "cgroup": cg,
                          "peak_mib": peak_mib, "used_mib": _cg_mib(cg)})
            continue
        if not re.fullmatch(r"heavy-[a-z0-9-]+-\d+", unit) or unit in {j["unit"] for j in jobs}:
            continue
        scopes = list(CG_ROOT.glob(f"user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service/app.slice/{unit}.scope"))
        ctrs = by_unit.get(unit, [])
        if not scopes and not ctrs:  # not ours (another user's job), or it ended
            continue
        size = sum(_mib(_read(s / "memory.current")) or 0 for s in scopes)
        size += sum(_cg_mib(f"system.slice/docker-{cid}.scope") or 0 for cid in ctrs)
        jobs.append({"unit": unit, "prio": str(h.get("prio") or "normal"), "cls": str(h.get("slot", "")).split(".")[0],
                     "who": h.get("who"), "name": name or str(h.get("cmd") or "")[:60], "size_mib": size,
                     "job": {**h, "state": "running", "class": str(h.get("slot", "")).split(".")[0], "hold": False}})
    jobs.sort(key=lambda j: -j["size_mib"])
    return {"jobs": jobs, "holds": holds, "labels": labels, "pids": {h["pid"] for h in held if h.get("pid")}}


def link(p: dict, view: dict) -> dict:
    """Mark a top_mem process with its heavy job unit ("unit") and the hold that covers it ("hold": the hold, with
    "use_mib"), see the module doc (victim order). A hold covers it only with a declared peak >= the use now."""
    cg = proc_cgroup(p["pid"])
    cid = (CONTAINER.search(cg) or [None, None])[1] if cg else container_of(p["pid"])
    m = HEAVY_UNIT.search(cg)
    unit = m.group(1) if m else (view["labels"].get(cid) if cid else None)
    p["unit"] = unit
    for h in view["holds"]:
        if h["cgroup"]:
            if not (cg == h["cgroup"] or cg.startswith(h["cgroup"] + "/")):
                continue
            use = h["used_mib"]
        elif h["unit"] and h["unit"] in (unit, view["labels"].get(cid) if cid else None):
            use = container_memory(cid)["current"] if cid else None
        else:
            continue
        use = use if use is not None else p.get("rss_mib", 0) + p.get("swap_mib", 0)
        if h["peak_mib"] is None:
            p["hold_note"] = f"in hold {h['reason']} (no declared peak: not covered)"
        elif h["peak_mib"] < use:
            p["hold_note"] = (f"in hold {h['reason']}, but it uses {use} MiB, over its declared peak "
                              f"{h['peak_mib']} MiB: not covered")
        else:
            p["hold"] = {**h, "use_mib": use}
            break
    return p


def _hold_text(h: dict) -> str:
    return (f"hold {h['unit'] or '?'} ({h['reason']}; declared peak {h['peak_mib'] / 1024:.1f} GiB "
            f">= use now {h['use_mib'] / 1024:.1f} GiB)")


class Actor:
    """The last-resort action at `critical`: stop large agent scripts outside heavy, then non-prod heavy jobs,
    else the biggest process that is safe to stop; a process covered by a heavy hold is the last choice (see the module doc, victim order).

    No action while the cause is a disk stall ("io"), and none while RAM available is at or above
    HEALTH_WARN_PCT (need_mib() == 0, #2396); a pending SIGTERM is still escalated first. A container is restarted only if it grows;
    a thread then verifies that it runs again (see restart_container)."""

    def __init__(self, append_event=None, alert=post_alert, sleep=time.sleep):
        self.append_event = append_event
        self.alert = alert
        self.sleep = sleep
        self.pending: dict[int, float] = {}  # pid -> when SIGTERM was sent
        self.last_action = 0.0
        self.history: dict[str, list[tuple[float, int]]] = {}  # container id -> [(ts, memory.current MiB)]
        self.restarting: set[str] = set()  # containers a thread restarts now
        self.notes: list[str] = []  # lines from the restart threads, for the state's actions
        self.lock = threading.Lock()
        self.io_noted = False
        self.mem_ok_noted = False
        self.skip_noted = 0.0
        self.stopped: dict[str, float] = {}  # heavy unit -> when the monitor stopped it
        self.scripts: dict[int, tuple] = {}  # pid -> (rogue.Proc, when SIGTERM was sent), #2834
        self.scripts_tried: dict[tuple, float] = {}  # (pid, start time) of a stopped script -> when
        self.scripts_told: set[tuple] = set()  # (pid, start time) of the scripts whose agent got a message
        self.scripts_checked = 0.0
        self.view = heavy_view  # tests replace these
        self.need = need_mib

    def observe(self, top_mem: list[dict], now: float | None = None) -> None:
        """Record the memory of the containers in the top list (to tell if they grow)."""
        now = time.time() if now is None else now
        for p in top_mem:
            cid = container_of(p["pid"])
            if not cid:
                continue
            cur = container_memory(cid)["current"]
            if cur is not None:
                hist = [h for h in self.history.get(cid, []) if now - h[0] <= GROW_WINDOW] + [(now, cur)]
                self.history[cid] = hist
        for cid in [c for c, h in self.history.items() if now - h[-1][0] > GROW_WINDOW]:
            self.history.pop(cid)

    def container_skip(self, cid: str, now: float | None = None) -> str | None:
        """Why not to restart this container now, or None (it grows, or it has no cap and no history)."""
        now = time.time() if now is None else now
        if cid in self.restarting:
            return "a restart is in progress"
        mem = container_memory(cid)
        hist = [v for t, v in self.history.get(cid, []) if now - t <= GROW_WINDOW]
        cur = mem["current"] if mem["current"] is not None else (hist[-1] if hist else None)
        grew = cur - min(hist) if (hist and cur is not None) else None
        own = (f"; its own memory pressure full {mem['psi_full']:.0f}%, hit its cap {mem['max_events']} times, "
               f"{mem['oom']} OOM kills" if mem["psi_full"] is not None else "")
        if mem["max"] is not None and (grew is None or grew < GROW_MIB):
            return (f"capped container (MemoryMax {mem['max']} MiB, uses {cur} MiB) is flat "
                    f"(grew {grew if grew is not None else '?'} MiB in {GROW_WINDOW / 60:.0f} min){own}: "
                    "reclaim at its own cap is not a runaway")
        if mem["max"] is None and grew is not None and len(hist) >= 2 and grew < GROW_MIB:
            return f"container is flat (grew {grew} MiB in {GROW_WINDOW / 60:.0f} min){own}"
        return None

    def _skip(self, p: dict) -> str | None:
        cid = container_of(p["pid"])
        if not cid or _uid(p["pid"]) == os.getuid():
            return None
        why = self.container_skip(cid)
        if why:
            p.setdefault("skipped", why)
        return why

    # ----- large agent scripts outside heavy (#2834, harness/rogue.py)
    def _find_scripts(self, view: dict, extra: set[int], now: float) -> list:
        """The candidates, biggest first; none if it is off, or if the holders of heavy slots are not known."""
        if not config.HEALTH_SCRIPT_FIRST or view.get("pids") is None:
            return []
        from . import rogue
        self.scripts_tried = {k: t for k, t in self.scripts_tried.items() if now - t < RESTOP_S}
        try:
            return [s for s in rogue.find(config.HEALTH_SCRIPT_GIB * 1024, view, extra)
                    if not s.skip and s.key not in self.scripts_tried]
        except Exception:
            log.exception("health: could not search for large scripts")
            return []

    def _tell(self, script, stopped: bool) -> None:
        """Send the message in a thread (the worklog can be slow, or the bot restarts): 3 tries."""
        def run() -> None:
            from . import rogue
            for delay in (0, 20, 60):
                self.sleep(delay)
                if rogue.tell(script, stopped):
                    return
        self.scripts_told.add(script.key)
        threading.Thread(target=run, daemon=True, name="script-owner").start()

    def warn_scripts(self, extra_protected: set[int] = frozenset(), now: float | None = None) -> None:
        """Called at each sample with the RAM at warn or worse: one message per large script to its agent."""
        now = time.time() if now is None else now
        if not config.HEALTH_SCRIPT_FIRST or now - self.scripts_checked < WARN_SCRIPTS_S:
            return
        self.scripts_checked = now
        for s in self._find_scripts(self.view(), extra_protected, now):
            if s.key not in self.scripts_told:
                self._tell(s, False)

    def _kill_scripts(self, now: float) -> str | None:
        """SIGKILL for what is left of a script KILL_AFTER seconds after its SIGTERM."""
        from . import rogue
        due = []
        for pid, (p, sent) in list(self.scripts.items()):
            if not rogue.same(p) or now - sent >= RESTOP_S:  # it ended, or the critical time is long over
                self.scripts.pop(pid)
            elif now - sent >= KILL_AFTER:
                self.scripts.pop(pid)
                due.append(p)
        if not due:
            return None
        lines = [self._record("kill", p.pid, "", 0, rogue.send(p, signal.SIGKILL)) for p in due]
        return "; ".join(lines)

    def _stop_scripts(self, scripts: list, need: int, now: float) -> str | None:
        """SIGTERM to the biggest scripts until they free enough. None if none could be stopped."""
        from . import rogue
        lines, freed = [], 0
        for s in scripts:
            if lines and freed >= need:
                break
            self.scripts_tried[s.key] = now
            results = {p.pid: rogue.send(p, signal.SIGTERM) for p in s.tree}
            self.scripts.update({p.pid: (p, now) for p in s.tree if results[p.pid] == "ok"})
            result = results[s.root.pid]
            if result in ("ok", "gone"):
                freed += s.size_mib
            line = self._record("stop script", s.root.pid, rogue.shown(s.root.cmd), s.size_mib, result, owner=f"agent {s.label}",
                                processes=len(s.tree), why=f"a large agent script outside heavy goes before a heavy job; {need} MiB needed")
            if result in ("ok", "gone"):
                lines.append(line)
            if result == "ok":
                self._tell(s, True)
        if lines:
            self.last_action = now
        return "; ".join(lines) or None

    def drain(self) -> list[str]:
        """The lines the restart threads wrote since the last call."""
        with self.lock:
            out, self.notes = self.notes, []
        return out

    def act(self, top_mem: list[dict], extra_protected: set[int] = frozenset(), cause: str = "memory") -> str | None:
        """Called at each critical sample. Returns a line about what was done, or None."""
        now = time.time()
        if cause == "io":  # a disk stall: stopping or restarting a process does not free the disk
            if self.io_noted:
                return None
            self.io_noted = True
            line = "no memory action: the cause is a disk stall (IO pressure high, RAM available)"
            log.warning("health: %s", line)
            if self.append_event:
                self.append_event("health_action", action="none", result=line, cause="io")
            return line
        self.io_noted = False
        for pid, sent in list(self.pending.items()):  # escalate: still there after KILL_AFTER
            if not Path(f"/proc/{pid}").exists():
                self.pending.pop(pid)
            elif now - sent >= KILL_AFTER:
                self.pending.pop(pid)
                return self._record("kill", pid, "", 0, self._signal(pid, signal.SIGKILL))
        if self.scripts and (line := self._kill_scripts(now)):
            return line
        need = self.need()
        if need == 0:  # #2396: RAM available is at or above the warn level; a stop frees nothing that is short
            if self.mem_ok_noted:
                return None
            self.mem_ok_noted = True
            line = (f"no memory action: RAM available is at or above {config.HEALTH_WARN_PCT:g}% "
                    "(0 MiB needed); the stall has another cause")
            log.warning("health: %s", line)
            if self.append_event:
                self.append_event("health_action", action="none", result=line, cause="ram_ok")
            return line
        self.mem_ok_noted = False
        if self.pending or self.scripts or now - self.last_action < KILL_AFTER:
            return None
        top = [dict(p) for p in top_mem]
        try:
            view = self.view()
        except Exception:
            log.exception("health: could not read the heavy jobs and holds")
            view = {"jobs": [], "holds": [], "labels": {}}
        if view["jobs"] or view["holds"]:
            for p in top:
                link(p, view)
        self.stopped = {u: t for u, t in self.stopped.items() if now - t < RESTOP_S}
        units = {j["unit"]: j for j in view["jobs"]}
        nonprod = [j for j in view["jobs"] if j["prio"] != "prod" and j["size_mib"] >= MIN_TARGET_MIB
                   and j["unit"] not in self.stopped]
        if need is None:  # /proc/meminfo unreadable: act as before #2396 (take the biggest non-prod job)
            need = 0
        if (scripts := self._find_scripts(view, extra_protected, now)) and (line := self._stop_scripts(scripts, need, now)):
            return line
        batch, freed = [], 0
        for j in nonprod:  # biggest first, until they free enough
            batch.append(j)
            freed += j["size_mib"]
            if freed >= need:
                break
        own = [p for p in top if not p.get("hold") and p.get("unit") not in units]
        prod = [p for p in top if not p.get("hold") and p.get("unit") in units and units[p["unit"]]["prio"] == "prod"]
        held = [p for p in top if p.get("hold")]
        other = pick_target(own, extra_protected, self._skip)
        spared = "".join(f"; spares {p.get('owner') or 'pid ' + str(p['pid'])} ({p.get('rss_mib', 0) + p.get('swap_mib', 0)} MiB) "
                         f"in {_hold_text(p['hold'])}" for p in held[:1])
        if batch and (freed >= need or other is None or other["size_mib"] <= freed):
            self.last_action = now
            why = (f"non-prod heavy jobs first, biggest first: they free {freed} MiB of {need} MiB needed" + spared)
            return self._stop_jobs(batch, freed, why, now)
        target, why = other, "the biggest process that is safe to stop"
        if target is not None and batch:
            why += f" (the non-prod heavy jobs free only {freed} of {need} MiB needed)"
        if target is None:
            target = pick_target(prod, extra_protected, self._skip)
            why = "a prod heavy job: no non-prod heavy job or other process is safe to stop"
        if target is None:
            target = pick_target(held, extra_protected, self._skip)
            if target is not None:
                why = f"last choice: in {_hold_text(target['hold'])}; nothing else is safe to stop"
        if target is None:
            skipped = [f"pid {p['pid']} [{p.get('owner', '?')}]: {p['skipped']}" for p in top if p.get("skipped")]
            if skipped and now - self.skip_noted >= 300:
                self.skip_noted = now
                line = "no target: " + "; ".join(skipped)
                log.warning("health: %s", line)
                if self.append_event:
                    self.append_event("health_action", action="none", result=line[:500])
                return line
            return None
        if target.get("hold_note"):
            why += f"; {target['hold_note']}"
        self.last_action = now
        pid, cmd, size = target["pid"], target.get("cmd", ""), target["size_mib"]
        if _uid(pid) == os.getuid():
            if ns_init_without_term(pid):  # SIGTERM does nothing to it: SIGKILL at once, no follow-up needed
                result = (self._signal(pid, signal.SIGKILL) + " (SIGKILL at once: it is PID 1 in its PID namespace "
                          "and has no SIGTERM handler, so it ignores SIGTERM)")
                return self._record("stop", pid, cmd, size, result, why=why)
            result = self._signal(pid, signal.SIGTERM)
            if result == "ok":
                self.pending[pid] = now
            return self._record("stop", pid, cmd, size, result, why=why)
        cid = container_of(pid)
        if cid and shutil.which("docker"):
            m = re.match(r"container (\S+)", target.get("owner") or "")
            name = m.group(1) if m else cid[:12]
            self.restarting.add(cid)
            threading.Thread(target=self.restart_container, args=(cid, name), daemon=True,
                             name=f"restart-{name}").start()
            return self._record("restart container", pid, cmd, size, "started; verified in the background",
                                why=why, container=cid[:12], name=name)
        return self._record("none", pid, cmd, size, "not ours to stop (another user); earlyoom or the kernel must",
                            why=why)

    def _stop_jobs(self, batch: list[dict], freed: int, why: str, now: float) -> str:
        """Stop non-prod heavy jobs as `heavy stop` does, in a thread (systemctl and docker can stall)."""
        for j in batch:
            self.stopped[j["unit"]] = now
        names = ", ".join(f"{j['unit']} ({j['size_mib']} MiB, {j['prio']}, {j['who']}: {j['name'][:40]})" for j in batch)
        line = f"heavy stop {names}: started; result in the background (why: {why})"
        log.warning("health: %s", line)
        if self.append_event:
            self.append_event("health_action", action="heavy stop", units=[j["unit"] for j in batch], size_mib=freed,
                              result="started", why=why)
        threading.Thread(target=self.stop_jobs, args=(batch, why), daemon=True, name="heavy-stop").start()
        return line

    def stop_jobs(self, batch: list[dict], why: str) -> None:
        from . import heavy
        for j in batch:
            try:
                done = heavy.stop_job(j["job"], "health monitor", f"memory critical: {why}"[:300])
            except Exception as e:  # noqa: BLE001
                log.exception("health: heavy stop of %s failed", j["unit"])
                done = f"failed: {e}"
            line = f"heavy stop {j['unit']}: {done}"
            log.warning("health: %s", line)
            with self.lock:
                self.notes.append(line)
            if self.append_event:
                self.append_event("heavy_stop", unit=j["unit"], prio=j["prio"], who=j["who"], result=done)

    def _wait_running(self, cid: str, seconds: float) -> str:
        """Poll the state until it is running or seconds pass; the last state."""
        end = time.monotonic() + seconds
        while True:
            state = docker_state(cid)
            if state == "running" or time.monotonic() >= end:
                return state
            self.sleep(3)

    def restart_container(self, cid: str, name: str) -> bool:
        """docker restart, then make sure it runs: verify, docker start with retries, else a loud alert.

        Runs in a thread (docker can stall for minutes when the disk is saturated). True if it runs."""
        try:
            restart = _docker("restart", "-t", "10", cid[:12], timeout=RESTART_TIMEOUT)
            state = self._wait_running(cid, VERIFY_S)
            tries, last = 0, restart
            for delay in START_DELAYS:
                if state == "running":
                    break
                self.sleep(delay)
                state = docker_state(cid)
                if state == "running":
                    break
                tries += 1
                last = _docker("start", cid[:12], timeout=RESTART_TIMEOUT)
                state = self._wait_running(cid, START_VERIFY_S)
            ok = state == "running"
            line = (f"container {name}: restart {restart}; " + (f"running after {tries} docker start" if tries else "running")
                    if ok else f"container {name} is NOT running ({state}) after the restart ({restart}) and "
                    f"{tries} docker start tries (last: {last})")
            log.warning("health: %s", line)
            with self.lock:
                self.notes.append(line)
            if self.append_event:
                self.append_event("container_restart" if ok else "container_down", container=cid[:12], name=name,
                                  restart=restart, starts=tries, state=state, result=last if tries else restart)
            if not ok:
                self.alert(f"🛑 **container `{name}` is stopped**: the health monitor restarted it for memory, and "
                           f"it does not run ({state}). `docker start` failed {tries} times (last: {last[:200]}). "
                           f"Start it now: `docker start {name}`")
            return ok
        except Exception:
            log.exception("health: restart of container %s failed", name)
            self.alert(f"🛑 **container `{name}` may be stopped**: the health monitor's restart failed with an error. "
                       f"Check it: `docker ps -a --filter name={name}`; start it: `docker start {name}`")
            return False
        finally:
            self.restarting.discard(cid)

    @staticmethod
    def _signal(pid: int, sig: int) -> str:
        try:
            os.kill(pid, sig)
            return "ok"
        except OSError as e:
            return str(e)

    def _record(self, action: str, pid: int, cmd: str, size: int, result: str, **extra) -> str:
        line = (f"{action} pid {pid} ({size} MiB) {cmd[:120]}: {result}" if action != "kill"
                else f"kill pid {pid} (still there {KILL_AFTER:.0f}s after the stop request): {result}")
        if extra.get("why"):
            line += f" (why: {extra['why']})"
        log.warning("health: %s", line)
        if self.append_event:
            self.append_event("health_action", action=action, pid=pid, size_mib=size, cmd=cmd[:200],
                              result=result, **extra)
        return line
