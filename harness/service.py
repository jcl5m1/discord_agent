"""Keep the systemd user units for the harness in sync with this checkout.

The unit files are rendered from the templates below (repo path, venv python and
PATH filled in for this machine) and rewritten only when the installed copy
differs, followed by `systemctl --user daemon-reload`. The bot runs this on
startup and /update runs it from the freshly pulled code before restarting, so
a `git pull` is all a machine needs to pick up unit changes.

Only acts when the harness itself runs as the user unit `discord-agent.service`;
a harness started any other way (run.sh in a terminal, a differently named or
system-level unit) is left alone.

    python -m harness.service    # sync now and print what changed
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import config

UNIT_DIR = Path.home() / ".config" / "systemd" / "user"
BOT_UNIT = "discord-agent.service"
WATCHDOG_UNIT = "discord-agent-watchdog.service"
UPTIME_UNIT = "discord-agent-uptime.service"
# The worklog dashboard server; the name of the hand-written unit it replaces, so that one is updated in place.
DASHBOARD_UNIT = "worklog-dashboard-preview.service"
# The /tmp cleaner (harness/tmpcare.py, #1024): a oneshot service and its timer. Only the timer is enabled.
TMPCARE_UNIT = "discord-agent-tmpcare.service"
TMPCARE_TIMER = "discord-agent-tmpcare.timer"
# The GPU scheduler health check (harness/heavy_gpu.py check, #1906): a oneshot service each minute and its timer.
GPU_CHECK_UNIT = "heavy-gpu-check.service"
GPU_CHECK_TIMER = "heavy-gpu-check.timer"
_ONESHOTS = (TMPCARE_UNIT, GPU_CHECK_UNIT)  # started by their timers: not enabled
_MANAGED = "# Managed by harness/service.py"
# systemd's default PATH; the user bin dirs from config are put in front of it.
_SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin"

_TEMPLATES = {
    BOT_UNIT: """\
# Managed by harness/service.py — local edits are overwritten on the next sync.
[Unit]
Description=Discord agent harness (bot)
After=network-online.target
Wants=network-online.target
# Bring the watchdog up (and down) with the bot.
Wants={watchdog_unit}

[Service]
Type=simple
WorkingDirectory={repo}
# claude, muse and kimi live in user bin dirs that systemd's default PATH omits.
Environment=PATH={path}
ExecStart={python} -m harness.bot
Restart=on-failure
RestartSec=5
# Agents run builds and tools inside this unit when agent scopes are off. When the kernel kills one of them for lack
# of memory, only that process dies; the default (stop) would stop the harness and every agent session with it.
OOMPolicy=continue
# Agent sessions run in their own scopes (agent-*.scope, AGENT_SCOPES, #1069). Stop them with the bot, also on a
# restart or a crash, as when they ran in this unit's cgroup. PartOf= on a scope does not cover a restart.
ExecStopPost=-systemctl --user stop agent-*.scope

[Install]
WantedBy=default.target
""",
    WATCHDOG_UNIT: """\
# Managed by harness/service.py — local edits are overwritten on the next sync.
[Unit]
Description=Discord agent harness watchdog (alerts when the harness dies or a turn stalls)
# Bound to the bot: starts after it, and stops when the bot unit is stopped.
BindsTo={bot_unit}
After={bot_unit}

[Service]
Type=simple
WorkingDirectory={repo}
Environment=PATH={path}
ExecStart={python} -m harness.watchdog
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
""",
    UPTIME_UNIT: """\
# Managed by harness/service.py — local edits are overwritten on the next sync.
[Unit]
Description=Discord agent harness uptime log (internet + system up/down events)
# Deliberately not bound to the bot: it must keep logging while the harness is down.

[Service]
Type=simple
WorkingDirectory={repo}
Environment=PATH={path}
ExecStart={python} -m harness.uptime
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
""",
    TMPCARE_UNIT: """\
# Managed by harness/service.py — local edits are overwritten on the next sync.
[Unit]
Description=Discord agent harness: remove unused folders of done work in /tmp (a RAM disk)

[Service]
Type=oneshot
WorkingDirectory={repo}
Environment=PATH={path}
ExecStart={python} -m harness.tmpcare clean
Nice=10
IOSchedulingClass=idle
""",
    TMPCARE_TIMER: """\
# Managed by harness/service.py — local edits are overwritten on the next sync.
[Unit]
Description=Discord agent harness: /tmp care every 15 min

[Timer]
OnBootSec=5min
OnUnitActiveSec=15min

[Install]
WantedBy=timers.target
""",
    GPU_CHECK_UNIT: """\
