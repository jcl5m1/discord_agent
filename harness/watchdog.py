"""Independent watchdog: alerts in Discord when the harness dies or a turn stalls.

Runs as a separate process (run.sh starts it alongside the bot) so it can still
report when the harness itself has crashed or wedged. The bot rewrites
data/heartbeat.json every HEARTBEAT_INTERVAL seconds; this process checks that
file every WATCHDOG_CHECK_INTERVAL seconds and posts to Discord through the
REST API with the bot token (no gateway connection needed):

- heartbeat stale (> WATCHDOG_STALE_AFTER)  → "harness is down" alert, once,
  then a "harness is back" message when heartbeats resume.
- a turn with no events for > WATCHDOG_STALL_AFTER while the harness is alive
  → "agent may be hung" warning, once per turn.

- a disk (the root disk, the harness data's disk, DISK_PATHS) rises to warn
  (90% used), critical (95%) or full (under 500 MB free) → one alert per rise,
  with the biggest folders in the home folder; "back to normal" under 85%.
  The bot can't report this itself once the disk is full.
- system health (data/health.json, from the uptime monitor) rises to `warn`
  or `critical` → one alert per rise, with the reasons and the top memory
  users, and the actions the monitor took. (The bot tells the health agent to
  act; see harness/health.py.)

- a harness unit frozen (systemd FreezerState "frozen"/"freezing", e.g. `systemctl --user freeze`, for
  example an agent that paused "big jobs" by PID and hit a process of the harness's cgroup) for
  >= WATCHDOG_FROZEN_AFTER (default 0: the first check) → thaw it (WATCHDOG_AUTO_THAW) and alert once
  (#1068). A frozen harness answers no `wl` call: the dashboard, check-ins and agents hang; a heartbeat stale while the bot
  process still exists → "alive but not processing" (event loop blocked or frozen), not "down"; the bot's
  Discord gateway down for > WATCHDOG_GATEWAY_AFTER while its heartbeat is fresh → alert (placeframe #1070).
  The unit check reads systemd, not the bot: it works while the bot is stuck.

Posts send a User-Agent: Discord's Cloudflare refuses Python's default one (403, error 1010), which made
every watchdog alert fail until 2026-12-08.

Alerts go to channels with an active turn, falling back to the channel that
last saw user activity. Long-turn "still working" updates while the harness is
healthy are posted by the bot itself (STATUS_UPDATE_INTERVAL), not here.
"""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.request

from . import config, disk, health, logfile, service

log = logging.getLogger("discord_agent.watchdog")


USER_AGENT = "DiscordBot (https://github.com/jcl5m1/discord_agent, 1.0) discord-agent-watchdog"


