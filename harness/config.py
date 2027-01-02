"""Load configuration from .env and expose typed settings."""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"

# Secrets of the harness that agent sessions do not need (#2761). They are removed from this process's environment
# after they are read here, so no child process gets them: agent CLIs, their helper calls, `heavy` jobs, tmux.
# providers.base.spawn_agent removes them again. A harness program reads .env itself, so it still has the values.
# WORKLOG_TOKEN is not in the list: `wl` needs it.
AGENT_ENV_DROP: tuple[str, ...] = ("DISCORD_BOT_TOKEN",)
# The values that came from the real environment and not from .env: a re-exec of the bot must get them again.
DROPPED_REAL_ENV: dict[str, str] = {k: os.environ[k] for k in AGENT_ENV_DROP if k in os.environ}


def _load_dotenv() -> None:
    """Minimal .env loader (key=value lines); real environment wins.

    HARNESS_NO_DOTENV=1 skips it: the tests set it (tests/__init__.py), so they use the code
    defaults and not the settings of the live host (#1274)."""
    env_file = BASE_DIR / ".env"
    if os.environ.get("HARNESS_NO_DOTENV") or not env_file.exists():
        return
    if os.name != "nt":  # .env holds the bot token: only its owner may read it (#2761)
        try:
            if env_file.stat().st_mode & 0o077:
                env_file.chmod(0o600)
        except OSError:
            pass
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


_load_dotenv()

# User-level bin dirs the agent CLIs install into (claude, muse: ~/.local/bin;
# kimi: ~/.kimi-code/bin). systemd's default PATH has none of them, so they are
# prepended here for this process and its agents, and baked into the unit files.
USER_BIN_DIRS: list[str] = [
    d for d in (
        os.path.expanduser(p)
        for p in (
            "~/.local/bin", "~/.kimi-code/bin", "~/.npm-global/bin", "~/.cargo/bin", "~/bin",
            "/usr/local/cuda/bin",  # nvcc etc. for agents doing GPU work
        )
    )
    if os.path.isdir(d)
]
os.environ["PATH"] = os.pathsep.join(
    [*USER_BIN_DIRS, *(p for p in os.environ.get("PATH", "").split(os.pathsep)
                       if p and p not in USER_BIN_DIRS)]
)

LOG_LEVEL: str = os.environ.get("LOG_LEVEL", "INFO").upper()

BOT_TOKEN: str = os.environ.get("DISCORD_BOT_TOKEN", "")
for _var in AGENT_ENV_DROP:
    os.environ.pop(_var, None)
GUILD_ID: int = int(os.environ.get("DISCORD_GUILD_ID", "0"))
CATEGORY_ID: int = int(os.environ.get("DISCORD_CATEGORY_ID", "0"))

# Channels (names or IDs) where any bot sharing this server may take commands;
# elsewhere this bot only takes them in its own category and instance channels.
SHARED_CHANNELS: set[str] = {
    c.strip() for c in os.environ.get("DISCORD_SHARED_CHANNELS", "general").split(",") if c.strip()
}

DEFAULT_PROVIDER: str = os.environ.get("DEFAULT_PROVIDER", "claude")
DEFAULT_WORKDIR: str = os.path.expanduser(os.environ.get("DEFAULT_WORKDIR", str(Path.home())))
AUTO_FALLBACK: bool = os.environ.get("AUTO_FALLBACK", "true").lower() not in {"0", "false", "no"}
SECONDARY_PROVIDER: str = os.environ.get("SECONDARY_PROVIDER", "kimi")
SECONDARY_MODEL: str | None = os.environ.get("SECONDARY_MODEL") or None
# Before a provider at its usage limit or signed out falls back, Discord offers a subscription sign-in
# (/login) and the turn waits this many seconds for it (#1779). 0 = fall back at once.
LOGIN_BEFORE_FALLBACK_S: float = float(os.environ.get("LOGIN_BEFORE_FALLBACK_S", "600"))
MAX_CONCURRENT_TURNS: int = int(os.environ.get("MAX_CONCURRENT_TURNS", "4"))
# Messages sent while a turn runs go straight into it for agents that support
# that (Claude Code reads them at its next step); false = they wait their turn.
STEER_RUNNING_TURNS: bool = os.environ.get("STEER_RUNNING_TURNS", "true").lower() not in {"0", "false", "no"}
# Seconds a message sent into a running turn is held before the agent gets it,
# so a quick edit or delete in Discord changes or removes it first.
STEER_HOLD: float = float(os.environ.get("STEER_HOLD", "10"))
# Seconds a person's message may stay unread in a running turn. After that, an idle agent's process is ended, so
# that the message gets a turn of its own (#2955); a working agent only gets a log line. 0 disables it.
STEER_UNREAD_MAX: float = float(os.environ.get("STEER_UNREAD_MAX", "300"))
# Seconds a message to an idle agent waits before its turn starts, so deleting it
# (e.g. sent to the wrong channel) or editing it right away takes effect first.
SEND_DELAY: float = float(os.environ.get("SEND_DELAY", "5"))
# How long a graceful interrupt may take before the agent's CLI is killed.
INTERRUPT_GRACE: float = float(os.environ.get("INTERRUPT_GRACE", "15"))

# --- Liveness: in-channel progress updates + heartbeat for the watchdog ---
# While a turn runs long, post a short "still working" status this often.
STATUS_UPDATE_INTERVAL: int = int(os.environ.get("STATUS_UPDATE_INTERVAL", "1800"))
# The bot rewrites data/heartbeat.json this often; the watchdog process reads it.
HEARTBEAT_INTERVAL: int = int(os.environ.get("HEARTBEAT_INTERVAL", "30"))
HEARTBEAT_PATH: Path = DATA_DIR / "heartbeat.json"
# The bot samples each provider's quota report this often, for the dashboard's
# "Models & usage" section and its time-to-limit estimate (harness/usage.py).
# One `claude -p /usage` read 1.3 GB from the disk on 12-24 (#2112): sample at most every 30 min.
USAGE_SAMPLE_EVERY: int = int(os.environ.get("USAGE_SAMPLE_EVERY", "1800"))
# IO pressure (PSI some avg10, %) that counts as a disk stall: periodic disk-heavy work (the usage sample,
# disk care's clean, scan and offload) waits while it lasts (#2112).
IO_STALL_PSI_PCT: float = float(os.environ.get("IO_STALL_PSI_PCT", "40"))
# Watchdog: check cadence, when the harness counts as down, when a silent turn
# counts as stalled.
WATCHDOG_CHECK_INTERVAL: int = int(os.environ.get("WATCHDOG_CHECK_INTERVAL", "60"))
WATCHDOG_STALE_AFTER: int = int(os.environ.get("WATCHDOG_STALE_AFTER", "180"))
WATCHDOG_STALL_AFTER: int = int(os.environ.get("WATCHDOG_STALL_AFTER", "1800"))
# Seconds without any provider event before the turn is stopped and continued once.
# Any text, tool, session, or background event resets the deadline; 0 disables it.
AGENT_STALL_AFTER: float = float(os.environ.get("AGENT_STALL_AFTER", "1800"))
# Seconds a turn may work in the foreground (time spent only waiting for background subagents
# does not count). A longer turn is stopped and continued once with the order to start long
# waits as detached jobs (harness/coordinator.py). 0 disables it.
AGENT_TURN_MAX: float = float(os.environ.get("AGENT_TURN_MAX", str(4 * 3600)))

