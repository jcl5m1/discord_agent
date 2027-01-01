"""Provider abstraction: a coding-agent CLI the harness can drive turn-by-turn.

A provider runs one prompt as a subprocess (non-interactive CLI mode) and yields
text events as they arrive. Each agent instance keeps whatever session identifier
the provider returns, so instances survive harness restarts as long as the CLI's
own session store does.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import signal
import subprocess
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import AsyncIterator

log = logging.getLogger("discord_agent.scope")


class TurnControl:
    """Acts on a running turn, for providers with supports_live_input.

    send() delivers a message into the turn (the agent reads it at its next
    step, the way the interactive CLI's queue works); interrupt() stops the turn
    gracefully (like pressing Esc) and keeps the session.
    """

    def __init__(self) -> None:
        self.requests: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
        # Sent but not yet read by the agent. Filled here, not when the provider
        # writes it, so a turn ending in between still knows to wait for it.
        self.unread: set[str] = set()
        # Sent but not yet handed to the agent ([text, sent at]): the provider
        # holds each for a short edit window, so a quick edit or delete in
        # Discord changes or removes it before the agent ever sees it.
        self.held: dict[str, list] = {}
        # Ordered current text of every live input, including delivered input.
        # A failover uses this to preserve corrections and retractions.
        self.messages: dict[str, str] = {}
        # When each message from a person was sent: these must not stay unread for long.
        self.person_sent: dict[str, float] = {}

    def send(self, text: str, person: bool = False) -> str:
        import time
        import uuid

        message_id = str(uuid.uuid4())
        self.unread.add(message_id)
        self.held[message_id] = [text, time.monotonic()]
        self.messages[message_id] = text
        if person:
            self.person_sent[message_id] = self.held[message_id][1]
        return message_id

    def edit(self, message_id: str, text: str) -> bool:
        """Replace a message the agent hasn't been handed yet; False if too late."""
        import time

        if message_id not in self.held:
            return False
        self.held[message_id] = [text, time.monotonic()]  # a fresh window for the new text
        self.messages[message_id] = text
        return True

    def withdraw(self, message_id: str) -> bool:
        """Take back a message the agent hasn't been handed yet; False if too late."""
        if self.held.pop(message_id, None) is None:
            return False
        self.unread.discard(message_id)
        self.messages.pop(message_id, None)
        return True

    def take_held(self, sent_before: float | None = None) -> list[tuple[str, str]]:
        """Messages to hand over now, in order: all, or those sent before a time."""
        due = [(mid, text) for mid, (text, sent) in self.held.items()
               if sent_before is None or sent <= sent_before]
        for mid, _ in due:
            del self.held[mid]
        return due

    def interrupt(self) -> None:
        self.requests.put_nowait(("interrupt", ""))


@dataclass
class TurnResult:
    """Result of one provider turn."""

    text: str = ""  # full assistant text for the turn
    session_id: str | None = None  # provider session id (capture on first turn)
    error: str | None = None


@dataclass
class StreamEvent:
    """Incremental event while a turn is running.

    kind is one of: "text", "status", "session", "delivered", "interrupted",
    "done", "error", "background", "idle", "limit", "context", "compacted".
    "limit": the account's usage limit stopped the turn; reset_at is when it
    resets (None if unknown), text the CLI's message.
    "background" (text = a count): after the agent's reply, how many
    background tasks (subagents, background commands) still run; the turn
    stays open for them. 0 means none are left.
    "idle": the main agent ended its reply and only background tasks run
    (right after the "background" event of a result). Any later event means
    it may work again (#2705: a harness update may restart then).
    "session" carries the provider session id as soon as it's known, so a turn
    that's interrupted before "done" can still be resumed.
    "delivered" (text = the id TurnControl.send returned): the agent has read a
    message sent into the running turn. "interrupted": the turn stopped because
    TurnControl.interrupt asked it to.
    "done" events carry the final text and, when known, the provider session id.
    "context" (text = a token count): the context size of the agent's last model call
    (input + cache reads + cache writes); the harness's context guard compares it with
    CONTEXT_COMPACT_TOKENS. "compacted" (text = "<before> <after>" tokens): the session's
    context was compacted.
    """

    kind: str
    text: str = ""
    session_id: str | None = None
    reset_at: float | None = None  # "limit": when the usage limit resets (unix time), if known


@dataclass
class SessionInfo:
    """A session in the CLI's own store, offered by /session."""

    id: str
    workdir: str  # cwd the session belongs to; resuming needs the same cwd
    title: str = ""
    updated: float = 0.0  # unix seconds, for newest-first ordering


class AgentProvider(ABC):
    """Interface every agent CLI integration must implement."""

    name: str = "abstract"
    # Short model aliases -> full model IDs (offered as choices in Discord).
    models: dict[str, str] = {}
    # Model used when an instance has none set (None = the CLI's own default).
    default_model: str | None = None

    def resolve_model(self, model: str | None) -> str | None:
        """Map an alias (or None) to the model ID passed to the CLI."""
        model = model or self.default_model
        return self.models.get(model, model) if model else None

    async def usage(self) -> str:
        """Plan/quota status as the CLI reports it (shown by /usage)."""
        return f"`{self.name}` has no usage command"

    def sessions(self) -> list[SessionInfo]:
        """Sessions in the CLI's store, newest first ([] = can't list them)."""
        return []

    def find_session(self, session_id: str) -> SessionInfo | None:
        return next((s for s in self.sessions() if s.id == session_id), None)

    # True when run_turn accepts control= (a TurnControl) and stops gracefully on
    # control.interrupt(), keeping the session; otherwise an interrupt kills the CLI.
    supports_graceful_interrupt: bool = False
    # True when control.send() delivers messages into the running turn; otherwise
    # messages sent during a turn wait for it to finish.
    supports_live_input: bool = False
    # True when the CLI runs subagents in the background, so a turn can hand work to them
    # and end (the coordinator prefers such agents and words dispatches for them).
    supports_background_tasks: bool = False

    @abstractmethod
    def run_turn(
        self, workdir: str, prompt: str, session_id: str | None = None, model: str | None = None
    ) -> AsyncIterator[StreamEvent]:
        """Run one prompt against the agent CLI.

        If session_id is given, resume that session; otherwise start a new one.
        model is the instance's model (alias or ID); None means default_model.
        Yields StreamEvents as output arrives, ending with a "done" or "error"
        event whose text carries the final text / error message.
        """


# Agent CLIs get their own process group (POSIX) / group (Windows), so stopping
# a turn can kill the CLI and everything it started without touching the harness.
SPAWN_KWARGS: dict = (
    {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
    else {"start_new_session": True}
)


# --------------------------------------------------------------- agent scopes (#1069)
# Each agent CLI session runs in its own transient systemd user scope, agent-<instance>-<id>.scope. What the
# session starts (builds, `setsid nohup` scripts) is then in that scope, not in discord-agent.service's cgroup:
# a `systemctl freeze/stop` of "the unit of PID X" cannot hit the harness. `systemd-run --scope` execs the
# command in place, so the PID, stdin/stdout and signals are the CLI's own, as with a direct spawn.
# The harness unit stops all agent-*.scope units when it stops or restarts (ExecStopPost, harness/service.py).
AGENT_SCOPE_PREFIX = "agent-"
SCOPE_STOP_TIMEOUT = "10s"  # SIGTERM, then SIGKILL after this, when a scope is stopped
_UNIT_CHARS = re.compile(r"[^A-Za-z0-9_.-]")
_scope_probe: tuple[bool, float] | None = None  # (systemd-run --user --scope works, time of the check)
SCOPE_RECHECK = 600.0  # seconds before a failed check is tried again


# --expand-environment=no: systemd-run would otherwise expand $VAR and $$ in the arguments, i.e. in a prompt
# passed on the command line (kimi, muse). A systemd without the option (< 254) fails the check: no scopes.
_SCOPE_BASE = ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--expand-environment=no"]


def scope_unit(label: str) -> str:
    """A new, unique scope name for an agent session: agent-<label>-<8 hex>."""
    import secrets

    label = _UNIT_CHARS.sub("_", label or "session").strip("._-")[:60] or "session"
    return f"{AGENT_SCOPE_PREFIX}{label}-{secrets.token_hex(4)}"


def scope_label(unit: str) -> str | None:
    """The label (instance name, escaped) of an agent scope name, or None if it is not one."""
    unit = unit.removesuffix(".scope")
    if not unit.startswith(AGENT_SCOPE_PREFIX):
        return None
    label, _, rand = unit[len(AGENT_SCOPE_PREFIX):].rpartition("-")
    return label if label and len(rand) == 8 and all(c in "0123456789abcdef" for c in rand) else None


def scope_cmd(cmd: list[str], unit: str, part_of: str | None = None) -> list[str]:
    """cmd wrapped in `systemd-run --user --scope`, as scope `unit`.

    --quiet: systemd-run writes nothing to the CLI's stderr. --expand-environment=no: arguments stay as given
    (see _SCOPE_BASE). --collect: the scope goes away once empty,
    also after a failure. OOMPolicy=continue: when the kernel kills a build for lack of memory, the
    session stays. PartOf: `systemctl stop` of the harness unit stops the scope too.
    """
    props = ["OOMPolicy=continue", f"TimeoutStopSec={SCOPE_STOP_TIMEOUT}"]
    if part_of:
        props.append(f"PartOf={part_of}")
    out = [*_SCOPE_BASE, f"--unit={unit}"]
    for p in props:
        out += ["-p", p]
    return out + ["--", *cmd]


def scopes_available() -> bool:
    """Can this process start agent scopes? Off in config or on Windows: no, silently. Without systemd-run
    or a working user manager: no, with a warning in the log.

    The check runs a real (empty) scope once; a failure is checked again after SCOPE_RECHECK seconds.
    """
    global _scope_probe
    from .. import config

    if not config.AGENT_SCOPES or os.name == "nt":
        return False
    now = time.monotonic()
    if _scope_probe is not None and (_scope_probe[0] or now - _scope_probe[1] < SCOPE_RECHECK):
        return _scope_probe[0]
    if not shutil.which("systemd-run"):
        ok, why = False, "systemd-run is not on PATH"
    else:
        try:
            r = subprocess.run([*_SCOPE_BASE, "true"],
                               capture_output=True, text=True, timeout=15)
            ok, why = r.returncode == 0, (r.stderr or r.stdout).strip()[:200] or f"exit {r.returncode}"
        except (OSError, subprocess.TimeoutExpired) as e:
            ok, why = False, str(e)
    if not ok:
        log.warning("agent scopes unavailable (%s): agent sessions run in the harness's own cgroup. "
                    "AGENT_SCOPES=0 in .env turns this check off.", why)
    _scope_probe = (ok, now)
    return ok


def agent_label(workdir: str, env: dict[str, str] | None = None) -> str:
    """The name for a session's scope: the instance name the bot passes (HARNESS_AGENT), else the workdir's."""
    return (env or {}).get("HARNESS_AGENT") or os.path.basename(os.path.normpath(workdir)) or "session"


def _harness_unit() -> str | None:
    from .. import service

    return service.current_unit()


def cli_path(name: str) -> str:
    """cmd[0] for the CLI `name`: its path here, or just the name when it runs as the non-raw user
    (#1431: spawn_agent then runs the non-raw user's own copy through the launcher)."""
    from .. import nonraw

    return name if nonraw.applies(name) else resolve_bin(name)


def cli_cmd(name: str, *args: str, run_id: str | None = None) -> list[str]:
    """A short command of the CLI `name` (usage, login, provider list): as the non-raw user through the
    launcher when that applies (raises nonraw.NonrawRefused when it is not ready), else the CLI here."""
    from .. import nonraw

    if nonraw.applies(name):
        nonraw.require(name)
        return nonraw.command(name, list(args), None, run_id)
    return [resolve_bin(name), *args]


async def spawn_agent(cmd: list[str], *, label: str, env: dict[str, str] | None = None,
                      cli: str | None = None, **kwargs) -> asyncio.subprocess.Process:
    """Start an agent CLI session: in its own scope when possible (see above), else as a direct child.

    kwargs go to asyncio.create_subprocess_exec (cwd, pipes, limit). The CLI gets its own session
    (SPAWN_KWARGS) either way, so kill_process_tree and the interrupt signals work as before. The
    session sees its scope name in AGENT_SCOPE.

    cli: the CLI's name (kimi, muse). For a non-raw provider with the flag on (harness/nonraw.py) the
    command runs as the non-raw user through sudo and the launcher; raises nonraw.NonrawRefused when that
    user is not ready (nothing starts). The process then has `nonraw_run` (its run id), which
    kill_process_tree and send_interrupt_signal use.
    """
    from .. import config, nonraw

    full_env = dict(env if env is not None else os.environ)
    for name in config.AGENT_ENV_DROP:  # secrets of the harness (#2761)
        full_env.pop(name, None)
    run_id = None
    if cli and nonraw.applies(cli):
        await asyncio.to_thread(nonraw.require, cli)  # the check runs sudo: not on the event loop
        run_id = nonraw.new_run_id()
        payload = nonraw.stdin_payload(cmd[1:], full_env)
        cmd = nonraw.command(cli, cmd[1:], kwargs.pop("cwd", None), run_id, stdin_json=True)
        kwargs["cwd"] = "/"
        kwargs["stdin"] = asyncio.subprocess.PIPE
    if scopes_available():
        unit = scope_unit(label)
        full_env["AGENT_SCOPE"] = unit
        cmd = scope_cmd(cmd, unit, _harness_unit())
    else:
        full_env.pop("AGENT_SCOPE", None)
    if run_id is None:
        return await asyncio.create_subprocess_exec(*cmd, env=full_env, **kwargs, **SPAWN_KWARGS)
    proc = await asyncio.create_subprocess_exec(*cmd, env=nonraw.sudo_env(), **kwargs, **SPAWN_KWARGS)
    proc.nonraw_run = run_id
    assert proc.stdin is not None
    try:
        proc.stdin.write(payload)
        await proc.stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    proc.stdin.close()
    return proc


def _descendants(pid: int) -> list[int]:
    """PIDs below pid in the process tree, from /proc (Linux); [] elsewhere.

    Agent CLIs run tool commands in process groups of their own (Claude Code's
    Bash tool does), so killing the CLI's group alone would leave them running.
    """
    children: dict[int, list[int]] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return []
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat") as f:
                ppid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        children.setdefault(ppid, []).append(int(entry))
    found, todo = [], [pid]
    while todo:
        for child in children.get(todo.pop(), []):
            found.append(child)
            todo.append(child)
    return found


def _signal_all(pids: list[int], sig: int) -> None:
    for pid in pids:
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError):
            pass


async def kill_process_tree(proc: asyncio.subprocess.Process, grace: float = 3.0) -> None:
    """Stop an agent CLI that's still running, with everything it started.

    A no-op once the CLI has exited, so finished turns keep anything they left
    running in the background. Servers started detached (setsid nohup ... &)
    have already left the tree, so they keep running too. On Windows, killing a
    .cmd launcher alone would leave the real CLI running, so the whole tree is
    killed.
    """
    if proc.returncode is not None:
        return
    run_id = getattr(proc, "nonraw_run", None)
    if run_id:  # a non-raw run (#1431): its processes belong to another user; the launcher stops them
        from .. import nonraw

        await asyncio.to_thread(nonraw.signal_run, run_id, "TERM")
    try:
        if os.name == "nt":
            killer = await asyncio.create_subprocess_exec(
                "taskkill", "/T", "/F", "/PID", str(proc.pid),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(killer.wait(), grace)
            except asyncio.TimeoutError:
                killer.kill()
                await killer.wait()
        else:
            # Find the tree before killing: once the CLI dies its children are
            # re-parented and the link to them is lost.
            tree = [proc.pid, *_descendants(proc.pid)]
            try:
                os.killpg(proc.pid, signal.SIGTERM)  # pgid == pid: it leads its own session
            except ProcessLookupError:
                pass
            _signal_all(tree, signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), grace)
            except asyncio.TimeoutError:
                if run_id:
                    await asyncio.to_thread(nonraw.signal_run, run_id, "KILL")
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            _signal_all(tree, signal.SIGKILL)
    except OSError:
        pass
    try:
        await asyncio.wait_for(proc.wait(), 5)
    except asyncio.TimeoutError:
        proc.kill()


# How often a silent CLI is checked for having exited.
EXIT_CHECK = 5.0


# The stdout line limit for agent CLIs. One stream-json event (e.g. a large tool
# result) can be many MB; asyncio's 64 KiB default stops the turn with
# LimitOverrunError.
STREAM_LIMIT = 16 * 1024 * 1024

async def read_line(proc: asyncio.subprocess.Process, timeout: float) -> bytes | None:
    """The CLI's next output line: b"" once it's done, None after `timeout` of silence.

    Done means the pipe closed, or the CLI exited and nothing more is coming. A
    program it started in the background (a dev server) can hold the pipe open
    long after the CLI exits, and the turn must not wait on that: it would look
    like a session that silently stopped responding.
    """
    assert proc.stdout is not None
    waited = 0.0
    while True:
        step = min(EXIT_CHECK, timeout - waited)
        try:
            return await asyncio.wait_for(proc.stdout.readline(), step)
        except asyncio.TimeoutError:
            if proc.returncode is not None:
                return b""
            waited += step
            if waited >= timeout:
                return None


async def finish_process(proc: asyncio.subprocess.Process) -> tuple[bytes, int]:
    """(stderr, exit code) of a CLI whose output has ended, without waiting on
    pipes a background program may still hold open."""
    assert proc.stderr is not None
    try:
        # Once the CLI has exited, its own error output is already buffered.
        wait = 1.0 if proc.returncode is not None else EXIT_CHECK
        stderr = await asyncio.wait_for(proc.stderr.read(), wait)
    except asyncio.TimeoutError:
        stderr = b""
    if proc.returncode is None:
        try:
            await asyncio.wait_for(proc.wait(), EXIT_CHECK)
        except asyncio.TimeoutError:
            pass
    return stderr, proc.returncode if proc.returncode is not None else -1


def send_interrupt_signal(proc: asyncio.subprocess.Process) -> None:
    """Ask a CLI to stop its turn the way Ctrl-C would.

    kimi and muse cancel their running tool, save the session and exit within a
    couple of seconds. On Windows the equivalent is Ctrl-Break to the CLI's own
    process group (it was started in one).
    """
    if proc.returncode is not None:
        return
    run_id = getattr(proc, "nonraw_run", None)
    if run_id:  # a non-raw run (#1431): the launcher sends the SIGINT as the non-raw user
        from .. import nonraw

        nonraw.signal_run(run_id, "INT", wait=False)
        return
    try:
        if os.name == "nt":
            os.kill(proc.pid, signal.CTRL_BREAK_EVENT)
        else:
            os.kill(proc.pid, signal.SIGINT)
    except (ProcessLookupError, PermissionError, OSError):
        pass


async def relay_interrupts(control: TurnControl, proc: asyncio.subprocess.Process, state: dict) -> None:
    """For CLIs without live input: turn control.interrupt() into a Ctrl-C."""
    while True:
        kind, _ = await control.requests.get()
        if kind == "interrupt" and proc.returncode is None:
            state["interrupted"] = True
            send_interrupt_signal(proc)


class BinaryNotFound(FileNotFoundError):
    """An agent CLI is neither at its configured path nor on PATH; the message names the setting."""


def resolve_bin(name: str) -> str:
    """The agent CLI to run for `name` (claude, kimi, muse), resolved each time it is used.

    The configured path (config.<NAME>_BIN) is used when that file exists. If not, PATH
    is searched (shutil.which, which on Windows finds .cmd/.exe through PATHEXT), first for
    the configured value and then for the bare name. The look-up is a few stat calls, so it
    runs at each use: a CLI installed later is found without a harness restart.
    Raises BinaryNotFound with the setting to change when nothing is found.
    """
    from .. import config

    setting = f"{name.upper()}_BIN"
    configured = getattr(config, setting)
    if ("/" in configured or "\\" in configured) and os.path.isfile(configured):
        return configured
    found = shutil.which(configured) or shutil.which(name)
    if found:
        return found
    raise BinaryNotFound(
        f"{name} not found: {configured} does not exist and '{name}' is not on PATH. "
        f"Set {setting} in .env to the full path."
    )


_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


async def run_text(*cmd: str, cwd: str | None = None, timeout: float = 60) -> str:
    """Run a short CLI command; return its output with ANSI codes stripped.

    Raises RuntimeError with the output when the command fails or times out.
    """
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError(f"`{' '.join(cmd[:2])}` timed out after {timeout:.0f}s")
    text = _ANSI.sub("", out.decode("utf-8", "replace")).strip()
    if proc.returncode:
        raise RuntimeError(text or f"exited with code {proc.returncode}")
    return text


_REGISTRY: dict[str, type[AgentProvider]] = {}


def register(name: str):
    def wrap(cls: type[AgentProvider]) -> type[AgentProvider]:
        cls.name = name
        _REGISTRY[name] = cls
        return cls

    return wrap


def get_provider(name: str) -> AgentProvider:
    if name not in _REGISTRY:
        raise KeyError(
            f"unknown provider '{name}', available: {sorted(_REGISTRY)}"
        )
    return _REGISTRY[name]()


def provider_names() -> list[str]:
    return sorted(_REGISTRY)


# Import built-in providers so they self-register.
from . import claude, kimi, muse  # noqa: E402,F401
