"""Structured logging configuration for the scholar scraper."""

import json
import logging
import os
import sys
from datetime import datetime


class JsonFormatter(logging.Formatter):
    """Format log records as JSON for machine parsing (e.g. in Docker)."""

    def format(self, record: logging.LogRecord) -> str:
        log = {
            "timestamp": datetime.utcnow().isoformat() + "Z",
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            log["exception"] = self.formatException(record.exc_info)
        return json.dumps(log)


def setup_logging(
    level: str | int | None = None,
    json_format: bool | None = None,
) -> None:
    """Send all logging to stdout, once, as text or JSON. Every entry point calls this.

    ``level`` defaults to ``LOG_LEVEL``, and ``json_format`` to ``LOG_FORMAT=json``.
    """
    if level is None:
        level = os.environ.get("LOG_LEVEL", "INFO")
    if json_format is None:
        json_format = os.environ.get("LOG_FORMAT", "text").lower() == "json"

    root = logging.getLogger()
    root.setLevel(
        level if isinstance(level, int) else getattr(logging, level.upper(), logging.INFO)
    )

    # A title the console cannot encode must not lose the whole message
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(root.level)
    if json_format:
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s - %(levelname)s - %(name)s - %(message)s")
        )
    root.handlers.clear()
    root.addHandler(handler)