# Managed by harness/service.py — local edits are overwritten on the next sync.
[Unit]
Description=heavy GPU scheduler health check (#1906): GPU use and waits over 10 min; paused-job recovery

[Service]
Type=oneshot
WorkingDirectory={repo}
Environment=PATH={path}
ExecStart={python} {repo}/bin/heavy gpu-check
TimeoutStartSec=50
Nice=5
""",
    GPU_CHECK_TIMER: """\
# Managed by harness/service.py — local edits are overwritten on the next sync.
[Unit]
Description=heavy GPU scheduler health check every minute (#1906)

[Timer]
OnBootSec=2min
OnUnitActiveSec=1min
AccuracySec=5s

[Install]
WantedBy=timers.target
""",
}

# Installed only when DASHBOARD_ENABLED (render()).
_DASHBOARD_TEMPLATE = """\
# Managed by harness/service.py — local edits are overwritten on the next sync.
[Unit]
Description=Worklog dashboard (port {dashboard_port}, Tailscale Serve :{dashboard_port}; topic feed port {feed_port})
After=network-online.target
# Deliberately not bound to the bot: the dashboard reads data/worklog.db and works while the harness is down.

[Service]
Type=simple
WorkingDirectory={repo}
Environment=PATH={path}
ExecStart={python} -m harness.dashboard_server
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
"""


def pip_install_cmd() -> list[str]:
    """Command that installs requirements.txt into this venv.

    Venvs built by uv (including setup.sh's) have no pip module, so prefer uv.
    """
    uv = shutil.which("uv")
    if uv:
        return [uv, "pip", "install", "--python", sys.executable, "-q", "-r", "requirements.txt"]
    return [sys.executable, "-m", "pip", "install", "-q", "-r", "requirements.txt"]


def current_unit() -> str | None:
    """Name of the systemd user unit running this process, or None."""
    if not os.environ.get("INVOCATION_ID"):
        return None
    try:
        cgroup = Path("/proc/self/cgroup").read_text()
    except OSError:
        return None
    if "/user@" not in cgroup:  # a system-level unit; not ours to rewrite
        return None
    for part in reversed(cgroup.strip().split("/")):
        if part.endswith(".service"):
            return part
    return None


def render() -> dict[str, str]:
    path = ":".join([*config.USER_BIN_DIRS, _SYSTEM_PATH])
    # The venv's python path, not its resolved interpreter: the venv must stay active.
    python = str(config.BASE_DIR / ".venv" / "bin" / "python")
    if not os.path.exists(python):
        python = sys.executable
    templates = dict(_TEMPLATES)
    if config.DASHBOARD_ENABLED:
        templates[DASHBOARD_UNIT] = _DASHBOARD_TEMPLATE
    return {
        name: tpl.format(
            repo=config.BASE_DIR, python=python, path=path,
            bot_unit=BOT_UNIT, watchdog_unit=WATCHDOG_UNIT, dashboard_port=config.DASHBOARD_PORT,
            feed_port=config.FEED_PORT or "off",
        )
        for name, tpl in templates.items()
    }


def sync(unit: str | None = None) -> list[str]:
    """Rewrite installed units that differ from the templates; return their names.

    unit is the unit this process runs as (default: detected). Nothing happens
    unless it is the managed bot unit.
    """
    if (unit if unit is not None else current_unit()) != BOT_UNIT:
        return []
    changed = []
    UNIT_DIR.mkdir(parents=True, exist_ok=True)
    units = render()
    dashboard = UNIT_DIR / DASHBOARD_UNIT
    if DASHBOARD_UNIT not in units and dashboard.exists() and dashboard.read_text().startswith(_MANAGED):
        # DASHBOARD_ENABLED is off: stop and remove the unit installed earlier (a hand-written one stays).
        subprocess.run(["systemctl", "--user", "disable", "--now", "--quiet", DASHBOARD_UNIT], check=False)
        dashboard.unlink()
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        changed.append(f"{DASHBOARD_UNIT} (removed)")
    for name, text in units.items():
        dest = UNIT_DIR / name
        if dest.exists() and dest.read_text() == text:
            continue
        dest.write_text(text)
        changed.append(name)
    if any(name in units for name in changed):
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        # A watchdog or dashboard unit installed for the first time must also start at login.
        subprocess.run(["systemctl", "--user", "enable", "--quiet", *(u for u in units if u not in _ONESHOTS)],
                       check=False)
        # The uptime and dashboard units and the timer run independently of the bot, so (re)start them here:
        # nothing else would pick up a freshly installed or changed unit.
        for name in (UPTIME_UNIT, DASHBOARD_UNIT, TMPCARE_TIMER, GPU_CHECK_TIMER):
            if name in changed:
                subprocess.run(["systemctl", "--user", "--no-block", "restart", name], check=False)
    return changed


if __name__ == "__main__":
    # /update runs this in a child process of the bot, which shares its cgroup.
    changed = sync()
    print("updated: " + ", ".join(changed) if changed else "unchanged")


def freezer_state(unit: str = BOT_UNIT) -> str:
    """The unit's FreezerState ("running", "frozen", ...), or "" when systemctl does not answer."""
    try:
        out = subprocess.run(["systemctl", "--user", "show", unit, "-p", "FreezerState", "--value"],
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def thaw(unit: str = BOT_UNIT) -> bool:
    """Thaw a frozen unit (`systemctl --user thaw`); True if systemctl did it."""
    try:
        return subprocess.run(["systemctl", "--user", "thaw", unit], capture_output=True, text=True,
                              timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