# Claude sessions get a PreToolUse hook that refuses Bash commands that freeze, stop or kill the
# harness's own units (harness/unitguard.py, placeframe #1069). false turns it off.
UNIT_GUARD: bool = os.environ.get("UNIT_GUARD", "true").lower() not in {"0", "false", "no"}
# Claude sessions get a PreToolUse hook that refuses Read and Bash calls that open raw (unblurred) recordings
# (harness/rawguard.py, #2746). RAW_GUARD_SCRIPT makes the check; without that file there is no hook.
RAW_GUARD: bool = os.environ.get("RAW_GUARD", "true").lower() not in {"0", "false", "no"}
RAW_GUARD_SCRIPT: str = os.path.expanduser(
    os.environ.get("RAW_GUARD_SCRIPT") or str(Path.home() / "github/placeframe-nav/ops/raw_watch.py"))
# Watchdog (#1068, placeframe #1070): a harness unit frozen this long (0: at the first check) is reported,
# and thawed when WATCHDOG_AUTO_THAW is on. The bot's Discord gateway down this long (while its
# heartbeat is fresh) is reported as "alive but not processing".
WATCHDOG_FROZEN_AFTER: int = int(os.environ.get("WATCHDOG_FROZEN_AFTER", "0"))
WATCHDOG_AUTO_THAW: bool = os.environ.get("WATCHDOG_AUTO_THAW", "true").lower() not in {"0", "false", "no"}
WATCHDOG_GATEWAY_AFTER: int = int(os.environ.get("WATCHDOG_GATEWAY_AFTER", "300"))

# *_BIN: configured CLI paths. providers.base.resolve_bin falls back to PATH at each use.
KIMI_BIN: str = os.path.expanduser(os.environ.get("KIMI_BIN", "~/.kimi-code/bin/kimi"))
KIMI_MODEL: str | None = os.environ.get("KIMI_MODEL") or None
# Kimi's config.toml; its [models.*] tables populate /model autocomplete.
KIMI_CONFIG: str = os.path.expanduser(os.environ.get("KIMI_CONFIG", "~/.kimi-code/config.toml"))

MUSE_BIN: str = os.path.expanduser(os.environ.get("MUSE_BIN", "~/.local/bin/muse"))
# Default model for new muse instances (empty = muse's own settings.json default).
MUSE_MODEL: str | None = os.environ.get("MUSE_MODEL") or None
# Passed as --reasoning-effort (empty = muse's default for the model).
MUSE_EFFORT: str | None = os.environ.get("MUSE_EFFORT") or None

# Non-raw AI providers as their own OS user (#1431, harness/nonraw.py). NONRAW_USER empty (default) = off.
# Set (e.g. pfnonraw, made by tools/nonraw/setup_nonraw_user.sh): the CLIs in NONRAW_PROVIDERS run only as
# that user, through NONRAW_LAUNCHER with sudo; when that is not possible, their turns fail (never as us).
NONRAW_USER: str = os.environ.get("NONRAW_USER", "").strip()
NONRAW_PROVIDERS: tuple[str, ...] = tuple(
    p.strip() for p in os.environ.get("NONRAW_PROVIDERS", "kimi,muse").split(",") if p.strip())
NONRAW_LAUNCHER: str = os.environ.get("NONRAW_LAUNCHER", "/usr/local/libexec/pfnonraw-launch")
# The environment values a non-raw session gets (the launcher has the same list).
NONRAW_ENV_KEYS: frozenset[str] = frozenset(
    {"HARNESS_AGENT", "AGENT_SCOPE", "WORKLOG_WORKER", "WORKLOG_URL", "WORKLOG_TOKEN"})

CLAUDE_BIN: str =os.path.expanduser(os.environ.get("CLAUDE_BIN", "claude"))
# Default model for new Claude instances (alias like "opus" or a full model ID).
CLAUDE_MODEL: str = os.environ.get("CLAUDE_MODEL") or "claude-opus-5-6"
# Claude models, best first. When the model a turn uses hits its usage limit, the turn
# continues on the next model below it in this list, and only then on the secondary provider.
# A model not in the list has no Claude fallback. Empty: no model fallback.
CLAUDE_MODEL_CHAIN: list[str] = [m.strip() for m in os.environ.get(
    "CLAUDE_MODEL_CHAIN", "claude-fable-5-2,claude-opus-5-6,claude-sonnet-5-5").split(",") if m.strip()]
# Passed as --permission-mode; bypassPermissions mirrors kimi's auto policy.
CLAUDE_PERMISSION_MODE: str = os.environ.get("CLAUDE_PERMISSION_MODE", "bypassPermissions")

# --- Agent sign-in: subscriptions, not API keys ---
# When set, these switch the agent CLIs from your subscription login to per-token
# API billing (Claude Code and muse prefer them over their own login). They are
# removed from this process, and so from every agent it starts, unless
# ALLOW_AGENT_API_KEYS=true. Sign in with /login in Discord instead.
AGENT_API_KEY_VARS: tuple[str, ...] = (
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "META_API_KEY", "MOONSHOT_API_KEY", "KIMI_API_KEY",
)
ALLOW_AGENT_API_KEYS: bool = os.environ.get("ALLOW_AGENT_API_KEYS", "").lower() in {"1", "true", "yes"}
# Names (never values) of the keys removed, so startup can say which were ignored.
IGNORED_API_KEYS: list[str] = []
if not ALLOW_AGENT_API_KEYS:
    for _var in AGENT_API_KEY_VARS:
        if os.environ.pop(_var, None) is not None:
            IGNORED_API_KEYS.append(_var)

