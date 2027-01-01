"""Discord user messages that the agent already got, kept across restarts (#2404).

The catch-up after a restart or a gateway reconnect reads the channel history after the
channel's last_message_id. That marker moves when a turn ends and when the agent reads a
person's message in a running turn, so it can be behind: the message of the running turn and
unread messages sent into that turn come after it. Without this record, each reconnect queued those messages again as new turns.

A message is recorded when its turn starts or when the agent reads it in a running turn.
The catch-up skips recorded messages. The record keeps the newest KEEP ids per channel.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path

from . import config

log = logging.getLogger("discord_agent")

PATH: Path = config.DATA_DIR / "delivered_messages.json"
KEEP = 500

_cache: dict[str, list[str]] | None = None
_cache_path: Path | None = None


def _load() -> dict[str, list[str]]:
    global _cache, _cache_path
    if _cache is not None and _cache_path == PATH:
        return _cache
    data: dict[str, list[str]] = {}
    try:
        raw = json.loads(PATH.read_text())
        if isinstance(raw, dict):
            data = {str(k): [str(i) for i in v] for k, v in raw.items() if isinstance(v, list)}
    except FileNotFoundError:
        pass
    except Exception:
        log.warning("delivered-message record %s is unreadable; starting a new one", PATH)
    _cache, _cache_path = data, PATH
    return data


def _save(data: dict[str, list[str]]) -> None:
    try:
        PATH.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=PATH.parent, suffix=".json")
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, PATH)
    except OSError:
        log.exception("cannot save the delivered-message record %s", PATH)


def add(channel_id: int, message_id: int | str) -> None:
    """Record that the agent got this Discord message."""
    data = _load()
    ids = data.setdefault(str(channel_id), [])
    mid = str(message_id)
    if mid in ids:
        return
    ids.append(mid)
    del ids[:-KEEP]
    _save(data)


def newest(channel_id: int) -> int:
    """The newest Discord message of this channel that the agent got; 0 when none is recorded."""
    return max((int(i) for i in _load().get(str(channel_id), []) if i.isdigit()), default=0)


def seen(channel_id: int, message_id: int | str) -> bool:
    """The agent already got this Discord message (in this process or before a restart)."""
    return str(message_id) in _load().get(str(channel_id), [])