def _fmt_age(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 7200:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


def _post(channel_id: int, content: str) -> None:
    req = urllib.request.Request(
        f"https://discord.com/api/v10/channels/{channel_id}/messages",
        data=json.dumps({"content": content}).encode(),
        headers={
            "Authorization": f"Bot {config.BOT_TOKEN}",
            "Content-Type": "application/json",
            # Discord's Cloudflare refuses urllib's default User-Agent (HTTP 403, error code 1010).
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15):
        pass


def _post_all(channel_ids: list[int], content: str) -> None:
    for channel_id in channel_ids:
        try:
            _post(channel_id, content)
            log.info("alert posted to channel %s: %.120s", channel_id, content)
        except Exception:
            log.exception("failed to post alert to channel %s", channel_id)


def _alert_channels(payload: dict) -> list[int]:
    channels = [t["channel_id"] for t in payload.get("turns", []) if t.get("channel_id")]
    if not channels and payload.get("last_channel_id"):
        channels = [payload["last_channel_id"]]
    return channels


def _check_disks(levels: dict[str, str], channels: list[int]) -> None:
    """Alert when a disk's level rises (warn 90%, critical 95%, full), and when it is back under 85%."""
    for path in disk.paths():
        try:
            pct, free = disk.usage(path)
        except OSError:
            continue
        prev = levels.get(str(path), "ok")
        level = disk.level(pct, free, prev)
        levels[str(path)] = level
        if level == prev:
            continue
        rose = disk.LEVELS.index(level) > disk.LEVELS.index(prev)
        if rose:
            icon = {"warn": "🟠", "critical": "🔴", "full": "🛑"}[level]
            big = "".join(f"\n• {disk.fmt_bytes(size)} `{name}`" for size, name in disk.biggest_dirs(path))
            text = (f"{icon} **disk {level}**: `{path}` is {pct:.0f}% used, {disk.fmt_bytes(free)} free."
                    + (" Agents, the bot and the logs stop working when it is full." if level != "full" else
                       " It is full: agents can't save work, and the bot can't log or save its state.")
                    + (f"\nBiggest folders in the home folder:{big}" if big else "")
                    + "\nFree space now: delete or move old data, caches, builds or Docker images "
                      "(`docker system df`).")
        elif level == "ok":
            text = f"🟢 **disk back to normal**: `{path}` is {pct:.0f}% used, {disk.fmt_bytes(free)} free."
        else:
            continue  # going down from critical to warn: no message
        log.warning("disk %s: %s %.1f%% used, %d bytes free", level, path, pct, free)
        _post_all(channels, text[:1900])


def _check_health(prev: str, now: float) -> str:
    """Alert once when system health rises to warn or critical, or its cause changes (a disk stall is
    "<level>:io"); returns the level now."""
    state = health.read_state()
    if not state or now - state.get("ts", 0) > 300:
        return prev  # the uptime monitor isn't writing it
    level = state.get("level", "ok")
    io = level != "ok" and state.get("cause") == "io"
    key = f"{level}:io" if io else level
    up = health.LEVELS.index(level) - health.LEVELS.index(prev.split(":")[0])
    if up > 0 or (level != "ok" and up == 0 and key != prev):  # rose, or the cause changed (disk / memory)
        acts = "".join(f"\n• {a['text'][:150]}" for a in state.get("actions", [])[-2:]
                       if now - a["ts"] < 600)
        icon = "🔴" if level == "critical" else "🟠"
        if io:
            from . import iomon
            users = "".join(f"\n• {line}" for line in iomon.fmt_users(state.get("top_io", []), 3, 60))
            kern = iomon.fmt_kernel(state.get("kernel_io", {}), state.get("disks", []))
            what = (f"Disks: {iomon.fmt_disks(state.get('disks', [])) or '?'}. {kern + ' ' if kern else ''}"
                    f"Top IO users:{users or ' ?'}"
                    "\nNo memory action (no stop, no restart) while the disk is the cause.")
        else:
            what = "Top memory: " + ", ".join(
                f"{(p['rss_mib'] + p['swap_mib']) / 1024:.1f} GB `{p['cmd'][:50]}` ({p.get('owner', '?')})"
                for p in state.get("top_mem", [])[:3]) + "."
        text = (f"{icon} **system health {level}{' (disk stall)' if io else ''}**: "
                f"{'; '.join(state.get('reasons', []))}. " + what + (f"\nActions taken:{acts}" if acts else "")
                + "\nThe health agent is told to take preventive measures.")
        try:
            payload = json.loads(config.HEARTBEAT_PATH.read_text())
            channels = [payload["last_channel_id"]] if payload.get("last_channel_id") else []
        except (OSError, ValueError):
            channels = []
        _post_all(channels, text[:1900])
        log.warning("health %s: %s", key, state.get("reasons"))
    return key


def _units() -> list[str]:
    """The harness units the watchdog checks (not itself: a frozen watchdog can't check)."""
    return [service.BOT_UNIT, service.UPTIME_UNIT, service.DASHBOARD_UNIT]


# One source for the systemctl calls (service.py); names here so tests can patch them.
freezer_state = service.freezer_state
thaw = service.thaw


def check_frozen(frozen_since: dict[str, float], alerted: set[str], channels: list[int], now: float) -> None:
    """Alert once when a harness unit is frozen (after WATCHDOG_FROZEN_AFTER; default 0: at the first
    check), and thaw it (WATCHDOG_AUTO_THAW); say when it runs again (#1068, placeframe #1070)."""
    for unit in _units():
        state = freezer_state(unit)
        if state not in ("frozen", "freezing"):
            frozen_since.pop(unit, None)
            if unit in alerted and state:  # "": systemctl did not answer
                alerted.discard(unit)
                log.info("unit %s runs again (FreezerState %s)", unit, state)
                _post_all(channels, f"🟢 **`{unit}` runs again** (no longer frozen).")
            continue
        since = frozen_since.setdefault(unit, now)
        if now - since < config.WATCHDOG_FROZEN_AFTER or unit in alerted:
            continue
        log.error("unit %s is %s for %.0fs", unit, state, now - since)
        text = (f"🧊 **`{unit}` is frozen** (FreezerState {state}"
                + (f", for {_fmt_age(now - since)}" if now - since >= 1 else "") + "): "
                "its processes do not run" + (" (the bot and every agent session)" if unit == _units()[0] else "")
                + ". Someone ran `systemctl --user freeze` on it (or on the unit of a job in its cgroup)."
                + (" No `wl` call, check-in or dashboard change works while it is frozen." if unit == _units()[0] else ""))
        ok = config.WATCHDOG_AUTO_THAW and thaw(unit)
        if config.WATCHDOG_AUTO_THAW:
            log.warning("thaw %s: %s", unit, "ok" if ok else "failed")
            text += (" The watchdog thawed it." if ok else
                     f" Thaw failed: run `systemctl --user thaw {unit}`.")
        else:
            text += f" Thaw it: `systemctl --user thaw {unit}`."
        if ok:
            frozen_since.pop(unit, None)  # one alert per freeze; a new freeze alerts again
        else:
            alerted.add(unit)  # alert once; "runs again" when someone thaws it
        text += (" To pause big jobs, use `heavy stop <job>|--class C|--all-nonprod`; never freeze or stop "
                 "a unit found by a pid lookup.")
        _post_all(channels, text)


def _pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except (TypeError, ValueError, ProcessLookupError):
        return False
    except PermissionError:
        return True
    return True


def stale_alert(payload: dict, age: float, disk_full: bool) -> str:
    """The text for a stale heartbeat: down (no process) or alive but not processing (frozen or stuck)."""
    pid = payload.get("pid")
    if _pid_alive(pid):
        state = freezer_state(_units()[0])
        why = (f"its unit is {state} (`systemctl --user thaw {_units()[0]}`)" if state in ("frozen", "freezing")
               else "its event loop is blocked or the process is stopped")
        text = (f"🔴 **harness alive but not processing** — process {pid} runs, but no heartbeat for "
                f"{_fmt_age(age)}: {why}. Messages and turns wait until it recovers; "
                "if it does not, restart it (`systemctl --user restart discord-agent.service` from a shell).")
    else:
        text = (f"🔴 **harness appears down** — no heartbeat for {_fmt_age(age)} "
                f"(pid {pid}). Any turn in progress is stuck; "
                "restart with `./run.sh`. Sessions are kept and will resume.")
    if disk_full:
        text += "\n🛑 A disk is full: that is the likely cause. Free space first."
    return text


def check_gateway(payload: dict, alerted: bool, now: float) -> bool:
    """Alert once when the bot is alive (fresh heartbeat) but its Discord gateway has been down for
    WATCHDOG_GATEWAY_AFTER; say when it is back. Returns whether the alert stands."""
    ok_at = payload.get("gateway_ok_at")
    if ok_at is None:
        return alerted  # a bot without the field (older version)
    down = now - ok_at
    if not payload.get("gateway_ok") and down > config.WATCHDOG_GATEWAY_AFTER:
        if not alerted:
            log.error("discord gateway down for %.0fs while the bot is alive", down)
            _post_all(_alert_channels(payload),
                      f"🟠 **harness alive but not connected to Discord** for {_fmt_age(down)}: "
                      "the bot runs, but it gets no messages. It reconnects by itself; if it does not, "
                      "restart it.")
        return True
    if alerted and payload.get("gateway_ok"):
        log.info("discord gateway back")
        _post_all(_alert_channels(payload), "🟢 **harness connected to Discord again**.")
        return False
    return alerted


def main() -> None:
    logfile.setup("watchdog")  # here, not at import: tests import this module
    if not config.BOT_TOKEN:
        raise SystemExit("DISCORD_BOT_TOKEN is not set — copy .env.example to .env and fill it in")
    log.info(
        "watchdog started: check every %ds, harness down after %ds stale, "
        "turn stalled after %ds silent",
        config.WATCHDOG_CHECK_INTERVAL, config.WATCHDOG_STALE_AFTER,
        config.WATCHDOG_STALL_AFTER,
    )
    harness_down = False
    seen_heartbeat = False
    health_level = "ok"
    disk_levels: dict[str, str] = {}
    last_channels: list[int] = []
    stall_warned: set[int] = set()
    frozen_since: dict[str, float] = {}
    frozen_alerted: set[str] = set()
    gateway_alerted = False
    while True:
        time.sleep(config.WATCHDOG_CHECK_INTERVAL)
        now = time.time()
        health_level = _check_health(health_level, now)
        try:
            last_channels = _alert_channels(json.loads(config.HEARTBEAT_PATH.read_text())) or last_channels
        except (OSError, ValueError):
            pass
        try:
            check_frozen(frozen_since, frozen_alerted, last_channels, now)
        except Exception:
            log.exception("freezer check failed")
        _check_disks(disk_levels, last_channels)
        try:
            payload = json.loads(config.HEARTBEAT_PATH.read_text())
            age = now - payload["ts"]
            seen_heartbeat = True
        except FileNotFoundError:
            # Harness has never written a heartbeat (not started yet, or the
            # file was removed). Only meaningful once we've seen one before.
            if seen_heartbeat:
                log.error("heartbeat file %s disappeared", config.HEARTBEAT_PATH)
            continue
        except Exception:
            log.exception("could not read heartbeat file")
            continue

        if age > config.WATCHDOG_STALE_AFTER:
            if not harness_down:
                harness_down = True
                log.error("harness heartbeat stale for %.0fs — treating as down", age)
                _post_all(_alert_channels(payload),
                          stale_alert(payload, age, "full" in disk_levels.values()))
            continue

        if harness_down:
            harness_down = False
            log.info("harness heartbeat resumed")
            _post_all(
                _alert_channels(payload),
                "🟢 **harness is back** — heartbeats resumed. "
                "Send a message in a channel to resume its session.",
            )

        gateway_alerted = check_gateway(payload, gateway_alerted, now)
        stall_warned = {
            cid for cid in stall_warned
            if any(t.get("channel_id") == cid for t in payload.get("turns", []))
        }
        for turn in payload.get("turns", []):
            channel_id = turn.get("channel_id")
            silent = now - turn.get("last_event_at", payload["ts"])
            if silent > config.WATCHDOG_STALL_AFTER and channel_id not in stall_warned:
                stall_warned.add(channel_id)
                log.error(
                    "turn in channel %s (%s) silent for %.0fs",
                    channel_id, turn.get("instance"), silent,
                )
                _post_all(
                    [channel_id],
                    f"⚠️ **{turn.get('instance')}** may be hung — no agent output for "
                    f"{_fmt_age(silent)} (turn running "
                    f"{_fmt_age(now - turn.get('started_at', payload['ts']))}, "
                    f"{turn.get('tools', 0)} tool calls, model `{turn.get('model')}`). "
                    "The harness is alive; the agent subprocess is not producing output.",
                )


if __name__ == "__main__":
    main()