# --- Shared worklog (all agents on the server, every machine; see worklog.py) ---
# How long a turn stays open for the agent's background tasks (subagents, background commands) after its reply
# while the agent and its tasks show no activity. Each activity starts the time again.
BACKGROUND_WAIT_MAX: float = float(os.environ.get("BACKGROUND_WAIT_MAX_HOURS", "12")) * 3600
# After a restart, give each agent whose turn (or background work) the restart cut off a resume turn.
AUTO_RESUME: bool = os.environ.get("AUTO_RESUME", "true").lower() not in {"0", "false", "no"}
WORKLOG_ENABLED: bool = os.environ.get("WORKLOG_ENABLED", "true").lower() not in {"0", "false", "no"}
# The channel every bot reads and writes the worklog through.
WORKLOG_CHANNEL: str = os.environ.get("WORKLOG_CHANNEL", "worklog")
# Local port for agents' `wl` command (outside the 8100-8999 agent server range).
WORKLOG_PORT: int = int(os.environ.get("WORKLOG_PORT", "8091"))
# A file per resource whose lease holder is asked to yield (`wl lease NAME --prio ..`): a long job on this
# machine can test for <dir>/<NAME> between steps instead of running `wl lease-check NAME`.
WORKLOG_LEASE_FLAG_DIR: Path = Path(os.path.expanduser(
    os.environ.get("WORKLOG_LEASE_FLAG_DIR", "") or str(DATA_DIR / "lease_yield")))
# Show worklog traffic in the agents' Discord channels: mail, offers, dispatches, check-in
# reminders, released claims and the coordinator's findings. Off by default: the agents get
# all of it as turn input, and the user reads the worklog dashboard. Posts that need the user
# (a work item blocked on the user, health alerts, limits, /update results) do not change.
WORKLOG_CHANNEL_ECHO: bool = os.environ.get("WORKLOG_CHANNEL_ECHO", "false").lower() not in {
    "0", "false", "no", "off", ""}
# Offer the best open, unblocked task to an agent that is idle with no claim (worklog_service._offer_work).
# Only agents with a user message or a turn in the last WORKLOG_OFFER_ACTIVE_DAYS days are offered work.
WORKLOG_OFFERS: bool = os.environ.get("WORKLOG_OFFERS", "1").lower() not in ("0", "false", "no", "off")
# Topics that mean the same project, as folder=topic pairs ("discord_agent=harness").
# WORKLOG_AREA_ALIASES (the old name) is still read.
WORKLOG_TOPIC_ALIASES: dict[str, str] = dict(
    pair.split("=", 1)
    for pair in os.environ.get("WORKLOG_TOPIC_ALIASES",
                               os.environ.get("WORKLOG_AREA_ALIASES", "discord_agent=harness")).split(",")
    if "=" in pair)
WORKLOG_OFFER_ACTIVE_DAYS: float = float(os.environ.get("WORKLOG_OFFER_ACTIVE_DAYS", "2"))
# Actively dispatch a matching open work item to an idle agent (claim it for the agent and
# start a turn on it: worklog_service._dispatch_work) instead of only offering it. Offers
# still cover what dispatch doesn't take; manual wl next/claim/pass is unchanged.
WORKLOG_DISPATCH: bool = os.environ.get("WORKLOG_DISPATCH", "1").lower() not in ("0", "false", "no", "off")
# An agent idle at least this long can get a dispatch. The assignment loop runs each minute,
# so ready work reaches an idle agent within about this time plus a minute (harness/coordinator.py).
WORKLOG_DISPATCH_AFTER: float = float(os.environ.get("WORKLOG_DISPATCH_AFTER", "60"))
# In-flight dispatched claims allowed per agent (its own and its subagents'); the agent's
# other claims do not count ...
WORKLOG_DISPATCH_MAX_PER_AGENT: int = int(os.environ.get("WORKLOG_DISPATCH_MAX_PER_AGENT", "1"))
# ... and per machine (this bot's agents). 0 = no limit (until 12-2026: 2, across every machine).
WORKLOG_DISPATCH_MAX: int = int(os.environ.get("WORKLOG_DISPATCH_MAX", "0"))
# A dispatch whose claim lapsed (the item is open again) is retried after
# WORKLOG_DISPATCH_BACKOFF * 2**(attempts-1) seconds, at most WORKLOG_DISPATCH_RETRIES times.
# Stalled claims (agent-stall fix, 12-07): a claim with no real progress (worklog.no_progress: only automatic
# heartbeats, or check-ins that only say it waits) for WORKLOG_STALL_HOURS gets one prompt to its agent and a
# note to the health agent and the work item's creator. After WORKLOG_STALL_GRACE_MIN more with no progress,
# the harness releases the claim, so another agent can take the work item. 0 turns it off.
# The harness claim clock (worklog_service._check_claims: heartbeats, the check-in reminder, the 30-min release).
# 0: off, when the worklog coordinator (harness/wlcoord, #1115, act mode) owns claim progress and release.
WORKLOG_CLAIM_CLOCK: bool = os.environ.get("WORKLOG_CLAIM_CLOCK", "1").lower() not in ("0", "false", "no", "off")
WORKLOG_STALL_HOURS: float = float(os.environ.get("WORKLOG_STALL_HOURS", "3"))
# The agent view for the worklog coordinator on another machine (#1811, worklog_service.publish_agents): posted
# only while the coordinator's lease covers this machine; at most once per WORKLOG_AGENTS_MIN_S, and at least once
# per WORKLOG_AGENTS_EVERY_S (the coordinator treats a view older than COORD_REMOTE_FRESH_MIN as offline).
WORKLOG_AGENTS_MIN_S: float = float(os.environ.get("WORKLOG_AGENTS_MIN_S", "180"))
WORKLOG_AGENTS_EVERY_S: float = float(os.environ.get("WORKLOG_AGENTS_EVERY_S", "600"))
WORKLOG_STALL_GRACE_MIN: float = float(os.environ.get("WORKLOG_STALL_GRACE_MIN", "60"))
WORKLOG_DISPATCH_RETRIES: int = int(os.environ.get("WORKLOG_DISPATCH_RETRIES", "3"))
WORKLOG_DISPATCH_BACKOFF: float = float(os.environ.get("WORKLOG_DISPATCH_BACKOFF", "1800"))

