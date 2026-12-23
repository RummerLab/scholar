"""Match a fresh Scholar listing against previously stored records."""

import copy
import re
from collections import Counter
from typing import Any

# Listing values that fill() does not refresh, so they are copied onto stored records.
_LISTING_FIELDS = ("author_pub_id", "num_citations", "cites_id", "citedby_url", "public_access")


def _title_key(pub: dict[str, Any]) -> str:
    title = str((pub.get("bib") or {}).get("title") or "")
    return " ".join(re.sub(r"\W+", " ", title.casefold()).split())


def unique_publications(pubs: Any) -> list[dict[str, Any]]:
    """Drop repeated entries (by ``author_pub_id``, or title for records without one)."""
    seen: set[str] = set()
    unique = []
    for pub in pubs if isinstance(pubs, list) else []:
        if not isinstance(pub, dict):
            continue
        key = pub.get("author_pub_id") or _title_key(pub)
        if key and key in seen:
            continue
        seen.add(key)
        unique.append(pub)
    return unique


def _completeness(pub: dict[str, Any]) -> tuple[bool, bool]:
    return bool(pub.get("doi") or pub.get("doi_link")), bool(pub.get("filled"))


def match_previous(listing: list[dict[str, Any]], previous: Any) -> list[dict[str, Any] | None]:
    """Return the stored record for each listing entry, or ``None``. Never matches by position.

    Records match on ``author_pub_id``. Old records without one match on title, and only
    when that title is unambiguous on both sides and the years do not disagree.
    """
    records = [pub for pub in previous or [] if isinstance(pub, dict)]
    by_id: dict[str, dict[str, Any]] = {}
    for pub in sorted(records, key=_completeness):  # the most complete duplicate wins
        if pub.get("author_pub_id"):
            by_id[pub["author_pub_id"]] = pub

    without_id = [pub for pub in records if not pub.get("author_pub_id")]
    stored_titles = Counter(map(_title_key, without_id))
    listed_titles = Counter(map(_title_key, listing))
    by_title = {
        _title_key(pub): pub
        for pub in without_id
        if stored_titles[_title_key(pub)] == 1 and listed_titles[_title_key(pub)] == 1
    }

    matches = []
    for item in listing:
        match = by_id.get(item.get("author_pub_id"))
        if match is None and (candidate := by_title.get(_title_key(item))) is not None:
            years = {str((p.get("bib") or {}).get("pub_year") or "") for p in (item, candidate)}
            if "" in years or len(years) == 1:
                match = candidate
        matches.append(match)
    return matches


def with_listing_fields(record: dict[str, Any], listed: dict[str, Any]) -> dict[str, Any]:
    """Copy ``record``, refreshed with what the current listing says."""
    result = copy.deepcopy(record)
    result.update({k: listed[k] for k in _LISTING_FIELDS if k in listed})
    return result


def is_suspicious_shrink(old: int, new: int) -> bool:
    """True if a list shrank so much that a bad response is likelier than real removals."""
    return old > 0 and (new == 0 or (old - new >= 3 and new < old * 0.8))
