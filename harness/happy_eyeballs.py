"""Happy eyeballs (RFC 8305, simple form) for socket.create_connection: a dead IPv6 path costs 0.25 s, not minutes.

Since 12-14 the IPv6 path of 28palomas is dead (placeframe #1596): the router still announces an IPv6 route, so
the resolver gives the IPv6 addresses of Google first, but no IPv6 connection completes. Python has no happy
eyeballs: socket.create_connection tries each address in turn for the whole timeout. gmail.googleapis.com has
8 IPv6 addresses, so one `gmail draft` waited minutes before it used IPv4 (placeframe #1627: the access email
draft came 2-8 minutes after the approval).

install() replaces socket.create_connection (urllib, http.client use it) with a version that, when the host has
addresses of more than one family, starts a connect to the next address (the families take turns) each DELAY_S
or at once when one fails, and keeps the first connection that completes. The caller's timeout limits the whole
race. When IPv6 works it wins the race (it starts first), as before. A host with one family is connected as
before. Standard library only.
"""
from __future__ import annotations

import errno
import selectors
import socket
import time

DELAY_S = 0.25  # RFC 8305 "Connection Attempt Delay"
_original = socket.create_connection


def create_connection(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None, *, all_errors=False):
    host, port = address[:2]
    try:
        infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    except OSError:
        infos = []
    if len({i[0] for i in infos}) < 2:
        return _original(address, timeout, source_address, all_errors=all_errors)
    return race(infos, timeout, source_address)


def interleave(infos: list) -> list:
    """The addresses with the families taking turns, the first family of the resolver first (RFC 8305 4)."""
    fams: dict[int, list] = {}
    for i in infos:
        fams.setdefault(i[0], []).append(i)
    lists = list(fams.values())
    out = []
    while any(lists):
        for lst in lists:
            if lst:
                out.append(lst.pop(0))
    return out


def race(infos: list, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None, delay: float = DELAY_S):
    """Connect to the first of infos (getaddrinfo tuples) that answers; a new attempt each `delay` s."""
    full = socket.getdefaulttimeout() if timeout is socket._GLOBAL_DEFAULT_TIMEOUT else timeout
    end = None if full is None else time.monotonic() + full
    todo = interleave(infos)
    sel = selectors.DefaultSelector()
    errors: list[OSError] = []
    next_start = time.monotonic()
    try:
        while todo or sel.get_map():
            now = time.monotonic()
            if end is not None and now >= end:
                raise TimeoutError("timed out")
            if todo and (now >= next_start or not sel.get_map()):
                fam, typ, proto, _, sa = todo.pop(0)
                try:
                    s = socket.socket(fam, typ, proto)
                except OSError as e:
                    errors.append(e)
                    continue
                try:
                    s.setblocking(False)
                    if source_address:
                        s.bind(source_address)
                    err = s.connect_ex(sa)
                    if err not in (0, errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY):
                        raise OSError(err, errno.errorcode.get(err, str(err)))
                except OSError as e:
                    s.close()
                    errors.append(e)
                    next_start = time.monotonic()  # a failure starts the next address at once
                    continue
                sel.register(s, selectors.EVENT_WRITE)
                next_start = time.monotonic() + delay
                continue
            waits = [] if end is None else [end - now]
            if todo:
                waits.append(max(0.0, next_start - now))
            for key, _ in sel.select(min(waits) if waits else None):
                s = key.fileobj
                err = s.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                sel.unregister(s)
                if err:
                    s.close()
                    errors.append(OSError(err, errno.errorcode.get(err, str(err))))
                    next_start = time.monotonic()
                    continue
                s.settimeout(full)
                for other in list(sel.get_map().values()):
                    sel.unregister(other.fileobj)
                    other.fileobj.close()
                return s
        raise errors[-1] if errors else OSError("no address to connect to")
    finally:
        for key in list(sel.get_map().values()):
            key.fileobj.close()
        sel.close()


def install() -> None:
    """socket.create_connection = create_connection (idempotent)."""
    socket.create_connection = create_connection
