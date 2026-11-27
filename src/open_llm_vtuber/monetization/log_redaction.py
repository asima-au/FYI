"""Keep login tokens out of server logs.

Browsers can only send the WebSocket login token in the URL (?token=...), and
uvicorn logs request paths with their query string. This filter rewrites those
log lines before any handler writes them.
"""

from __future__ import annotations

import logging
import re

_TOKEN_RE = re.compile(r"(?i)\b(token=)[^&\s\"']+")
UVICORN_LOGGERS = ("uvicorn.access", "uvicorn.error")


def redact(text: str) -> str:
    return _TOKEN_RE.sub(r"\1REDACTED", text)


def _clean(value):
    return redact(value) if isinstance(value, str) else value


class TokenRedactingFilter(logging.Filter):
    """Redact the message and each argument in place.

    The arguments must keep their shape: uvicorn's access formatter unpacks
    record.args as (client, method, path, http_version, status).
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = _clean(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_clean(a) for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: _clean(v) for k, v in record.args.items()}
        return True


def install_log_redaction() -> None:
    """Attach the filter to uvicorn's loggers. Safe to call more than once."""
    for name in UVICORN_LOGGERS:
        logger = logging.getLogger(name)
        if not any(isinstance(f, TokenRedactingFilter) for f in logger.filters):
            logger.addFilter(TokenRedactingFilter())