# --- Uptime log (discord-agent-uptime.service, /uptime) ---
# Seconds between internet checks; only state changes are logged.
UPTIME_INTERVAL: float = float(os.environ.get("UPTIME_INTERVAL", "10"))
# Reports as Google Docs (harness/gdoc.py, the `gdoc` command): an rclone Google
# Drive remote, the Drive folder for the Docs, the registry of report -> Doc, and
# the people each Doc is shared with (one "email [role]" per line).
GDOC_REMOTE: str = os.environ.get("GDOC_REMOTE", "gdrive")
GDOC_FOLDER: str = os.environ.get("GDOC_FOLDER", "agent-reports")
GDOC_REGISTRY: Path = Path(os.path.expanduser(os.environ.get("GDOC_REGISTRY", "") or str(DATA_DIR / "gdocs.json")))
# Every gdoc registry the worklog dashboard looks in to link a .md file to its Google
# Doc: this one, plus DASHBOARD_GDOC_REGISTRIES (paths, separated by os.pathsep).
DASHBOARD_GDOC_REGISTRIES: list[Path] = [GDOC_REGISTRY] + [
    Path(os.path.expanduser(x)) for x in os.environ.get("DASHBOARD_GDOC_REGISTRIES", "").split(os.pathsep) if x]
# Folders the dashboard may open files from (read-only): the home folder and these.
DASHBOARD_FILE_ROOTS: list[Path] = [Path.home()] + [
    Path(os.path.expanduser(x)) for x in os.environ.get("DASHBOARD_FILE_ROOTS", "/mnt/hdd12t/shared").split(os.pathsep) if x]
# Standalone dashboard server (harness/dashboard_server.py), run by the systemd user unit
# worklog-dashboard-preview.service on Linux; Tailscale Serve maps the tailnet port to it.
DASHBOARD_ENABLED: bool = os.environ.get("DASHBOARD_ENABLED", "true").lower() not in ("0", "false", "no", "off")
DASHBOARD_HOST: str = os.environ.get("DASHBOARD_HOST", "127.0.0.1")
DASHBOARD_PORT: int = int(os.environ.get("DASHBOARD_PORT", "8100"))
# The secret path part of the dashboard link; it stays the same across restarts.
DASHBOARD_TOKEN_FILE: Path = Path(os.path.expanduser(
    os.environ.get("DASHBOARD_TOKEN_FILE", "") or str(DATA_DIR / "dashboard_token")))
# Token of the earlier hand-run preview server, copied on first start so its link keeps working.
DASHBOARD_LEGACY_TOKEN_FILE: Path = DATA_DIR / "files" / "harness-2" / "worklog" / ".preview_token"
# The secret of the shared files link on the dashboard port (/f/<files token>/<channel>/<path>, #2408). It is not
# the dashboard token: a report page must not learn the dashboard token from its own URL.
DASHBOARD_FILES_TOKEN_FILE: Path = Path(os.path.expanduser(
    os.environ.get("DASHBOARD_FILES_TOKEN_FILE", "") or str(DATA_DIR / "dashboard_files_token")))
# Source gate of the shared files folders (#2890, harness/files.py): off | shadow (serve, log what "on" refuses) | on,
# and the channels it applies to (fnmatch patterns on the channel slug). data/files_gate.json wins, with no restart.
FILES_GATE: str = os.environ.get("FILES_GATE", "") or "shadow"
FILES_GATE_CHANNELS: str = os.environ.get("FILES_GATE_CHANNELS", "") or "placeframe,placeframe-*"
FILES_GATE_FILE: Path = DATA_DIR / "files_gate.json"
# Read-only topic feed (harness/feed.py) for a trusted outside computer: the dashboard server
# also listens here and serves only GET /api/feed (Bearer key from `wl feed-key add`). Port 0: off.
# It is a separate port so that it can be published without the dashboard (tailnet only: no Funnel, #1422).
FEED_HOST: str = os.environ.get("FEED_HOST", "127.0.0.1")
FEED_PORT: int = int(os.environ.get("FEED_PORT", "8092"))
# Hashes of the feed keys (never the keys).
FEED_KEYS_FILE: Path = Path(os.path.expanduser(
    os.environ.get("FEED_KEYS_FILE", "") or str(DATA_DIR / "feed_keys.json")))
GDOC_SHARE_FILE: Path = Path(os.path.expanduser(
    os.environ.get("GDOC_SHARE_FILE", "") or "~/.config/discord-agent/gdoc_share"))
GDOC_WEB_REGISTRY: Path | None = (Path(os.path.expanduser(os.environ["GDOC_WEB_REGISTRY"]))
                                  if os.environ.get("GDOC_WEB_REGISTRY") else None)
