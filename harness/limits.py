"""Usage limits: account reset state and turns that need a resume.

The Claude CLI reports rejected limits in its stream or error result. The provider
turns them into a "limit" event with any supplied reset time. This module keeps
the account-wide gate in data/usage_limit.json. With no secondary model, it also
records cut-off channels and resumes them after the reset. With a secondary, the
bot records only the gate and runs the request on that secondary instead.

The gate ends RESUME_AFTER seconds after the reported reset. If the reset time is
unknown, it ends RETRY_UNKNOWN seconds after the failure.

Other providers (kimi) have their own gate per provider (hit_provider). A turn that
such a limit cut off is recorded with its provider and resumes after that provider's
reset (due).

An expired provider sign-in is not a limit (#1371): no reset ends it, a person must sign in
again. hit_auth records it per provider, and signed_out() tells that the provider's turns
fail now. A successful turn or a /login clears it (clear_auth). It also ends AUTH_RETRY
after the last failure, so that one turn tries the provider again (a sign-in in a terminal
on the machine does not tell the harness).
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta

from . import config

PATH = config.DATA_DIR / "usage_limit.json"
RESUME_AFTER = 60  # seconds after the reset
RETRY_UNKNOWN = 30 * 60  # wait this long when the reset time is unknown
PREVIEW = 600
AUTH_RETRY = 2 * 3600  # an expired sign-in stops dispatches this long; then one turn tries again

_EPOCH = re.compile(r"limit reached\s*\|\s*(\d{10})", re.IGNORECASE)
_CLOCK = re.compile(r"resets\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*([ap]m)\b", re.IGNORECASE)
_LIMIT_TEXT = re.compile(r"usage limit reached|hit your (?:usage |session |weekly )?limit|limit reached\s*\|"
                         r"|(?:out of|ran out of) (?:extra )?(?:usage|tokens|credits)|no tokens remaining"
                         r"|(?:token|credit) (?:usage )?limit reached|tokens? (?:are )?(?:exhausted|depleted)"
                         r"|insufficient (?:credits|balance)|credit balance (?:is )?too low", re.IGNORECASE)


def reset_from_text(text: str, now: float | None = None) -> float | None:
    """The reset time a limit message names, as a unix time (None if it names none)."""
    m = _EPOCH.search(text or "")
    if m:
        return float(m.group(1))
    m = _CLOCK.search(text or "")
    if not m:
        return None
    hour = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "pm" else 0)
    base = datetime.fromtimestamp(now or time.time())
    at = base.replace(hour=hour, minute=int(m.group(2) or 0), second=0, microsecond=0)
    if at.timestamp() <= base.timestamp():
        at += timedelta(days=1)
    return at.timestamp()


def is_limit_text(text: str) -> bool:
    return bool(_LIMIT_TEXT.search(text or ""))


# An error that says the provider CLI is not signed in: each turn fails until a person signs in again.
# 12-11 arcade-rtx5070 (#1371): "Failed to authenticate: this login reached its time limit and cannot be
# renewed. Run `claude auth login` to sign in again, ..."
_AUTH_TEXT = re.compile(r"failed to authenticate|claude auth login|not logged in|please run /login"
                        r"|invalid api key|oauth token (?:has )?expired|authentication_error"
                        r"|login (?:has )?expired|cannot be renewed", re.IGNORECASE)


def is_auth_text(text: str) -> bool:
    return bool(_AUTH_TEXT.search(text or ""))


def hit_auth(provider: str, text: str, now: float | None = None) -> bool:
    """Record that the provider's sign-in failed. True if this is a new failure (it was signed in)."""
    now = now or time.time()
    data = _load()
    auth = data.setdefault("auth", {})
    old = auth.get(provider) or {}
    new = not old or now - old.get("at", 0) >= AUTH_RETRY
    auth[provider] = {"since": now if new else old.get("since", now), "at": now, "text": (text or "")[:300]}
    _save(data)
    return new


def clear_auth(provider: str) -> bool:
    """A turn of the provider worked, or /login signed it in. True if a sign-in failure was recorded."""
    data = _load()
    if provider not in (data.get("auth") or {}):
        return False
    data["auth"].pop(provider)
    _save(data)
    return True


def clear_gate(provider: str) -> bool:
    """A sign-in renewed the provider: forget its usage gate (Claude: the account gate and the model
    limits), so its turns try the provider again at once (#1779). The cut-off turns stay recorded:
    they are due now. True if a gate was recorded."""
    data = _load()
    if provider == "claude":
        found = bool(data.get("resume_at") or data.get("models"))
        for key in ("resume_at", "known", "models"):
            data.pop(key, None)
    else:
        found = (data.get("providers") or {}).pop(provider, None) is not None
    if found:
        _save(data)
    return found


def offered(provider: str) -> str | None:
    """The event (login_offer.event_key) for which a sign-in was last offered for this provider."""
    return (_load().get("offers") or {}).get(provider)


def set_offered(provider: str, key: str) -> None:
    data = _load()
    data.setdefault("offers", {})[provider] = key
    _save(data)


def signed_out(provider: str, now: float | None = None) -> dict | None:
    """The provider's sign-in failure ({"since", "at", "text"}) while it holds (AUTH_RETRY after the last one)."""
    rec = (_load().get("auth") or {}).get(provider)
    if not rec or (now or time.time()) - rec.get("at", 0) >= AUTH_RETRY:
        return None
    return rec


def _load() -> dict:
    try:
        return json.loads(PATH.read_text())
    except (OSError, ValueError):
        return {}


def _save(data: dict) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(PATH)


