"""GPU watch: notice a lost GPU, tell everyone, and reboot to bring it back (part of the health checks).

The RTX 3090 here sometimes falls off the PCIe bus (NVIDIA Xid 79, "Node Reboot Required"). Only a
reboot brings it back, and while it is gone, processes that touch it hang one by one until the
machine stops answering. So, in the uptime monitor, every CHECK_EVERY seconds:

1. Ask the driver: `nvidia-smi -L`. If it can't see the GPU for CONFIRM seconds, the GPU is lost
   (a `gpu_lost` event in uptime.jsonl).
2. Post an alert in Discord and send every agent a worklog message: save your work, the machine
   reboots in GPU_REBOOT_DELAY seconds (default 5 min).
3. After the delay, check again (the GPU may be back); then reboot with `sudo -n`. At most one
   automatic reboot per GPU_REBOOT_MIN_GAP seconds (default 2 h), so a GPU that keeps failing can't
   cause a reboot loop; past that limit, or without the permission, it alerts every hour instead.
   - Dead GPU (Xid 79: "No devices were found", or nvidia-smi hangs): if sudo allows
     GPU_REBOOT_SCRIPT (default /usr/local/sbin/pf-reboot-dead-gpu) without a password
     (`sudo -n -l <script>`), run `sudo -n <script>`: the forced reboot from placeframe (#470). It
     stops docker, syncs, remounts read-only and forces the reboot, so it can't hang. Exit code 3:
     the script found the GPU, so no reboot. Without that rule, run `sudo -n /usr/bin/systemctl
     reboot` after an alert: with a dead NVIDIA GPU this plain reboot often hangs (gdm and
     nvidia-modeset hold the console; 12-04: 10 h 47 min).
   - Driver mismatch ("Failed to initialize NVML", e.g. after a driver update): the plain
     `sudo -n /usr/bin/systemctl reboot` works, so use it, without the hang alert.
   The user allows these commands without a password in /etc/sudoers.d.
4. If this process is still alive GPU_REBOOT_STUCK_AFTER seconds (default 5 min) after the reboot
   request, the shutdown probably hangs: alert again (power-cycle the machine). It does not try again.

GPU_AUTO_REBOOT=0 turns the reboot off (the alerts stay).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable

from . import config

log = logging.getLogger("gpuguard")

STATE = config.DATA_DIR / "gpu" / "guard.json"
CHECK_EVERY = 60.0
CONFIRM = 120.0  # lost this long before acting (one failed check is not enough)
ALERT_EVERY = 3600.0
WL = config.BASE_DIR / "bin" / "wl"
REBOOT_SCRIPT = os.environ.get("GPU_REBOOT_SCRIPT", "/usr/local/sbin/pf-reboot-dead-gpu")
STUCK_AFTER = float(os.environ.get("GPU_REBOOT_STUCK_AFTER", "300"))
PLAIN_REBOOT = ["/usr/bin/systemctl", "reboot"]
SCRIPT_GPU_BACK = 3  # exit code of the forced reboot script when nvidia-smi finds the GPU (no reboot)
INSTALLER = os.environ.get("GPU_REBOOT_INSTALLER",
                           "/home/jcl5m1/github/placeframe-insta360/ops/install_reboot_dead_gpu.sh")

# gpu_status() results
OK, DEAD, MISMATCH = "ok", "dead", "mismatch"


def gpu_status() -> str:
    """OK; DEAD (no GPU on the bus, or nvidia-smi hangs); MISMATCH ("Failed to initialize NVML": driver and
    library differ, a normal reboot fixes it)."""
    try:
        r = subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        return DEAD  # a lost GPU can block calls
    except OSError:
        return OK  # no nvidia-smi: nothing to watch
    if r.returncode == 0 and "GPU " in r.stdout:
        return OK
    if "Failed to initialize NVML" in (r.stdout or "") + (r.stderr or ""):
        return MISMATCH
    return DEAD


def gpu_ok() -> bool:
    """Does the driver see a GPU?"""
    return gpu_status() == OK


def _sudo_allows(cmd: list[str]) -> bool:
    try:
        return subprocess.run(["sudo", "-n", "-l", *cmd], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def forced_allowed() -> bool:
    """Is the forced reboot script installed, with a sudo rule that needs no password?"""
    return bool(REBOOT_SCRIPT) and os.path.isfile(REBOOT_SCRIPT) and _sudo_allows([REBOOT_SCRIPT])


def reboot_command(kind: str = DEAD) -> list[str]:
    """The command to run with `sudo -n`: for a dead GPU the forced script if sudo allows it, else the plain
    reboot. A driver mismatch always gets the plain reboot (it does not hang there)."""
    if kind == DEAD and forced_allowed():
        return [REBOOT_SCRIPT]
    return list(PLAIN_REBOOT)


def install_hint() -> str:
    if INSTALLER and os.path.isfile(INSTALLER):
        return f"`sudo bash {INSTALLER}` (placeframe #470)"
    return "see placeframe #470"


def plain_reboot_warning() -> str:
    return (f"⚠️ **Plain reboot** on {_host()}: the forced reboot {REBOOT_SCRIPT} is not installed "
            "(or sudo does not allow it without a password). "
            "The plain reboot can hang with a dead NVIDIA GPU (gdm/nvidia-modeset); if this machine does not "
            f"come back in 10 minutes, power-cycle it. Install the forced reboot once: {install_hint()}")


def stuck_warning(asked_at: float) -> str:
    return (f"🛑 **Reboot stuck?** Reboot requested {STUCK_AFTER / 60:.0f} min ago (<t:{int(asked_at)}:t>) and the "
            f"machine is still up: shutdown is probably hung; power-cycle {_host()}.")


def request_reboot(cmd: list[str]) -> int | None:
    """Run `sudo -n <cmd>`; log the command and its exit code (None: it did not finish)."""
    full = ["sudo", "-n", *cmd]
    try:
        rc: int | None = subprocess.run(full, capture_output=True, timeout=60).returncode
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("gpuguard: %s failed: %s", " ".join(full), e)
        rc = None
    log.warning("gpuguard: ran %s, exit code %s", " ".join(full), rc)
    return rc


def _load() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def _save(state: dict) -> None:
    try:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(state))
    except OSError:
        pass


def may_reboot(kind: str = DEAD) -> bool:
    """Is a reboot for this kind of failure allowed with `sudo -n`, without a password?"""
    return _sudo_allows(reboot_command(kind))


def _discord(text: str) -> None:
    """Post in the last active channel (as the watchdog does: REST, no gateway)."""
    try:
        from . import watchdog
        payload = json.loads(config.HEARTBEAT_PATH.read_text())
        channels = watchdog._alert_channels(payload)
        watchdog._post_all(channels[:1] or channels, text[:1900])
    except Exception:
        log.exception("gpuguard: could not post to Discord")


def _tell_agents(text: str) -> None:
    try:
        subprocess.run([str(WL), "--as", f"harness@{_host()}", "send", "all", text],
                       capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _host() -> str:
    import socket
    return socket.gethostname().split(".")[0]


def decide(lost_for: float, state: dict, now: float, allowed: bool) -> str:
    """What to do now: 'wait' (not lost long enough), 'reboot', or 'alert' (can't or mustn't reboot)."""
    if lost_for < CONFIRM:
        return "wait"
    if not config.GPU_AUTO_REBOOT or not allowed:
        return "alert"
    if now - state.get("last_reboot", 0) < config.GPU_REBOOT_MIN_GAP:
        return "alert"
    return "reboot"


async def run(stop: asyncio.Event, append_event: Callable[..., dict] | None = None) -> None:
    if not shutil.which("nvidia-smi") or not config.GPU_MONITOR:
        return
    log.info("gpuguard: watching the GPU every %ds (auto reboot %s)", CHECK_EVERY,
             "on" if config.GPU_AUTO_REBOOT else "off")
    lost_since: float | None = None
    last_alert = 0.0
    while not stop.is_set():
        status = await asyncio.to_thread(gpu_status)
        ok = status == OK
        now = time.time()
        if ok:
            if lost_since and append_event:
                append_event("gpu_back", lost_since=lost_since)
            lost_since = None
        else:
            if lost_since is None:
                lost_since = now
                log.warning("gpuguard: the driver can't see the GPU")
                if append_event:
                    append_event("gpu_lost", ts=now)
            state = _load()
            what = decide(now - lost_since, state, now, await asyncio.to_thread(may_reboot, status))
            if what == "alert" and now - last_alert > ALERT_EVERY:
                last_alert = now
                why = ("automatic reboot is off (GPU_AUTO_REBOOT=0)" if not config.GPU_AUTO_REBOOT else
                       "the last automatic reboot was less than "
                       f"{config.GPU_REBOOT_MIN_GAP / 3600:.0f} h ago" if now - state.get("last_reboot", 0)
                       < config.GPU_REBOOT_MIN_GAP else "there is no permission to reboot")
                await asyncio.to_thread(_discord, f"🛑 **GPU lost** on {_host()} since <t:{int(lost_since)}:t>: "
                                                  f"only a reboot brings it back, and {why}. Reboot the machine.")
            elif what == "reboot":
                delay = config.GPU_REBOOT_DELAY
                at = now + delay
                await asyncio.to_thread(_discord, f"🛑 **GPU lost** on {_host()} since <t:{int(lost_since)}:t>. "
                                                  f"Only a reboot brings it back: the machine reboots at <t:{int(at)}:t>. "
                                                  "Agents are told to save their work; their turns resume after it.")
                await asyncio.to_thread(_tell_agents, (
                    f"The GPU fell off the bus. This machine reboots automatically in {delay // 60:.0f} min "
                    f"(at {time.strftime('%H:%M', time.localtime(at))}). Save and commit your work now. "
                    "Cut-off turns resume by themselves; restart background jobs after it."))
                try:
                    await asyncio.wait_for(stop.wait(), delay)
                    return  # the monitor is stopping (maybe for the reboot itself)
                except asyncio.TimeoutError:
                    pass
                status = await asyncio.to_thread(gpu_status)
                if status == OK:
                    await asyncio.to_thread(_discord, "🟢 The GPU answers again: the reboot is cancelled.")
                    lost_since = None
                    continue
                _save({**state, "last_reboot": time.time()})
                if append_event:
                    append_event("auto_reboot", reason="gpu lost", lost_since=lost_since)
                log.warning("gpuguard: rebooting to bring the GPU back")
                cmd = await asyncio.to_thread(reboot_command, status)
                if status == DEAD and cmd == PLAIN_REBOOT:
                    await asyncio.to_thread(_discord, plain_reboot_warning())
                asked_at = time.time()
                rc = await asyncio.to_thread(request_reboot, cmd)
                if append_event:
                    append_event("reboot_requested", cmd=" ".join(cmd), rc=rc, kind=status)
                if cmd != PLAIN_REBOOT and rc == SCRIPT_GPU_BACK:
                    log.warning("gpuguard: the forced reboot script found the GPU (exit code 3): no reboot")
                    await asyncio.to_thread(_discord, "🟢 The forced reboot script found the GPU: no reboot.")
                    lost_since = None
                    continue
                try:
                    await asyncio.wait_for(stop.wait(), STUCK_AFTER)
                    return  # the monitor is stopping: the shutdown goes on
                except asyncio.TimeoutError:
                    pass
                log.error("gpuguard: reboot requested %.0f s ago (%s, exit code %s) and the machine is still up",
                          time.time() - asked_at, " ".join(cmd), rc)
                await asyncio.to_thread(_discord, stuck_warning(asked_at))
                if append_event:
                    append_event("reboot_stuck", cmd=" ".join(cmd), rc=rc, asked_at=asked_at)
        try:
            await asyncio.wait_for(stop.wait(), CHECK_EVERY)
        except asyncio.TimeoutError:
            pass