# Context guard (#576): when a Claude agent session's last model call read this many tokens of
# context or more, the harness sends the CLI /compact before the agent's next turn (0: off).
CONTEXT_COMPACT_TOKENS: int = int(os.environ.get("CONTEXT_COMPACT_TOKENS", "200000"))
# Prompt cache TTL (#577), passed to the Claude CLI as CLAUDE_CODE_PROMPT_CACHE_TTL (main session)
# and CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL (its subagents): "5m", "1h", or "" (the CLI's default:
# main 1h on a subscription within its limits, subagents 5m). A 1-hour write costs 2x the input
# price, a 5-minute write 1.25x; a read costs 0.1x. Subagents often wait 5-15 min for a test run,
# so with 5m their next call writes the whole context again.
CLAUDE_CACHE_TTL: str = os.environ.get("CLAUDE_CACHE_TTL", "")
CLAUDE_SUBAGENT_CACHE_TTL: str = os.environ.get("CLAUDE_SUBAGENT_CACHE_TTL", "1h")
# Model switch-back (#577): after the own model's limit resets, a session on a lower model of the
# chain stays there while its cache on that model is warm (last call less than CACHE_WARM_S ago)
# and its context is MODEL_SWITCH_TOKENS or more, but at most MODEL_SWITCH_MAX_S after the reset.
# A switch writes the whole context into the other model's cache.
MODEL_SWITCH_TOKENS: int = int(os.environ.get("MODEL_SWITCH_TOKENS", "50000"))
MODEL_SWITCH_MAX_S: float = float(os.environ.get("MODEL_SWITCH_MAX_S", "3600"))
CACHE_WARM_S: float = float(os.environ.get("CACHE_WARM_S", "3300"))
# Worklog mail that needs no answer (harness/mailbatch.py) waits for the agent's next turn, or a
# digest turn when the oldest waited this many minutes (0: deliver such mail at once, as before).
DIGEST_MIN: float = float(os.environ.get("DIGEST_MIN", "30"))
# Each agent CLI session runs in its own transient systemd user scope (agent-<instance>-<id>.scope), so the
# builds and scripts it starts are not in discord-agent.service's cgroup: "the unit of PID X" is never the harness
# (#1069). Off, or without systemd-run: sessions are direct children of the harness, as before.
AGENT_SCOPES: bool = os.environ.get("AGENT_SCOPES", "1").lower() not in ("0", "false", "no", "off")
# Memory recorder in the uptime monitor (harness/memmon.py): top processes by memory, each minute.
MEM_MONITOR: bool = os.environ.get("MEM_MONITOR", "1").lower() not in ("0", "false", "no", "off")
# System health (harness/health.py): memory levels, the agent told to prevent a crash, the last-resort action.
HEALTH_WARN_PCT: float = float(os.environ.get("HEALTH_WARN_PCT", "10"))  # available RAM % for `warn`
HEALTH_CRIT_PCT: float = float(os.environ.get("HEALTH_CRIT_PCT", "6"))  # available RAM % for `critical`
# Minutes between WARN turns while one capped owner is the top user and nothing else changes (health.repeat_hold).
HEALTH_WARN_REPEAT_MIN: float = float(os.environ.get("HEALTH_WARN_REPEAT_MIN", "60"))
# IO pressure (PSI some avg10, %) that makes a memory stall a disk stall, while RAM is plentiful
# (MemAvailable at 2 x HEALTH_WARN_PCT or more): then no memory action (health.cause).
HEALTH_IO_PSI_PCT: float = float(os.environ.get("HEALTH_IO_PSI_PCT", "50"))
HEALTH_ACTIONS: bool = os.environ.get("HEALTH_ACTIONS", "1").lower() not in ("0", "false", "no", "off")
# #2834: a script that an agent started outside heavy and that uses this much RAM + swap (GiB) or more (harness/rogue.py):
# its agent gets a message at warn, and at critical the monitor stops it before any heavy job. Off: the order of before.
HEALTH_SCRIPT_FIRST: bool = os.environ.get("HEALTH_SCRIPT_FIRST", "1").lower() not in ("0", "false", "no", "off")
HEALTH_SCRIPT_GIB: float = float(os.environ.get("HEALTH_SCRIPT_GIB", "2"))
HEALTH_AGENT: str = os.environ.get("HEALTH_AGENT", "")  # instance name; default: the one in the harness repo
# heavy (bin/heavy): machine-wide slots per job class, and the default memory limit of a job.
HEAVY_SLOTS: str = os.environ.get("HEAVY_SLOTS", "video-decode=1,gpu=1,ml-cpu=2,android-emulator=1,colab=1,default=3")
HEAVY_MEM: str = os.environ.get("HEAVY_MEM", "8G")
# Remote compute nodes (work items 2583, 2587): ssh host names that the onboarding tells agents about (bot._remote_nodes).
# The onboarding names a node only if REMOTE_NODES_SSH_CONFIG on this host has a Host entry for it, so only the
# host with those SSH entries (28palomas) shows them. HARNESS_REMOTE_NODES="" removes the paragraph.
REMOTE_NODES: list[str] = [n.strip() for n in os.environ.get("HARNESS_REMOTE_NODES", "msi-gp66,arcade-rtx5070,zbox,pf-mac").split(",")
                           if n.strip()]
REMOTE_NODES_SSH_CONFIG: Path = Path(os.path.expanduser(
    os.environ.get("REMOTE_NODES_SSH_CONFIG", "") or "~/.ssh/config"))
