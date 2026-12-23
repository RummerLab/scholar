"""Progress of an unfinished scrape, kept apart from the JSON the API serves."""

import copy
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .atomic_json import write_json_atomic
from .output import load_author

# Records older than this are fetched again. Ages are per record, so a scrape that
# needs several days still finishes.
MAX_AGE = timedelta(days=7)
SECTIONS = ("publications", "coauthors")

logger = logging.getLogger(__name__)


class Checkpoint:
    """Finished records of the current scrape, saved after each one."""

    def __init__(self, path: Path, started_at: str, published_at: str | None) -> None:
        """Load ``path``, ignoring it if unreadable or already covered by ``published_at``."""
        self.path = path
        data = load_author(path)
        if not self._usable(data, published_at):
            data = {"created_at": started_at, **{section: {} for section in SECTIONS}}
        else:
            logger.info("Resuming unfinished scrape from %s", path)
        self._data: dict[str, Any] = data

    @staticmethod
    def _usable(data: Any, published_at: str | None) -> bool:
        if not isinstance(data, dict) or not isinstance(data.get("created_at"), str):
            return False
        if not all(isinstance(data.get(section), dict) for section in SECTIONS):
            return False
        # Left behind by a run killed after publishing: everything in it is served already.
        return not published_at or data["created_at"] > published_at

    def get(self, section: str, key: str | None) -> dict[str, Any] | None:
        """Return a copy of a recently finished record, or ``None``."""
        entry = self._data[section].get(key)
        if not entry or datetime.now() - datetime.fromisoformat(entry["at"]) > MAX_AGE:
            return None
        return copy.deepcopy(entry["record"])

    def put(self, section: str, key: str | None, record: dict[str, Any]) -> None:
        if not key:
            return
        self._data[section][key] = {"at": datetime.now().isoformat(), "record": record}
        write_json_atomic(self.path, self._data)

    def delete(self) -> None:
        self.path.unlink(missing_ok=True)
