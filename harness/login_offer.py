"""Offer a subscription sign-in before a provider's turns fall back (#1779).

When a provider that /login supports (logins.PROVIDERS) reaches its usage limit or is
signed out, the bot posts one sign-in offer in Discord and the turn waits up to
LOGIN_BEFORE_FALLBACK_S seconds for it. Turns of other channels that need the same
provider meanwhile wait on the same offer, and no second message is posted.

- A sign-in (/login, or the offer's buttons) calls signed_in(): it clears the provider's
  usage gate and sign-in failure, and the waiting turns run on the provider again.
- No sign-in in time: the turns fall back as before (secondary, or the sign-in notice).

One offer per provider and event: the event is the gate's end time (limit) or the time the
sign-in failure started (auth). An event already offered is not offered again, also after a
restart (data/usage_limit.json "offers").
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from . import config, limits, logins

log = logging.getLogger("harness.login_offer")


@dataclass
class Offer:
    provider: str
    kind: str  # "limit" or "auth"
    key: str
    deadline: float
    done: asyncio.Event = field(default_factory=asyncio.Event)
    message: object | None = None  # the Discord message of the offer
    signed_in: bool = False
    closed: bool = False  # the outcome is shown in the message


_open: dict[str, Offer] = {}


def grace() -> float:
    return max(0.0, float(config.LOGIN_BEFORE_FALLBACK_S))


def supported(provider: str) -> bool:
    return provider in logins.PROVIDERS


def event_key(provider: str, kind: str) -> str:
    if kind == "auth":
        rec = limits.signed_out(provider)
        return f"auth:{int(rec['since'])}" if rec else "auth"
    at = limits.provider_resume_at(provider)
    return f"limit:{int(at)}" if at else "limit"


def open_offer(provider: str) -> Offer | None:
    """The provider's offer while turns wait for it."""
    offer = _open.get(provider)
    return offer if offer and not offer.done.is_set() and offer.deadline > time.time() else None


def would_offer(provider: str, kind: str) -> bool:
    """offer() would give an offer to wait for now."""
    if grace() <= 0 or not supported(provider):
        return False
    return open_offer(provider) is not None or limits.offered(provider) != event_key(provider, kind)


async def offer(provider: str, kind: str, post: Callable[[Offer], Awaitable[object]] | None = None) -> Offer | None:
    """The provider's open offer, or a new one for this event (post sends its message once).

    None: no offer (LOGIN_BEFORE_FALLBACK_S is 0, /login does not support the provider, or
    this event was offered already)."""
    if (current := open_offer(provider)) is not None:
        return current
    if not would_offer(provider, kind):
        return None
    key = event_key(provider, kind)
    limits.set_offered(provider, key)
    new = Offer(provider, kind, key, time.time() + grace())
    _open[provider] = new
    log.info("%s %s: sign-in offered; turns wait %.0f s before the fallback", provider, kind, grace())
    if post is not None:
        try:
            new.message = await post(new)
        except Exception:
            log.exception("posting the %s sign-in offer failed", provider)
    return new


async def wait(offer: Offer) -> bool:
    """Wait for a sign-in until the offer's deadline. True if the provider was signed in."""
    remaining = offer.deadline - time.time()
    if remaining > 0 and not offer.done.is_set():
        try:
            await asyncio.wait_for(offer.done.wait(), remaining)
        except asyncio.TimeoutError:
            pass
    if not offer.done.is_set():
        offer.done.set()  # timed out: the turns fall back
        log.info("%s %s: no sign-in in time; falling back", offer.provider, offer.kind)
    if _open.get(offer.provider) is offer:
        _open.pop(offer.provider)
    return offer.signed_in


def signed_in(provider: str) -> Offer | None:
    """A sign-in of the provider worked: clear its usage gate and sign-in failure, and wake the
    turns that wait for it. Returns the offer they waited on (None: none waited)."""
    gate = limits.clear_gate(provider)
    auth = limits.clear_auth(provider)
    if gate or auth:
        log.info("%s signed in: %s cleared; its agents use it again", provider,
                 " and ".join(w for w, on in (("usage gate", gate), ("sign-in failure", auth)) if on))
    current = _open.pop(provider, None)
    if current is not None and not current.done.is_set():
        current.signed_in = True
        current.done.set()
        return current
    return None