# Disk IO budget of heavy disk jobs (work item 2535, harness/heavy_io.py). heavy reads these at each check;
# data/heavy/overrides.json and the environment win over these defaults. MB/s, 1 MB = 1e6 bytes.
HEAVY_DISK_MODE: str = "on"  # on (admission and throttle) | admit (admission only) | off
HEAVY_DISK_BUDGET: str = "nvme=200,hdd=60"  # per disk: what all heavy disk jobs together may use
HEAVY_DISK_JOB_MB: str = "nvme=100,hdd=30"  # per disk: the share of a job without --io-mb
# work item 2996: while a job of a higher priority waits for the disk of a running --prio low job, the share of the low
# job goes down to this floor (MB/s). 0 or off: low jobs do not yield on a disk.
HEAVY_DISK_YIELD_MB: str = "5"
# work item 3007: what a running disk job counts in the budget. measured: its measured use x 1.5 (5 MB/s to its share) after
# 5 min of running; declared: always its share (--io-mb).
HEAVY_DISK_COUNT: str = "measured"
HEAVY_DISK_CLASSES: str = "hdd-io=hdd,video-decode=nvme,io=nvme"  # the default disk of a class (--disk none removes it)
HEAVY_DISK_DEVICES: str = "nvme=nvme0n1,hdd=sda"  # the physical disk (/sys/block name) of each disk name
# Node pressure profile (work item 2676, user 12-30: "pause jobs until we are compute bound rather than memory or disk
# bound"; harness/pressure.py has the thresholds, harness/heavy_gov.py the governor). compute-bound | shadow (log
# only) | off. data/heavy/overrides.json and the environment win; HEAVY_GOV_<KEY> overrides one threshold.
HEAVY_PROFILE: str = "compute-bound"
# Memory kept for one class that build holds cannot take (placeframe #728: the ingest part of an upload runs while a
# big reconstruction holds the machine). "class=GiB,..."; "" for none.
HEAVY_RESERVE: str = os.environ.get("HEAVY_RESERVE", "ingest=6")
# Measured RAM admission of big heavy jobs (#2102, harness/heavy.py ram_measured). heavy reads these at each check;
# data/heavy/overrides.json and the environment win over these defaults. off | shadow (log only, the old RAM rule
# decides) | on (the measured rule decides) | fit (#2672, default: the physical RAM fit rule, heavy.ram_fit, decides).
HEAVY_RAM_ADMIT: str = "fit"
# #2672 (user 12-30: "queue jobs that do not fit in physical RAM, reduce swap"): the fit rule keeps this much of
# MemTotal for the OS and a floor of page cache. A job starts only if its expected peak <= MemTotal - this - resident
# memory now (anon, shmem, unreclaimable kernel; swap is not room) - what running jobs and holds may still take.
# 4, not 3 (#2832): 3 GiB is 9.9 % of 30.4 GiB, so a full plan alone caused the health WARN (below 10 % available).
HEAVY_RAM_RESERVE_GIB: float = 4.0
# #2672: a RUNNING job with no learned peak keeps its full --mem in the fit rule ("mem"), or the #2141 estimate
# min(--mem, max(anon now + margin, fallback)) ("used").
HEAVY_RAM_FIT_NOHIST: str = "mem"
# #2672: the default --swap (the scope's MemorySwapMax) of a heavy job: 0, no swap (before: 1G). --swap 1G overrides.
HEAVY_SWAP: str = os.environ.get("HEAVY_SWAP", "0")
HEAVY_RAM_FLOOR_GIB: float = 4.0  # MemAvailable kept free below every admission (health warn is at 10 % = 3 GiB)
HEAVY_RAM_PEAK_FACTOR: float = 1.2  # learned RAM peak x this (the peak is sampled every 5 s)
HEAVY_RAM_PSI_FULL_MAX: float = 10.0  # memory PSI full avg10 % at which big jobs wait (12-17..12-24: p99 9 %); 0: off
HEAVY_RAM_SWAP_MAX_PCT: float = 80.0  # swap used % at which big jobs wait (12-17..12-24: p99 58 %); 0: off
HEAVY_RAM_NOHIST_CAP_GIB: float = 0.0  # a job with no learned peak counts at most this (0: its full --mem)
# #2141: the measured rule checks every job (not only big ones); a job whose expected peak is below this always starts
HEAVY_RAM_MIN_GIB: float = 0.5
# #2141: a RUNNING job with no learned peak (of its signature or its script) counts min(--mem, max(anon used now +
# margin, fallback)) as its expected peak, not its full --mem (#2115: median 15 GiB kept for such jobs, 160 false waits)
HEAVY_RAM_NOHIST_MARGIN_GIB: float = 1.0
HEAVY_RAM_NOHIST_FALLBACK_GIB: float = 2.0
# #2141: after this many minutes of a measured RAM wait, a job starts if MemAvailable - floor - what running jobs
# still need to reach their peaks (#2221) - at most HEAVY_RAM_HOLD_WAIT_GIB of what holds may still grow covers its
# own expected peak; 0: no limit
HEAVY_RAM_WAIT_MAX_MIN: float = 30.0
# #2784 (harness/heavy_ram.py): MemAvailable below HEALTH_WARN_PCT for this many minutes: one --resumable job that uses
# at least HEAVY_RAM_PREEMPT_GIB stops and waits again; 0: off
HEAVY_RAM_PREEMPT_MIN: float = 0.5
HEAVY_RAM_PREEMPT_GIB: float = 1.0
HEAVY_RAM_HOLD_WAIT_GIB: float = 2.0
# #2141: jobs of these --prio need only MemAvailable - floor >= their expected peak (no reserves): no starvation by
# smaller jobs
HEAVY_RAM_URGENT_PRIOS: str = "prod,user-test"
# #2189 (placeframe #2183): while a hold whose reason has HEAVY_BUILD_CPU_MATCH is active, the scopes of all running
# non-prod heavy jobs share at most this many cores together (CPUQuota, each scope budget/n). The production
# reconstructor (system.slice) then gets more of the CPU. 0: off. Jobs of HEAVY_BUILD_CPU_EXEMPT_PRIOS keep their limit.
HEAVY_BUILD_CPU_CORES: float = 8.0
HEAVY_BUILD_CPU_MATCH: str = "big reconstruction"
HEAVY_BUILD_CPU_EXEMPT_PRIOS: str = "prod,user-test"
# placeframe #2509 (12-29): GPU compute yield. On 12-29 a low-priority VLM job took 61 % of the GPU's SM time and a
# build's matching ran 2.1x slower. Now the GPU monitor stops (SIGSTOP) the scope of a running GPU job of
# HEAVY_GPU_COMPUTE_PRIOS while a process of a higher rank (heavy.PRIOS; containers and build holds rank as prod) uses
# at least HEAVY_GPU_COMPUTE_SM_PCT % SM in half of the last HEAVY_GPU_COMPUTE_BUSY_S. It continues the job (SIGCONT)
# after HEAVY_GPU_COMPUTE_QUIET_S without such use. After HEAVY_GPU_COMPUTE_PAUSE_MAX_S stopped, the job runs at least
# HEAVY_GPU_COMPUTE_RUN_S before the next stop (no starvation). The stopped job keeps its GPU memory: the memory
# rules (#1906, #2357) still free it when memory is short. HEAVY_GPU_COMPUTE_SM_PCT 0: off.
HEAVY_GPU_COMPUTE_SM_PCT: float = 10.0
HEAVY_GPU_COMPUTE_BUSY_S: float = 10.0
HEAVY_GPU_COMPUTE_QUIET_S: float = 60.0
HEAVY_GPU_COMPUTE_PAUSE_MAX_S: float = 1800.0
HEAVY_GPU_COMPUTE_RUN_S: float = 300.0
HEAVY_GPU_COMPUTE_PRIOS: str = "low"
# #2807: burst protection. A job with --protect-compute, or a job of a class in HEAVY_GPU_PROTECT_CLASSES ("rs-gemma,..."),
# uses the GPU in short bursts (a call AI). One sample with HEAVY_GPU_PROTECT_SM_PCT % SM stops all GPU jobs of a lower
# --prio, not only those of HEAVY_GPU_COMPUTE_PRIOS. The quiet time, the pause limit and the run window are the same.
# 1 %: on gx10 the driver gives the mean SM % of the last 14 s, so a burst of 1 s can be only about 7 %.
HEAVY_GPU_PROTECT_CLASSES: str = ""
HEAVY_GPU_PROTECT_SM_PCT: float = 1.0
# Disk space alerts (harness/disk.py): % used for warn and critical, MB free for full, % used to clear.
DISK_WARN_PCT: float = float(os.environ.get("DISK_WARN_PCT", "90"))
DISK_CRIT_PCT: float = float(os.environ.get("DISK_CRIT_PCT", "95"))
DISK_FULL_MB: float = float(os.environ.get("DISK_FULL_MB", "500"))
DISK_OK_PCT: float = float(os.environ.get("DISK_OK_PCT", "85"))
# Disk care (harness/diskcare.py): clean caches at DISK_CLEAN_PCT; at DISK_OFFLOAD_PCT move cold data to
# DISK_OFFLOAD_TO (a folder on a secondary drive; empty = off) until under DISK_OFFLOAD_TARGET.
DISK_CARE: bool = os.environ.get("DISK_CARE", "1").lower() not in ("0", "false", "no", "off")
DISK_CLEAN_PCT: float = float(os.environ.get("DISK_CLEAN_PCT", "85"))
DISK_OFFLOAD_PCT: float = float(os.environ.get("DISK_OFFLOAD_PCT", "90"))
DISK_OFFLOAD_TARGET: float = float(os.environ.get("DISK_OFFLOAD_TARGET", "80"))
DISK_OFFLOAD_TO: str = os.path.expanduser(os.environ.get("DISK_OFFLOAD_TO", ""))
DISK_PATHS: list[str] = [p for p in os.environ.get("DISK_PATHS", "").split(",") if p]  # more disks to watch
# GPU watch (harness/gpuguard.py): reboot to bring a lost GPU back, after a warning, at most once per gap.
GPU_AUTO_REBOOT: bool = os.environ.get("GPU_AUTO_REBOOT", "1").lower() not in ("0", "false", "no", "off")
GPU_REBOOT_DELAY: float = float(os.environ.get("GPU_REBOOT_DELAY", "300"))
GPU_REBOOT_MIN_GAP: float = float(os.environ.get("GPU_REBOOT_MIN_GAP", "7200"))
# GPU flight recorder in the uptime monitor (harness/gpumon.py); on if nvidia-smi exists.
GPU_MONITOR: bool = os.environ.get("GPU_MONITOR", "1").lower() not in ("0", "false", "no", "off")
# host:port pairs probed with a TCP connect; the internet is up if any answers.
UPTIME_TARGETS: list[tuple[str, int]] = [
    (hp.rsplit(":", 1)[0], int(hp.rsplit(":", 1)[1]))
    for hp in os.environ.get("UPTIME_TARGETS", "1.1.1.1:53,8.8.8.8:53,9.9.9.9:53").split(",")
    if ":" in hp
]

