"""Ration the Google web searches that the DOI title lookup falls back on."""

import hashlib
import json
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path

from .atomic_json import write_json_atomic
from .doi_utils import title_key

# Per process, which is one scholar's run
MAX_PER_RUN = 10
MISS_AGE = timedelta(days=30)
MISSES_PATH = Path(os.environ.get("CACHE_DIR", "cache")) / "google_title_misses.json"

logger = logging.getLogger(__name__)
_left = MAX_PER_RUN


def reset() -> None:
    global _left
    _left = MAX_PER_RUN


def stop() -> None:
    """Search no more this run, after Google stopped answering."""
    global _left
    _left = 0


def _key(title: str, author: str) -> str:
    return hashlib.sha256(f"{title_key(title)}|{author.lower()}".encode()).hexdigest()


def _misses() -> dict[str, str]:
    """Unexpired misses."""
    try:
        stored = json.loads(MISSES_PATH.read_text(encoding="utf-8"))
        return {
            key: at
            for key, at in stored.items()
            if datetime.now() - datetime.fromisoformat(at) < MISS_AGE
        }
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def take(title: str, author: str) -> bool:
    """True if this title may be searched now; counts against the run's budget."""
    global _left
    if _left <= 0 or _key(title, author) in _misses():
        return False
    _left -= 1
    if not _left:
        logger.info("Last Google title search of this run")
    return True


def record_miss(title: str, author: str) -> None:
    try:
        MISSES_PATH.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(
            MISSES_PATH, _misses() | {_key(title, author): datetime.now().isoformat()}
        )
    except OSError as e:
        logger.warning("Could not save a Google search miss: %s", e)
