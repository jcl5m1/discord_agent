"""Kimi Code CLI provider: drives `kimi -p` (print mode) as a subprocess.

Each Discord message is one `kimi -p` invocation; resuming a previous instance
means adding `--session <id>`. Kimi's own session store (under
~/.kimi-code/sessions/) is what makes instances survive harness restarts.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
import time
import tomllib
from datetime import datetime
from pathlib import Path
from typing import AsyncIterator

from .. import config, limits, nonraw
from .base import (
    STREAM_LIMIT, AgentProvider, agent_label, spawn_agent, finish_process, kill_process_tree, read_line, register,
    relay_interrupts, cli_cmd, cli_path, SessionInfo, StreamEvent, TurnControl,
)

log = logging.getLogger("discord_agent.kimi")

# Emit a warning when the CLI produces no stdout for this long; the turn keeps
# waiting — the warning exists so a hung subprocess is visible in the logs.
_STALL_WARN_INTERVAL = 300.0  # seconds


def _load_models() -> dict[str, str]:
    """Short alias -> kimi model key, from the [models.*] tables in config.toml.

    "kimi-code/k3" is offered as "k3"; the full key is what `--model` takes. With the non-raw user (#1431)
    the launcher reads that user's config.toml and gives the keys only.
    """
    if nonraw.applies("kimi"):
        return {key.rsplit("/", 1)[-1]: key for key in nonraw.query("kimi-models", [], ttl=300)}
    try:
        with open(config.KIMI_CONFIG, "rb") as f:
            keys = tomllib.load(f).get("models", {})
    except (OSError, tomllib.TOMLDecodeError) as e:
        log.warning("could not read kimi models from %s: %s", config.KIMI_CONFIG, e)
        return {}
    return {key.rsplit("/", 1)[-1]: key for key in keys}


def list_sessions(root: Path) -> list[SessionInfo]:
    """Sessions under kimi's store: <root>/<workspace>/<session_id>/state.json."""
    found = []
    for state in root.glob("*/session_*/state.json"):
        try:
            data = json.loads(state.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("archived") or not data.get("cwd"):
            continue
        found.append(SessionInfo(
            id=data.get("id") or state.parent.name,
            workdir=os.path.normpath(data["cwd"]),
            title=data.get("title") or "",
            updated=(data.get("updatedAt") or 0) / 1000,
        ))
    return sorted(found, key=lambda s: s.updated, reverse=True)


def sessions_from(items: list) -> list[SessionInfo]:
    """SessionInfo from the launcher's kimi-sessions list (the fields of state.json, as list_sessions)."""
    found = []
    for d in items if isinstance(items, list) else []:
        if not isinstance(d, dict) or d.get("archived") or not d.get("cwd") or not d.get("id"):
            continue
        found.append(SessionInfo(id=str(d["id"]), workdir=os.path.normpath(str(d["cwd"])),
                                 title=str(d.get("title") or ""), updated=(d.get("updatedAt") or 0) / 1000))
    return sorted(found, key=lambda s: s.updated, reverse=True)


# Kimi refuses to open a session another kimi process holds.
_IN_USE = "in use by another"
_IN_USE_HINT = (
    "\n\nAnother Kimi process (a terminal window, or an agent that launched kimi "
    "itself) has this session open. Close it, then send your message again."
)


_TOKEN_LINE = re.compile(r"Token:\s+(\S+)")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


async def _read_token(proc: asyncio.subprocess.Process) -> str:
    """Read `kimi web` startup output until it prints its bearer token."""
    assert proc.stdout is not None
    seen = []
    while line := await proc.stdout.readline():
        text = _ANSI.sub("", line.decode("utf-8", "replace"))
        seen.append(text)
        if match := _TOKEN_LINE.search(text):
            return match.group(1)
    raise RuntimeError("kimi web exited before printing a token:\n" + "".join(seen)[-800:])


def _format_usage(data: dict) -> str:
    quota = data.get("quota") or {}
    labels = {"limit5h": "5-hour window", "limit7d": "Weekly"}
    lines = []
    for key, entry in (quota.get("usages") or {}).items():
        resets = entry.get("resetAt") or "?"
        pct = 100 * (entry.get("usedRatio") or 0)
        lines.append(f"{labels.get(key, key)}: {pct:.1f}% used, resets {resets}")
    if quota.get("extraUsage"):
        lines.append(f"Extra usage: {quota['extraUsage']}")
    return "\n".join(lines) or f"no quota data ({data.get('kind', 'unknown')})"


def _parse_time(value) -> float | None:
    """A reset time from the usage API (ISO 8601, or unix seconds) as a unix time."""
    if isinstance(value, (int, float)):
        return float(value) if value > 0 else None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def full_window(data: dict) -> tuple[str, float | None] | None:
    """(label, reset time) of a usage window at 100 %, or None when none is full.

    With more than one full window, the one that resets last wins: turns wait for it."""
    labels = {"limit5h": "5-hour", "limit7d": "weekly"}
    full = []
    for key, entry in ((data.get("quota") or {}).get("usages") or {}).items():
        if (entry.get("usedRatio") or 0) >= 0.9995:
            full.append((labels.get(key, key), _parse_time(entry.get("resetAt"))))
    if not full:
        return None
    return max(full, key=lambda f: f[1] or 0)


def limit_text(label: str, reset_at: float | None) -> str:
    when = time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(reset_at)) if reset_at else "at an unknown time"
    return f"kimi {label} limit reached, resets {when}"


# kimi 2.9 fails a prompt with this text (and no reason) when the account is out of quota.
_FAILED_TURN = "Prompt turn ended with reason: failed"
USAGE_CHECK_TIMEOUT = 15.0  # seconds: the usage check after a failed turn
USAGE_CACHE = 300.0  # seconds a usage answer stays valid for that check
_usage_cache: tuple[float, dict] | None = None


@register("kimi")
class KimiProvider(AgentProvider):
    default_model = config.KIMI_MODEL

    @property
    def models(self) -> dict[str, str]:  # re-read so new kimi models show up live
        return _load_models()

    def sessions(self) -> list[SessionInfo]:
        if nonraw.applies("kimi"):  # #1431: the store is the non-raw user's; the launcher lists it
            return sessions_from(nonraw.query("kimi-sessions", []))
        return list_sessions(Path(config.KIMI_CONFIG).parent / "sessions")

    async def usage(self) -> str:
        return _format_usage(await self.usage_data())

    async def limit_check(self) -> tuple[str, float | None] | None:
        """A full usage window (label, reset time), from a cached or quick usage answer.

        None when no window is full or usage can't be read in USAGE_CHECK_TIMEOUT seconds."""
        global _usage_cache
        now = time.monotonic()
        if _usage_cache is None or now - _usage_cache[0] > USAGE_CACHE:
            try:
                data = await asyncio.wait_for(self.usage_data(), USAGE_CHECK_TIMEOUT)
            except Exception as e:  # noqa: BLE001 - no answer means no limit is known
                log.warning("kimi usage check after a failed turn failed: %s", str(e)[:300])
                return None
            _usage_cache = (now, data)
        return full_window(_usage_cache[1])

    async def usage_data(self) -> dict:
        """Quota from kimi's local web server, the only place the CLI exposes it.

        A throwaway `kimi web` is started on a free loopback port, asked for
        /api/v1/oauth/usage with the bearer token it prints, then stopped.
        """
        import aiohttp

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        run_id = nonraw.new_run_id() if nonraw.applies("kimi") else None
        proc = await asyncio.create_subprocess_exec(
            *cli_cmd("kimi", "web", "--no-open", "--port", str(port), run_id=run_id),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        try:
            token = await asyncio.wait_for(_read_token(proc), timeout=30)
            async with aiohttp.ClientSession() as http:
                async with http.get(
                    f"http://127.0.0.1:{port}/api/v1/oauth/usage",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as resp:
                    body = await resp.json(content_type=None)
        finally:
            if run_id and proc.returncode is None:  # #1431: kimi web runs as the non-raw user
                await asyncio.to_thread(nonraw.signal_run, run_id, "TERM")
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except asyncio.TimeoutError:
                    proc.kill()
        if body.get("code") != 0:
            raise RuntimeError(f"kimi usage request failed: {body.get('msg')}")
        return body.get("data") or {}

    def _build_cmd(self, prompt: str, session_id: str | None, model: str | None) -> list[str]:
        cmd = [cli_path("kimi")]
        if session_id:
            cmd += ["--session", session_id]
        model = self.resolve_model(model)
        if model:
            cmd += ["--model", model]
        cmd += ["-p", prompt, "--output-format", "stream-json"]
        return cmd

    supports_graceful_interrupt = True

    def _newest_session(self, workdir: str, since: float) -> str | None:
        """The session kimi saved most recently for workdir, if saved since `since`."""
        here = os.path.realpath(workdir)
        found = [s for s in self.sessions()
                 if os.path.realpath(s.workdir) == here and s.updated >= since - 5]
        return max(found, key=lambda s: s.updated).id if found else None

    async def run_turn(
        self,
        workdir: str,
        prompt: str,
        session_id: str | None = None,
        model: str | None = None,
        control: TurnControl | None = None,
        env: dict[str, str] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        cmd = self._build_cmd(prompt, session_id, model)
        os.makedirs(workdir, exist_ok=True)  # agent workdirs are created on demand
        started = time.monotonic()
        wall_start = time.time()
        try:
            proc = await spawn_agent(
                cmd,
                label=agent_label(workdir, env),
                cli="kimi",
                cwd=workdir,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=STREAM_LIMIT,
                env={**os.environ, **env} if env else None,
            )
        except nonraw.NonrawRefused as e:  # #1431: never as this user
            yield StreamEvent(kind="error", text=str(e))
            return
        interrupt_state: dict = {}
        relay_task = (
            asyncio.get_running_loop().create_task(relay_interrupts(control, proc, interrupt_state))
            if control is not None else None
        )
        try:
            log.info(
                "spawned kimi pid=%d model=%s session=%s workdir=%s",
                proc.pid, self.resolve_model(model) or "cli-default",
                session_id or "new", workdir,
            )
            final_text_parts: list[str] = []
            captured_session: str | None = None
            announced_session = False
            tool_count = 0

            assert proc.stdout is not None
            while True:
                line = await read_line(proc, _STALL_WARN_INTERVAL)
                if line is None:
                    log.warning(
                        "kimi pid=%d silent for %.0fs (elapsed %.0fs, %d tools so far) "
                        "— subprocess has not exited; still waiting",
                        proc.pid, _STALL_WARN_INTERVAL,
                        time.monotonic() - started, tool_count,
                    )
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

                role = event.get("role")
                if role == "assistant":
                    text = event.get("content") or ""
                    if text:
                        final_text_parts.append(text)
                        yield StreamEvent(kind="text", text=text)
                elif role == "tool":
                    tool_count += 1
                    name = event.get("name") or "tool"
                    yield StreamEvent(kind="status", text=f"⚙️ tool #{tool_count}: {name}")
                elif role == "meta":
                    if event.get("type") == "session.resume_hint":
                        captured_session = event.get("session_id") or captured_session
                        if captured_session and not announced_session:
                            announced_session = True
                            yield StreamEvent(kind="session", session_id=captured_session)

            assert proc.stderr is not None
            stderr_data, returncode = await finish_process(proc)
            log.info(
                "kimi pid=%d exited rc=%d after %.0fs (%d tools, %d reply chars)",
                proc.pid, returncode, time.monotonic() - started,
                tool_count, sum(len(p) for p in final_text_parts),
            )
            if stderr_data:
                log.debug("kimi pid=%d stderr: %s", proc.pid, stderr_data.decode("utf-8", "replace")[-2000:])

            final_text = "".join(final_text_parts).strip()
            if interrupt_state.get("interrupted"):
                # kimi doesn't print the session's resume hint when interrupted;
                # for a new session, take the one it just saved for this folder.
                sid = captured_session or session_id or self._newest_session(workdir, since=wall_start)
                yield StreamEvent(kind="interrupted", text=final_text, session_id=sid)
            elif returncode != 0:
                err = stderr_data.decode("utf-8", "replace").strip()
                text = (err or f"kimi exited with code {returncode}")[-1500:]
                if _IN_USE in text:
                    text += _IN_USE_HINT
                # kimi says nothing about its quota when it fails for one: a failure
                # before any output (or one that names a limit) asks the usage API.
                early = not final_text and tool_count == 0
                full = None
                if _IN_USE not in text and (early or _FAILED_TURN in text or limits.is_limit_text(text)):
                    full = await self.limit_check()
                    if full is None and limits.is_limit_text(text):
                        full = ("usage", limits.reset_from_text(text))
                if full is not None:
                    label, reset_at = full
                    log.warning("kimi pid=%d: %s usage window full (resets %s): %s",
                                proc.pid, label, reset_at, text[:300])
                    yield StreamEvent(kind="limit", text=limit_text(label, reset_at),
                                      session_id=captured_session or session_id, reset_at=reset_at)
                else:
                    yield StreamEvent(kind="error", text=text)
            else:
                yield StreamEvent(kind="done", text=final_text, session_id=captured_session)
        finally:
            if relay_task is not None:
                relay_task.cancel()
            # Cut short (or the harness gave up on the turn): stop the CLI.
            await kill_process_tree(proc)