# --- WhatsApp mirror (optional) ---
# Owner's WhatsApp number with country code (e.g. 15551234567). Setting it
# enables the bridge: the harness links as a device of a separate bot account
# and creates one "<name>-bot" group per instance with this number in it.
WHATSAPP_OWNER: str = os.environ.get("WHATSAPP_OWNER", "").strip()
WHATSAPP_ENABLED: bool = bool(WHATSAPP_OWNER)
# The bot account's own number; lets /whatsapp hand out a pairing code by default.
WHATSAPP_BOT_NUMBER: str = os.environ.get("WHATSAPP_BOT_NUMBER", "").strip()

# --- Live web output through an existing Cloudflare Tunnel ---
# Public base URL under which /agents/<slug>/<token>/<port>/ is reachable.
# Empty = proxy/URL features disabled.
PUBLIC_BASE_URL: str = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
PROXY_PORT: int = int(os.environ.get("AGENT_PROXY_PORT", "8471"))
# Reserved port range for agent-served web pages; the harness only announces
# listening ports inside this range.
AGENT_PORT_START: int = int(os.environ.get("AGENT_PORT_START", "8100"))
AGENT_PORT_END: int = int(os.environ.get("AGENT_PORT_END", "8999"))

if PUBLIC_BASE_URL:
    # Agent subprocesses can read this to know where their servers are exposed.
    os.environ["AGENT_PUBLIC_BASE"] = PUBLIC_BASE_URL

# A queued harness update (/update, /update all on a busy machine) waits for the agents to reach a
# safe point (harness/update_queue.py). After UPDATE_DRAIN_SOFT_MIN, a turn whose main agent is idle
# for UPDATE_QUIET_S seconds and only waits for background subagents no longer blocks it: the restart
# stops those subagents and the session resumes (#2705). After UPDATE_DRAIN_MAX_MIN with a turn still
# in its foreground part, the update is deferred: held mail and dispatch start again, and the drain
# starts again after UPDATE_RETRY_MIN, with no person needed. It never forces a foreground turn.
UPDATE_DRAIN_SOFT_MIN: float = float(os.environ.get("UPDATE_DRAIN_SOFT_MIN", "10"))
UPDATE_QUIET_S: float = float(os.environ.get("UPDATE_QUIET_S", "60"))
UPDATE_DRAIN_MAX_MIN: float = float(os.environ.get("UPDATE_DRAIN_MAX_MIN", "30"))
UPDATE_RETRY_MIN: float = float(os.environ.get("UPDATE_RETRY_MIN", "30"))

