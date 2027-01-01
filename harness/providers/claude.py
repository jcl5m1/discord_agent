"""Claude Code CLI provider: drives `claude -p` (print mode) as a subprocess.

Each Discord message is one `claude -p` invocation with stream-json output;
resuming a previous instance means adding `--resume <id>`. Claude Code's own
session store (under ~/.claude/projects/) is what makes instances survive
harness restarts. Sessions are keyed by working directory, so an instance must
keep its workdir to resume.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import sys
import time
import uuid
from pathlib import Path
from typing import AsyncIterator

from .. import config, limits
from .base import (
    STREAM_LIMIT, AgentProvider, agent_label, spawn_agent, SessionInfo, StreamEvent, TurnControl, finish_process,
    kill_process_tree, read_line, register, resolve_bin, run_text,
)

log = logging.getLogger("discord_agent.claude")

# Emit a warning when the CLI produces no stdout for this long; the turn keeps
# waiting — the warning exists so a hung subprocess is visible in the logs.
_STALL_WARN_INTERVAL = 300.0  # seconds
# After a turn ends with a message unread, how long to wait for Claude to start
# answering it before closing its input. Also how long a process may live on with its
# input closed when a message waits, or when its background tasks hang.
_UNREAD_GRACE = 20


def guard_settings() -> str | None:
    """The --settings JSON with the PreToolUse hooks, or None when no hook is active (always off Linux).
    UNIT_GUARD: refuse Bash commands that would freeze, stop or kill the harness's own units
    (harness/unitguard.py, placeframe #1069). RAW_GUARD: refuse Read and Bash calls that open raw recordings
    (harness/rawguard.py, #2746), when its script exists."""
    if not sys.platform.startswith("linux"):
        return None
    hooks = []

    def add(matcher: str, script: str, *args: str) -> None:
        path = Path(__file__).resolve().parent.parent / script
        command = shlex.join([sys.executable, "-I", str(path), *args])
        hooks.append({"matcher": matcher, "hooks": [{"type": "command", "command": command, "timeout": 15}]})

    if config.UNIT_GUARD:
        from .. import service  # the unit names: one source
        units = [service.BOT_UNIT, service.WATCHDOG_UNIT, service.UPTIME_UNIT, service.DASHBOARD_UNIT]
        add("Bash", "unitguard.py", "--units", ",".join(units))
    if config.RAW_GUARD and os.path.isfile(config.RAW_GUARD_SCRIPT):
        add("Bash|Read", "rawguard.py", config.RAW_GUARD_SCRIPT)
    return json.dumps({"hooks": {"PreToolUse": hooks}}) if hooks else None


_SCAN_FILES = 200  # newest transcripts read per listing, so autocomplete stays fast
_SCAN_LINES = 50  # lines read per transcript looking for cwd and first prompt


def context_tokens(usage: dict | None) -> int:
    """The context one model call read: new input + cache reads + cache writes (0 if unknown)."""
    if not isinstance(usage, dict):
        return 0
    return sum(int(usage.get(k) or 0) for k in
               ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))


def _first_prompt(entry: dict) -> str:
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, list):
        content = next((c.get("text") for c in content if isinstance(c, dict) and c.get("type") == "text"), "")
    text = str(content or "")
    # Harness sessions open with the capability brief; the user's prompt follows it.
    for end in ("[end of harness capabilities]", "[end of shared worklog]"):
        text = text.rpartition(end)[2] or text
    return " ".join(text.split())[:80]