def hit(reset_at: float | None, channel_id: int, instance: str, prompt: str,
        message_id: int | None = None, now: float | None = None, record: bool = True,
        provider: str = "claude") -> float:
    """Record a provider's gate (Claude: the account gate) and, by default, a turn to resume after it."""
    now = now or time.time()
    if provider != "claude":
        at = hit_provider(provider, reset_at, now)
        if record:
            hold(channel_id, instance, prompt, message_id, provider, now)
        return at
    data = _load()
    current = data.get("resume_at", 0) if data.get("resume_at", 0) > now else 0
    if reset_at:  # the account's reset time: it wins over a guess
        data["resume_at"] = reset_at + RESUME_AFTER
        data["known"] = True
    elif not current:
        data["resume_at"], data["known"] = now + RETRY_UNKNOWN, False
    if record:
        data.setdefault("channels", {})[str(channel_id)] = {
            "instance": instance, "started": now, "message_id": message_id, "prompt": prompt[:PREVIEW]}
    _save(data)
    return data["resume_at"]


def hold(channel_id: int, instance: str, prompt: str, message_id: int | None = None,
         provider: str = "claude", now: float | None = None) -> None:
    """Record a turn to resume when the provider's gate ends; no gate changes."""
    data = _load()
    data.setdefault("channels", {})[str(channel_id)] = {
        "instance": instance, "started": now or time.time(), "message_id": message_id,
        "prompt": prompt[:PREVIEW], "provider": provider}
    _save(data)


def hit_provider(provider: str, reset_at: float | None, now: float | None = None) -> float:
    """Record that a provider other than Claude (kimi) hit its usage limit; returns when it may run again."""
    now = now or time.time()
    data = _load()
    at = reset_at + RESUME_AFTER if reset_at else now + RETRY_UNKNOWN
    data.setdefault("providers", {})[provider] = {"resume_at": at, "known": bool(reset_at)}
    _save(data)
    return at


def provider_resume_at(provider: str, now: float | None = None) -> float | None:
    """When turns on this provider may run again, if they must wait now (Claude: the account gate)."""
    if provider == "claude":
        return resume_at(now)
    rec = (_load().get("providers") or {}).get(provider) or {}
    at = rec.get("resume_at")
    return at if at and at > (now or time.time()) else None


def hit_model(model: str, reset_at: float | None, now: float | None = None) -> float:
    """Record that one Claude model hit its usage limit; returns when it may run again.

    The account gate (hit) is set only when every model of the instance's chain is limited
    (see coordinator.claude_model)."""
    now = now or time.time()
    data = _load()
    at = reset_at + RESUME_AFTER if reset_at else now + RETRY_UNKNOWN
    data.setdefault("models", {})[model] = {"resume_at": at, "known": bool(reset_at)}
    _save(data)
    return at


def model_resume_at(model: str, now: float | None = None) -> float | None:
    """When this Claude model may run again, if it must wait now."""
    rec = (_load().get("models") or {}).get(model) or {}
    at = rec.get("resume_at")
    return at if at and at > (now or time.time()) else None


def model_reset_at(model: str) -> float | None:
    """When this Claude model's last recorded limit ended or ends (None: no limit recorded)."""
    rec = (_load().get("models") or {}).get(model) or {}
    return rec.get("resume_at") or None


def resume_at(now: float | None = None) -> float | None:
    """When Claude turns may run again, if they must wait now."""
    at = _load().get("resume_at")
    return at if at and at > (now or time.time()) else None


def gate(now: float | None = None) -> dict | None:
    """The account gate, if Claude turns must wait now: {"resume_at", "known"}."""
    data = _load()
    at = data.get("resume_at")
    if not at or at <= (now or time.time()):
        return None
    return {"resume_at": at, "known": bool(data.get("known"))}


def take(channel_id: int | None = None, clear_gate: bool = True) -> dict[int, dict]:
    """The cut-off turns to resume (all, or one channel's), and forget them."""
    data = _load()
    chans = data.get("channels", {})
    if channel_id is None:
        out, data["channels"] = chans, {}
    else:
        rec = chans.pop(str(channel_id), None)
        out = {str(channel_id): rec} if rec else {}
    if clear_gate and not data.get("channels"):
        data.pop("resume_at", None)
        data.pop("known", None)
    _save(data)
    return {int(k): v for k, v in out.items()}


def _record_wait(record: dict | None, now: float | None = None) -> float | None:
    """When a recorded turn may resume (None: now)."""
    return provider_resume_at((record or {}).get("provider") or "claude", now)


def due(now: float | None = None) -> dict[int, dict]:
    """The cut-off turns whose provider's gate has ended, and forget them."""
    data = _load()
    chans = data.get("channels", {})
    ready = [k for k, rec in chans.items() if _record_wait(rec, now) is None]
    if not ready:
        return {}
    return {k: v for c in ready for k, v in take(int(c), clear_gate=False).items()}


def next_due(now: float | None = None) -> float | None:
    """When the next cut-off turn may resume (None: none waits, or one may run now)."""
    waits = [_record_wait(rec, now) for rec in (_load().get("channels") or {}).values()]
    return None if not waits or None in waits else min(waits)


def provider_label(provider: str | None) -> str:
    return "Claude" if (provider or "claude") == "claude" else provider


def prompt(record: dict) -> str:
    started = time.strftime("%H:%M", time.localtime(record.get("started") or 0))
    return (
        f"[usage limit] The {provider_label(record.get('provider'))} usage limit stopped your last turn at "
        f"{started}. The limit has reset "
        "now. Your session is kept, so you remember the work. Check the state of the work (wl status and "
        "your claims, files, git, background jobs), then continue it where it stopped. Re-claim work "
        "items that dropped. If the work was already finished, say so in one line.\n\n"
        f"The request of the stopped turn was:\n{(record.get('prompt') or '').strip()}"
    )


def pending() -> bool:
    """Are there cut-off turns waiting to resume?"""
    return bool(_load().get("channels"))
