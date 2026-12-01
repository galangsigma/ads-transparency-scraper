"""Structured JSON logging to stderr."""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone

log = logging.getLogger("adscraper")


class JsonFormatter(logging.Formatter):
    """Emit log records as single-line JSON objects."""

    def format(self, record):
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "message": record.getMessage(),
        }
        if hasattr(record, "url"):
            entry["url"] = record.url
        if hasattr(record, "status"):
            entry["status"] = record.status
        if record.exc_info and record.exc_info[0]:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False)


def log_outbound(method: str, url: str, status: int) -> None:
    """One log line per outbound HTTP request (the formatter adds the timestamp)."""
    log.info("HTTP %s %s -> %s", method, url[:200], status, extra={"url": url, "status": status})


async def log_response(response) -> None:
    """httpx response event hook."""
    log_outbound(response.request.method, str(response.request.url), response.status_code)


def log_requests_response(response, *args, **kwargs) -> None:
    """requests response hook (used by youtube-transcript-api)."""
    log_outbound(response.request.method, response.url, response.status_code)


def setup_logging(level: str = "INFO") -> None:
    log.setLevel(level.upper())
    log.propagate = False
    if not log.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(JsonFormatter())
        log.addHandler(handler)
