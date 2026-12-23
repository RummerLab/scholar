#!/usr/bin/env python3
"""
Remove DOIs from scholar_data (publication entries) and from the DOI metrics cache.

The DOIs and the removed publications' IDs are added to scholar_data/excluded_dois.txt, so
that later scrapes and revalidation runs leave them out. Delete their lines to undo.

Usage:
  python scripts/remove_dois_from_data_and_cache.py 10.1093/conphys/coab030 10.14288/1.0071389

Run from project root or via: docker exec scholar_web python scripts/remove_dois_from_data_and_cache.py DOI ...
"""

import json
import os
import sys

from common import scholar_data_dir, setup_script  # noqa: E402

setup_script()

from src.atomic_json import write_json_atomic  # noqa: E402
from src.doi_utils import normalize_doi  # noqa: E402
from src.excluded_dois import add_exclusions, drop_excluded  # noqa: E402
from src.path_safety import safe_path_under  # noqa: E402
from src.scholar_citations import (  # noqa: E402
    CACHE_DIR,
    _doi_from_cache_file_or_name,
    _listdir_cache_json_path,
)


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: remove_dois_from_data_and_cache.py DOI [DOI ...]", file=sys.stderr)
        return 1

    to_remove = set()
    for raw in sys.argv[1:]:
        doi = (raw or "").strip()
        if doi:
            to_remove.add(normalize_doi(doi))

    if not to_remove:
        print("No DOIs to remove.", file=sys.stderr)
        return 1

    data_dir = scholar_data_dir()
    changed = []  # (path, data, publications to keep)
    excluded = set(to_remove)
    if os.path.isdir(data_dir):
        for name in os.listdir(data_dir):
            if not name.endswith(".json"):
                continue
            path = safe_path_under(data_dir, name)
            if path is None:
                continue
            try:
                with path.open(encoding="utf-8") as f:
                    data = json.load(f)
            except (json.JSONDecodeError, OSError):
                continue
            pubs = data.get("publications") or []
            kept = drop_excluded(pubs, to_remove)
            if len(kept) < len(pubs):
                changed.append((path, data, kept))
                excluded.update(
                    p["author_pub_id"] for p in pubs if p not in kept and p.get("author_pub_id")
                )
    else:
        print(f"Scholar data dir not found: {data_dir}", file=sys.stderr)

    # Saved first: an interrupted run must not leave a removal that the next scrape undoes.
    add_exclusions(data_dir, excluded)

    removed_from_data = 0
    for path, data, kept in changed:
        dropped = len(data["publications"]) - len(kept)
        data["publications"] = kept
        try:
            write_json_atomic(path, data, indent=2)
            removed_from_data += dropped
            print(f"  {path.name}: removed {dropped} publication(s)")
        except OSError as e:
            print(f"  {path.name}: failed to write: {e}", file=sys.stderr)

    # DOI metrics cache (scholar_*.json, altmetric_*.json, crossref_*.json)
    removed_from_cache = 0
    if os.path.isdir(CACHE_DIR):
        for name in os.listdir(CACHE_DIR):
            if not (
                name.startswith(("scholar_", "altmetric_", "crossref_")) and name.endswith(".json")
            ):
                continue
            p = _listdir_cache_json_path(name)
            if p is None:
                continue
            prefix = name.split("_", 1)[0]
            if _doi_from_cache_file_or_name(p, name, prefix) not in to_remove:
                continue
            try:
                p.unlink()
                removed_from_cache += 1
                print(f"  removed cache: {p.name}")
            except OSError as e:
                print(f"  failed to remove {p}: {e}", file=sys.stderr)

    print(
        f"Done: {removed_from_data} publication(s) removed from data, {removed_from_cache} cache file(s) removed."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