def list_sessions(root: Path) -> list[SessionInfo]:
    """Sessions under Claude Code's store: <root>/<sanitized cwd>/<session_id>.jsonl."""
    files = sorted(root.glob("*/*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    found = []
    for path in files[:_SCAN_FILES]:
        cwd = title = ""
        try:
            with path.open(encoding="utf-8", errors="replace") as f:
                for _, line in zip(range(_SCAN_LINES), f):
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    cwd = cwd or entry.get("cwd") or ""
                    if not title and entry.get("type") == "user":
                        title = _first_prompt(entry)
                    if cwd and title:
                        break
            updated = path.stat().st_mtime
        except OSError:
            continue
        if cwd:
            found.append(SessionInfo(id=path.stem, workdir=os.path.normpath(cwd), title=title, updated=updated))
    return found


@register("claude")
class ClaudeProvider(AgentProvider):
    # Short aliases accepted by /new and /model; full model IDs also work.
    models = {
        "opus": "claude-opus-5-6",
        "sonnet": "claude-sonnet-5-5",
        "haiku": "claude-haiku-5-5",
        "fable": "claude-fable-5-2",
    }
    default_model = config.CLAUDE_MODEL

    def sessions(self) -> list[SessionInfo]:
        return list_sessions(Path.home() / ".claude" / "projects")

    async def usage(self) -> str:
        # Print mode answers the built-in /usage itself; no model call is made.
        return await run_text(resolve_bin("claude"), "-p", "/usage", cwd=os.path.expanduser("~"))

    supports_graceful_interrupt = True
    supports_live_input = True
    supports_background_tasks = True

    def _build_cmd(self, session_id: str | None, model: str | None) -> list[str]:
        cmd = [resolve_bin("claude")]
        if session_id:
            cmd += ["--resume", session_id]
        cmd += ["--model", self.resolve_model(model)]
        if config.CLAUDE_PERMISSION_MODE:
            cmd += ["--permission-mode", config.CLAUDE_PERMISSION_MODE]
        if settings := guard_settings():
            cmd += ["--settings", settings]
        # The prompt goes in on stdin as stream-json, which keeps the turn open for
        # messages sent while it runs and for graceful interrupts (and avoids
        # command-line length and quoting limits). Replayed user messages tell us
        # when Claude has actually read each one.
        cmd += ["-p", "--input-format", "stream-json", "--output-format", "stream-json",
                "--verbose", "--replay-user-messages"]
        return cmd

    @staticmethod
    def _cache_env() -> dict[str, str]:
        """The CLI's prompt cache TTLs from config (#577); an empty value keeps the CLI's default."""
        env = {}
        if config.CLAUDE_CACHE_TTL:
            env["CLAUDE_CODE_PROMPT_CACHE_TTL"] = config.CLAUDE_CACHE_TTL
        if config.CLAUDE_SUBAGENT_CACHE_TTL:
            env["CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL"] = config.CLAUDE_SUBAGENT_CACHE_TTL
        return env

    @staticmethod
    def _user_line(message_id: str, text: str) -> bytes:
        event = {"type": "user", "uuid": message_id, "message": {"role": "user", "content": text}}
        return (json.dumps(event) + "\n").encode()

    async def run_turn(
        self,
        workdir: str,
        prompt: str,
        session_id: str | None = None,
        model: str | None = None,
        control: TurnControl | None = None,
        env: dict[str, str] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        cmd = self._build_cmd(session_id, model)
        os.makedirs(workdir, exist_ok=True)  # agent workdirs are created on demand
        started = time.monotonic()
        proc = await spawn_agent(
            cmd,
            label=agent_label(workdir, env),
            cwd=workdir,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=STREAM_LIMIT,
            env={**os.environ, **self._cache_env(), **(env or {})},
        )
        relay_task: asyncio.Task | None = None
        hold_task: asyncio.Task | None = None
        try:
            log.info(
                "spawned claude pid=%d model=%s session=%s workdir=%s",
                proc.pid, self.resolve_model(model), session_id or "new", workdir,
            )
            final_text_parts: list[str] = []
            captured_session: str | None = None
            announced_session = False
            result_error: str | None = None
            limit_hit, limit_reset = False, None
            tool_count = 0
            # Messages sent into the turn that Claude hasn't read yet.
            unread: set[str] = control.unread if control is not None else set()
            interrupt_requested = False
            interrupted = False
            # Set when a turn ended with a message still unread: Claude should start
            # another turn for it at once. If it stays silent, its input is closed.
            waiting_since: float | None = None
            # Background tasks (subagents, background commands) the CLI reports. While any run after the reply,
            # input stays open: with input closed, the CLI exits at the end of its next turn (e.g. the one that
            # reports a finished subagent) and stops every background task still running.
            background: list = []
            holding = False
            # The last event of the main agent or its tasks: BACKGROUND_WAIT_MAX counts from here, so a busy
            # agent keeps its input open and only hung tasks reach the limit (#2955).
            last_activity = started
            # With input closed, the CLI can live on for as long as its background tasks run, and it reads no
            # message (#2955). `ended`: the harness stopped it for that; this is not an error of the turn.
            closed_at: float | None = None
            tasks_hang = ended = False
            # When the main agent's turn ended (None while it works), for messages that it leaves unread.
            main_idle_since: float | None = None
            warned_unread: set[str] = set()
            silent = 0.0  # seconds without any line from the CLI
            # Set when the background tasks end after the reply. The CLI then usually starts a turn for their task
            # notifications, and that turn can start new background tasks: its result decides. If no turn starts
            # within _UNREAD_GRACE, input is closed.
            drained_since: float | None = None
            # The prompt until Claude replays it. A resumed session can end a turn before it reads the prompt
            # (e.g. for a task that the previous process stopped): that result is not the end of this turn.
            # Its replay, or Claude's first message, marks it read.
            prompt_id = str(uuid.uuid4())
            prompt_unread = True
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(self._user_line(prompt_id, prompt))
            await proc.stdin.drain()

            def close_stdin() -> None:
                nonlocal closed_at
                closed_at = closed_at or time.monotonic()
                if not proc.stdin.is_closing():
                    proc.stdin.close()  # Claude exits once its input ends

            def check_unread(now: float) -> None:
                """Safety net: a person's message that stays unread although the main agent is idle."""
                if control is None or closed_at or config.STEER_UNREAD_MAX <= 0:
                    return
                late = {m for m in unread if now - control.person_sent.get(m, now) > config.STEER_UNREAD_MAX}
                if late and main_idle_since and now - main_idle_since > _UNREAD_GRACE:
                    log.warning("claude pid=%d: %d message(s) from a person unread for more than %.0f s although "
                                "the agent is idle; closing input", proc.pid, len(late), config.STEER_UNREAD_MAX)
                    close_stdin()
                elif late - warned_unread:  # e.g. a long foreground tool call: the agent reads it after that
                    warned_unread.update(late)
                    log.warning("claude pid=%d: %d message(s) from a person unread for more than %.0f s; "
                                "the agent still works", proc.pid, len(late), config.STEER_UNREAD_MAX)

            async def relay() -> None:
                nonlocal interrupt_requested
                while True:
                    kind, payload = await control.requests.get()
                    if proc.stdin.is_closing():
                        continue
                    try:
                        interrupt_requested = True
                        proc.stdin.write((json.dumps({
                            "type": "control_request",
                            "request_id": f"interrupt-{uuid.uuid4()}",
                            "request": {"subtype": "interrupt"},
                        }) + "\n").encode())
                        await proc.stdin.drain()
                    except (BrokenPipeError, ConnectionResetError, RuntimeError):
                        return

            async def hand_over(sent_before: float | None = None) -> None:
                """Pass held messages to Claude, which reads them at its next step."""
                if control is None or proc.stdin.is_closing():
                    return
                due = control.take_held(sent_before)
                for message_id, text in due:
                    proc.stdin.write(self._user_line(message_id, text))
                if due:
                    try:
                        await proc.stdin.drain()
                    except (BrokenPipeError, ConnectionResetError, RuntimeError):
                        pass

            async def hand_over_when_due() -> None:
                # Each message waits out its edit window, then goes to Claude at
                # once, so it's still read at the next step (handing it over only
                # when a step ends would be too late for that step).
                while True:
                    await asyncio.sleep(1)
                    await hand_over(time.monotonic() - config.STEER_HOLD)

            if control is not None:
                relay_task = asyncio.get_running_loop().create_task(relay())
                hold_task = asyncio.get_running_loop().create_task(hand_over_when_due())

            while True:
                # Checked after each line too: the CLI's keep_alive events can prevent a read timeout.
                now = time.monotonic()
                if holding and not closed_at and now - last_activity > config.BACKGROUND_WAIT_MAX:
                    log.warning("claude pid=%d: background tasks run, but no activity for %.1f h; closing input",
                                proc.pid, config.BACKGROUND_WAIT_MAX / 3600)
                    tasks_hang = True
                    close_stdin()
                check_unread(now)
                if closed_at and (tasks_hang or unread) and now - closed_at > _UNREAD_GRACE \
                        and proc.returncode is None:
                    # The bot gives the unread messages a turn of their own when this turn ends.
                    log.warning("claude pid=%d still runs %.0fs after its input closed (%d background task(s), "
                                "%d unread message(s)); ending it",
                                proc.pid, now - closed_at, len(background), len(unread))
                    ended = True
                    await kill_process_tree(proc)
                    break
                wait = _UNREAD_GRACE if (waiting_since or drained_since or closed_at or unread) \
                    else _STALL_WARN_INTERVAL
                line = await read_line(proc, wait)
                silent = silent + wait if line is None else 0.0
                if line is None:
                    if drained_since:
                        log.info("claude pid=%d: background tasks done and no further turn; closing input", proc.pid)
                        drained_since = None
                        holding = False
                        close_stdin()
                        continue
                    if waiting_since:
                        log.warning("claude pid=%d didn't pick up %d message(s) after its turn; "
                                    "ending it", proc.pid, len(unread))
                        waiting_since = None
                        close_stdin()
                        continue
                    if silent >= _STALL_WARN_INTERVAL:
                        log.warning(
                            "claude pid=%d silent for %.0fs (elapsed %.0fs, %d tools so far) "
                            "— subprocess has not exited; still waiting",
                            proc.pid, silent, time.monotonic() - started, tool_count,
                        )
                        silent = 0.0
                    continue
                if not line:
                    break
                line = line.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue

                etype = event.get("type")
                if etype != "keep_alive":
                    waiting_since = None
                if etype in ("assistant", "user", "result", "system"):
                    last_activity = time.monotonic()
                if (etype in ("assistant", "user") and not event.get("parent_tool_use_id")) or (
                        etype == "system" and (event.get("subtype") == "init" or event.get("status") == "compacting")):
                    main_idle_since = None  # the main agent works (again)
                if drained_since and (etype in ("assistant", "user", "result")
                                      or (etype == "system" and event.get("subtype") == "init")):
                    drained_since = None  # a further turn started: its result decides
                captured_session = event.get("session_id") or captured_session
                if captured_session and not announced_session:
                    announced_session = True
                    yield StreamEvent(kind="session", session_id=captured_session)
                if etype == "rate_limit_event":
                    info = event.get("rate_limit_info") or {}
                    if info.get("status") == "rejected":
                        windows = [w.get("resetsAt") for w in (info.get("unifiedWindows") or {}).values()
                                   if w.get("status") == "rejected" and w.get("resetsAt")]
                        limit_reset = float(max(windows) if windows else info.get("resetsAt") or 0) or None
                        limit_hit = True
                        log.warning("claude pid=%d: usage limit reached (%s), resets %s", proc.pid,
                                    info.get("rateLimitType"), limit_reset)
                    continue
                if etype == "system" and event.get("subtype") == "background_tasks_changed":
                    background = list(event.get("tasks") or [])
                    if holding:  # reported only after the reply: before it, the turn is still working
                        log.info("claude pid=%d: %d background task(s) running", proc.pid, len(background))
                        yield StreamEvent(kind="background", text=str(len(background)))
                    if not background and holding and not unread:
                        # Don't close input yet: a task notification turn can start new background tasks, and
                        # with input closed, the CLI stops them when that turn ends.
                        drained_since = time.monotonic()
                    elif background:
                        drained_since = None
                elif etype == "user" and event.get("isReplay"):
                    if event.get("uuid") == prompt_id:
                        prompt_unread = False
                    if event.get("uuid") in unread:
                        unread.discard(event["uuid"])
                        yield StreamEvent(kind="delivered", text=event["uuid"])
                elif etype == "system" and event.get("subtype") == "compact_boundary":
                    # /compact (the harness's context guard) or the CLI's own auto-compact ran.
                    meta = event.get("compact_metadata") or {}
                    prompt_unread = False
                    yield StreamEvent(kind="compacted",
                                      text=f"{int(meta.get('pre_tokens') or 0)} {int(meta.get('post_tokens') or 0)}")
                elif etype == "assistant" and not event.get("parent_tool_use_id"):
                    prompt_unread = False  # in case the CLI didn't replay it: Claude works on it now
                    if ctx := context_tokens((event.get("message") or {}).get("usage")):
                        yield StreamEvent(kind="context", text=str(ctx))
                    for block in (event.get("message") or {}).get("content") or []:
                        if block.get("type") == "text" and block.get("text"):
                            # Separate successive messages (text between tool calls).
                            text = ("\n\n" if final_text_parts else "") + block["text"]
                            final_text_parts.append(text)
                            yield StreamEvent(kind="text", text=text)
                        elif block.get("type") == "tool_use":
                            tool_count += 1
                            name = block.get("name") or "tool"
                            yield StreamEvent(kind="status", text=f"⚙️ tool #{tool_count}: {name}")
                elif etype == "result":
                    main_idle_since = time.monotonic()
                    if not interrupt_requested:
                        await hand_over()  # anything still held gets a further turn
                    log.info("claude pid=%d: result; %d background task(s), %d unread message(s)%s",
                             proc.pid, len(background), len(unread), "; prompt not read yet" if prompt_unread else "")
                    if interrupt_requested:
                        interrupted = True
                        close_stdin()
                    elif event.get("is_error"):
                        result_error = str(event.get("result") or event.get("subtype") or "claude error")
                        close_stdin()
                    elif background and not unread and not prompt_unread:
                        if not holding:
                            log.info("claude pid=%d: %d background task(s) running; input stays open",
                                     proc.pid, len(background))
                        holding = True
                        yield StreamEvent(kind="background", text=str(len(background)))
                        yield StreamEvent(kind="idle")  # the main agent's turn ended: only background runs
                    elif not unread and not prompt_unread:
                        holding = False
                        close_stdin()
                    else:
                        # A message (or the prompt) sent near the end hasn't been read yet;
                        # Claude answers it in a further turn on the same process.
                        waiting_since = time.monotonic()

            assert proc.stderr is not None
            stderr_data, returncode = await finish_process(proc)
            log.info(
                "claude pid=%d exited rc=%d after %.0fs (%d tools, %d reply chars)%s",
                proc.pid, returncode, time.monotonic() - started,
                tool_count, sum(len(p) for p in final_text_parts),
                " (interrupted)" if interrupted else "",
            )
            if stderr_data:
                log.debug("claude pid=%d stderr: %s", proc.pid, stderr_data.decode("utf-8", "replace")[-2000:])

            final_text = "".join(final_text_parts).strip()
            # Check provider errors, not ordinary assistant text about limits.
            stderr_text = stderr_data.decode("utf-8", "replace").strip()
            said = result_error or stderr_text
            if not interrupted and (limit_hit or limits.is_limit_text(said)):
                yield StreamEvent(kind="limit", text=(said or final_text or "usage limit reached")[-500:],
                                  session_id=captured_session,
                                  reset_at=limit_reset or limits.reset_from_text(said))
            elif interrupted:
                yield StreamEvent(kind="interrupted", text=final_text, session_id=captured_session)
            elif (returncode != 0 and not ended) or result_error:
                err = result_error or stderr_data.decode("utf-8", "replace").strip()
                yield StreamEvent(
                    kind="error",
                    text=(err or f"claude exited with code {returncode}")[-1500:],
                    session_id=captured_session,
                )
            else:
                yield StreamEvent(kind="done", text=final_text, session_id=captured_session)
        finally:
            for task in (relay_task, hold_task):
                if task is not None:
                    task.cancel()
            # Cut short (or the harness gave up on the turn): stop the CLI.
            await kill_process_tree(proc)
