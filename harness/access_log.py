"""An aiohttp access logger that never writes a secret: no query string (old links had
?token=...) and no path part that looks like a token (the dashboard's secret path).

    web.AppRunner(app, access_log_class=RedactingAccessLogger)
"""

from __future__ import annotations

import re

from aiohttp.abc import AbstractAccessLogger

SECRET_PART = re.compile(r"^[A-Za-z0-9_\-]{20,}$")  # secrets.token_urlsafe(24) gives 32 such characters


def redact(path: str) -> str:
    """The path without its query string, each token-like part replaced by <redacted>."""
    path = path.split("?", 1)[0]
    return "/".join("<redacted>" if SECRET_PART.match(part) else part for part in path.split("/"))


class RedactingAccessLogger(AbstractAccessLogger):
    def log(self, request, response, time: float) -> None:
        self.logger.info('%s "%s %s" %s %.3fs', request.remote, request.method, redact(request.path),
                         response.status, time)
