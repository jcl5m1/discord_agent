"""System health: memory levels, the state file, and the last-resort action.

Memory is the cause of the hard crashes so far: programs fill the RAM and the
swap, the machine thrashes, and it freezes. Three parts work together:

- The process recorder (memmon, in the uptime monitor) samples memory every 10 s
  (every 2 s when not ok), classifies it here, and writes data/health.json.
  At `critical` it acts at once (act()): it stops the biggest process that is
  safe to stop, because an agent would be too slow then.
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
KILL_AFTER = 15.0  # seconds after SIGTERM before SIGKILL, if memory is still critical
# Never stopped by the harness: the agents, the desktop, remote access, databases, container daemons.
PROTECTED_NAMES = {
    "claude", "kimi", "muse", "node", "systemd", "sshd", "sshd-session", "dbus-daemon", "dbus-broker",
    "Xorg", "Xwayland", "gnome-shell", "gdm", "pipewire", "wireplumber", "pulseaudio", "postgres",
    "dockerd", "containerd", "containerd-shim", "containerd-shim-runc-v2", "tailscaled", "cloudflared",
    "earlyoom", "journald", "systemd-journald", "NetworkManager", "polkitd",
}
PROTECTED_CMD = re.compile(r"-m harness\.(bot|uptime|watchdog)\b|harness/(bot|uptime|watchdog)\.py")
CONTAINER = re.compile(r"docker[-/]([0-9a-f]{64})")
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


class Actor:
    """The last-resort action at `critical`: stop the biggest process that is safe to stop.

    No action while the cause is a disk stall ("io"). A container is restarted only if it grows;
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
        self.skip_noted = 0.0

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
        if self.pending or now - self.last_action < KILL_AFTER:
            return None
        top = [dict(p) for p in top_mem]
        target = pick_target(top, extra_protected, self._skip)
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
        self.last_action = now
        pid, cmd, size = target["pid"], target.get("cmd", ""), target["size_mib"]
        if _uid(pid) == os.getuid():
            result = self._signal(pid, signal.SIGTERM)
            if result == "ok":
                self.pending[pid] = now
            return self._record("stop", pid, cmd, size, result)
        cid = container_of(pid)
        if cid and shutil.which("docker"):
            m = re.match(r"container (\S+)", target.get("owner") or "")
            name = m.group(1) if m else cid[:12]
            self.restarting.add(cid)
            threading.Thread(target=self.restart_container, args=(cid, name), daemon=True,
                             name=f"restart-{name}").start()
            return self._record("restart container", pid, cmd, size, "started; verified in the background",
                                container=cid[:12], name=name)
        return self._record("none", pid, cmd, size, "not ours to stop (another user); earlyoom or the kernel must")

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
        log.warning("health: %s", line)
        if self.append_event:
            self.append_event("health_action", action=action, pid=pid, size_mib=size, cmd=cmd[:200],
                              result=result, **extra)
        return line