# Idle monitor (harness/idlemon.py; `wl agents`, the dashboard). It measures the idle seconds of each agent
# and subagent (since its last real activity), the unclaimed time of each open work item, and the time
# with no progress of each claim. It acts when a limit is passed (each value 0 turns that action off):
# - a claim with no progress for IDLEMON_CLAIM_IDLE_MIN: one prompt to its agent; after
#   IDLEMON_CLAIM_GRACE_MIN more with no progress, the harness releases it. Except (#1188): a claim
#   whose holder keeps checking in that it waits (kind "waits", the claim not lapsed) is kept — the
#   hold is deliberate; the agent gets one message. The release happens when the check-ins stop;
# - a ready work item unclaimed longer than the limit of its priority (P1/P2/P3) that no dispatch gives
#   out: an agent of its topic with a free subagent slot (fewer than IDLEMON_SUBAGENT_CAP working) gets
#   "start a subagent for #N"; IDLEMON_ESCALATE_MIN later (or at once, when no agent can take it)
#   the health agent gets it. Exception (#834): when the cause is capacity (its agents are busy, or have
#   WORKLOG_DISPATCH_MAX_PER_AGENT dispatches in flight), a wait is normal back-pressure: while the agents
#   of its topic show progress (an agent or subagent works, or a claim was made in IDLEMON_ESCALATE_MIN),
#   nothing more is sent until it is unclaimed IDLEMON_CAPACITY_REMIND_X times its priority limit. Then (or
#   at once when they show no progress) the owning agent gets one reminder, not the health agent. Only at
#   IDLEMON_CAPACITY_ESCALATE_X times the limit does the health agent get it (and a review item);
# - a pending harness update or a held message older than IDLEMON_UPDATE_MAX_MIN: an alert, and the
#   update is dropped (the drain's own limit is UPDATE_DRAIN_MAX_MIN; this is the backstop).
# Each final action adds to ONE review work item per cause (topic IDLEMON_REVIEW_TOPIC), at most one
# note per IDLEMON_REVIEW_NOTE_MIN. Working = real activity in the last IDLEMON_WORKING_S seconds.
IDLEMON: bool = os.environ.get("IDLEMON", "1").lower() not in ("0", "false", "no", "off")
IDLEMON_WORKING_S: int = int(os.environ.get("IDLEMON_WORKING_S", "600"))
IDLEMON_CLAIM_IDLE_MIN: float = float(os.environ.get("IDLEMON_CLAIM_IDLE_MIN", "20"))
IDLEMON_CLAIM_GRACE_MIN: float = float(os.environ.get("IDLEMON_CLAIM_GRACE_MIN", "10"))
# A priority-1 claim held by an agent itself (not a subagent), e.g. a reported issue given to the main agent
# (`wl add --owner`): its prompt comes after this many minutes with no note or real check-in on the item, the
# agent's work on other things does not count, and the prompt is not held by WAKE_LIMIT (placeframe #1114).
IDLEMON_P1_AGENT_CLAIM_IDLE_MIN: float = float(os.environ.get("IDLEMON_P1_AGENT_CLAIM_IDLE_MIN", "10"))
IDLEMON_P1_UNCLAIMED_MIN: float = float(os.environ.get("IDLEMON_P1_UNCLAIMED_MIN", "5"))
IDLEMON_P2_UNCLAIMED_MIN: float = float(os.environ.get("IDLEMON_P2_UNCLAIMED_MIN", "15"))
IDLEMON_P3_UNCLAIMED_MIN: float = float(os.environ.get("IDLEMON_P3_UNCLAIMED_MIN", "60"))
IDLEMON_ESCALATE_MIN: float = float(os.environ.get("IDLEMON_ESCALATE_MIN", "15"))
IDLEMON_CAPACITY_REMIND_X: float = float(os.environ.get("IDLEMON_CAPACITY_REMIND_X", "4"))
IDLEMON_CAPACITY_ESCALATE_X: float = float(os.environ.get("IDLEMON_CAPACITY_ESCALATE_X", "8"))
IDLEMON_SUBAGENT_CAP: int = int(os.environ.get("IDLEMON_SUBAGENT_CAP", "20"))
IDLEMON_UPDATE_MAX_MIN: float = float(os.environ.get("IDLEMON_UPDATE_MAX_MIN", "75"))
IDLEMON_REVIEW_TOPIC: str = os.environ.get("IDLEMON_REVIEW_TOPIC", "harness")
IDLEMON_REVIEW_NOTE_MIN: float = float(os.environ.get("IDLEMON_REVIEW_NOTE_MIN", "60"))
# Linked jobs (`wl link N --unit U | --job ID | --watch FILE`, harness/linkjobs.py): while a linked job of a
# claimed work item runs and changes (new journal line, unit state, job stage or log output, new last line of the
# file), the claim is not idle. A running linked job with no change for its limit (minutes, per kind; 0: never) is
# stalled: the idle monitor flags it once with the job's evidence. IDLEMON_JOB_DIRS: where `--job ID` finds the map
# updater's job folders (<dir>/<ID>/job.json; comma-separated).
IDLEMON_LINK_STALL_UNIT_MIN: float = float(os.environ.get("IDLEMON_LINK_STALL_UNIT_MIN", "30"))
IDLEMON_LINK_STALL_JOB_MIN: float = float(os.environ.get("IDLEMON_LINK_STALL_JOB_MIN", "60"))
IDLEMON_LINK_STALL_WATCH_MIN: float = float(os.environ.get("IDLEMON_LINK_STALL_WATCH_MIN", "30"))
IDLEMON_JOB_DIRS: list[str] = [d.strip() for d in os.environ.get(
    "IDLEMON_JOB_DIRS", "~/pf_mapper/jobs").split(",") if d.strip()]
# Stale blocked work items (#885; the idle monitor). A block is for the user only. A blocked work item whose block
# text has no ask for the user (worklog_dashboard.user_ask, the dashboard To-do's rule) and that is blocked for
# WORKLOG_BLOCK_STALE_HOURS (0: off): when the text says it waits (for work, a job, a time), its agent gets one
# message to use `wl depends` / `wl defer` / `wl link`, and WORKLOG_BLOCK_GRACE_MIN later the harness moves it back
# to open with a note; with no wait in the text it goes back to open at once. An unsure text (a To-do group that
# names a user action, but no clear ask) stays blocked: its agent gets one message. A clear ask for the user, and
# a work item of a human owner, are never touched. WORKLOG_BLOCK_DRY=1: only log what it would do
# ("stale block (dry run)" lines). Off by default since 12-08: the dry check matched placeframe's audit.
WORKLOG_BLOCK_STALE_HOURS: float = float(os.environ.get("WORKLOG_BLOCK_STALE_HOURS", "2"))
WORKLOG_BLOCK_GRACE_MIN: float = float(os.environ.get("WORKLOG_BLOCK_GRACE_MIN", "60"))
WORKLOG_BLOCK_DRY: bool = os.environ.get("WORKLOG_BLOCK_DRY", "0").lower() not in ("0", "false", "no", "off")
# Web terminal in the worklog dashboard (#1574): ttyd (unit web-terminal.service, tools/systemd/) on a
# private UNIX socket; the dashboard proxies <token>/terminal/ to it. Only these Tailscale logins
# (Tailscale-User-Login, comma-separated) may use it. Empty (the default): the terminal is off.
DASHBOARD_TERMINAL_USERS: frozenset[str] = frozenset(
    x.strip().lower() for x in os.environ.get("DASHBOARD_TERMINAL_USERS", "").split(",") if x.strip())
# The ttyd socket and the tmux socket of the terminal session (both in one folder with mode 700).
DASHBOARD_TERMINAL_DIR: Path = Path(os.path.expanduser(
    os.environ.get("DASHBOARD_TERMINAL_DIR", "") or "~/.local/state/web-terminal"))
# The dashboard answers only requests through Tailscale Serve (the Tailscale-User-Login header; never
# Tailscale Funnel). These logins only (comma-separated); empty (the default): any tailnet user.
DASHBOARD_ALLOWED_LOGINS: frozenset[str] = frozenset(
    x.strip().lower() for x in os.environ.get("DASHBOARD_ALLOWED_LOGINS", "").split(",") if x.strip())
