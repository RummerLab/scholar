"""Publications removed on purpose, so that a later scrape does not add them back.

The list holds DOIs and the Scholar ``author_pub_id`` of each removed publication, one per
line. The ID still matches when a scrape cannot find the DOI again.
"""

from pathlib import Path
from typing import Any

from .atomic_json import write_text_atomic
from .doi_utils import normalize_doi

# Not ``.json``: ``/scholars`` lists those as scholar IDs.
EXCLUDED_FILENAME = "excluded_dois.txt"


def load_exclusions(data_dir: str) -> set[str]:
    """Excluded DOIs (normalised) and publication IDs; empty if nothing was ever removed.

    Raises ``OSError`` if the list exists but cannot be read, rather than ignoring it.
    """
    try:
        text = (Path(data_dir) / EXCLUDED_FILENAME).read_text(encoding="utf-8")
    except FileNotFoundError:
        return set()
    return {normalize_doi(e) if e.startswith("10.") else e for e in text.split()}


def add_exclusions(data_dir: str, entries: set[str]) -> None:
    """Merge ``entries`` into the list under ``data_dir``."""
    merged = load_exclusions(data_dir) | entries
    write_text_atomic(Path(data_dir) / EXCLUDED_FILENAME, "".join(f"{e}\n" for e in sorted(merged)))


def drop_excluded(publications: list[dict[str, Any]], excluded: set[str]) -> list[dict[str, Any]]:
    """Publications whose ID and DOI are both absent from ``excluded``."""
    return [
        pub
        for pub in publications
        if pub.get("author_pub_id") not in excluded
        and normalize_doi(pub.get("doi") or "") not in excluded
    ]
