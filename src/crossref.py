"""
Crossref API client for fetching publication metadata and citation counts.

Uses the Crossref REST API: https://api.crossref.org/documentation

Crossref metadata (authors, title, journal) is immutable per DOI; only citation
counts may change. HTTP responses are cached for 1 month.
"""

import hashlib
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import requests
import requests_cache

from .atomic_json import write_json_atomic
from .doi_utils import normalize_doi, title_key, titles_match
from .logger import print_warn
from .path_safety import safe_path_under
from .time_budget import TimeBudget, crossref_timeout, get_within

logger = logging.getLogger(__name__)


def _is_cacheable(response: requests.Response) -> bool:
    """
    False for a success response whose body can't be used, such as a maintenance page.

    requests-cache also applies this to cache hits and deletes a rejected entry, so
    error statuses (never stored anyway) must pass or a failed forced refresh would
    delete the good response already cached.
    """
    if not response.ok or response.is_redirect:
        return True
    try:
        body = response.json()
    except ValueError:
        return False
    if not isinstance(body, dict) or body.get("status") != "ok":
        return False
    message = body.get("message")
    return isinstance(message, dict) and bool(message)


# Cache Crossref HTTP responses for 1 month
_CACHE_ROOT = os.path.abspath(os.environ.get("CACHE_DIR", "cache"))
_CROSSREF_CACHE_DB = os.path.join(_CACHE_ROOT, "http_cache_crossref")
os.makedirs(_CACHE_ROOT, exist_ok=True)
_crossref_session = requests_cache.CachedSession(
    _CROSSREF_CACHE_DB,
    backend="sqlite",
    expire_after=timedelta(days=30),
    allowable_methods=("GET",),
    allowable_codes=(200, 203, 300, 301),
    filter_fn=_is_cacheable,
)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
CROSSREF_BASE = "https://api.crossref.org"
CROSSREF_WORKS = f"{CROSSREF_BASE}/works"

# Statuses that mean the DOI is not in Crossref; other failures may succeed on retry
_NOT_FOUND_STATUSES = (404, 410)

# Unversioned title cache files stored failed searches as misses (``None``), versions
# up to 2 stored DOIs without checking the title, and version 3 checked it less strictly
_TITLE_CACHE_VERSION_KEY = "_version"
_TITLE_CACHE_VERSION = 4
# A new paper may reach Crossref after it reaches Scholar
_DETAILS_MISS_AGE = timedelta(days=30)

_logged_failures: set[str] = set()
_crossref_title_cache: dict[str, Any] | None = None


def _title_cache_file() -> Path | None:
    """Fixed title→DOI cache path under ``CACHE_DIR``, or ``None`` if unsafe."""
    return safe_path_under(_CACHE_ROOT, "crossref_title", "doi_by_title.json")


def _cache_key(title: str, author: str) -> str:
    key = f"{title.strip().lower()}|{(author or '').strip().lower()}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _load_title_cache() -> dict[str, Any]:
    global _crossref_title_cache
    if _crossref_title_cache is not None:
        return _crossref_title_cache
    cache: Any = {}
    cache_file = _title_cache_file()
    if cache_file is not None and cache_file.is_file():
        try:
            with cache_file.open(encoding="utf-8") as f:
                cache = json.load(f)
        except (ValueError, OSError):
            pass
    if not isinstance(cache, dict):
        cache = {}
    version = cache.get(_TITLE_CACHE_VERSION_KEY)
    if version != _TITLE_CACHE_VERSION:
        # The title check only narrows matches, so misses from versions 2 and 3 still hold
        misses = {key: None for key, doi in cache.items() if doi is None}
        cache = misses if version in (2, 3) else {}
        cache[_TITLE_CACHE_VERSION_KEY] = _TITLE_CACHE_VERSION
    _crossref_title_cache = cache
    return _crossref_title_cache


def _save_title_cache() -> None:
    if _crossref_title_cache is None:
        return
    cache_file = _title_cache_file()
    if cache_file is None:
        return
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(cache_file, _crossref_title_cache, indent=2)
    except OSError:
        pass


class CrossrefUnavailableError(Exception):
    """Crossref could not answer, so whether the DOI exists is unknown."""


@dataclass
class CrossrefResponse:
    """Publication metadata from Crossref API."""

    title: str | None = None
    journal: str | None = None
    authors: list[str] | None = None
    author_families: list[str] | None = None  # Family names only; used for allowlist check
    year: int | None = None
    url: str | None = None
    citation_count: int | None = None


def _coerce_int(value: Any) -> int | None:
    """Coerce value to int if possible."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def crossref_response_from_message(message: dict[str, Any]) -> CrossrefResponse | None:
    """
    Build a CrossrefResponse from a Crossref API 'message' dict.
    Used when reading from the shared file cache so we don't duplicate API parsing.
    """
    if not message or not isinstance(message, dict):
        return None
    try:
        crossref_authors: list[str] | None = None
        crossref_families: list[str] | None = None
        author_list = message.get("author")
        if isinstance(author_list, list):
            authors = []
            families = []
            for author in author_list:
                if isinstance(author, dict):
                    given = author.get("given", "")
                    family = author.get("family", "")
                    if family:
                        families.append(str(family).strip())
                    parts = [str(x).strip() for x in (given, family) if x]
                    name = " ".join(parts).strip()
                    if name:
                        authors.append(name)
            crossref_authors = authors if authors else None
            crossref_families = families if families else None

        year: int | None = None
        for date_key in ("issued", "published", "published-print", "published-online"):
            date_parts = message.get(date_key, {}).get("date-parts", [[]])
            if isinstance(date_parts, list) and date_parts and isinstance(date_parts[0], list):
                parts = date_parts[0]
                if parts:
                    year = _coerce_int(parts[0])
                    break

        title = None
        title_list = message.get("title")
        if isinstance(title_list, list) and title_list:
            title = str(title_list[0]).strip() or None

        journal = None
        container = message.get("container-title")
        if isinstance(container, list) and container:
            journal = str(container[0]).strip() or None

        url_val = message.get("URL")
        citation_count = _coerce_int(message.get("is-referenced-by-count"))

        return CrossrefResponse(
            title=title,
            journal=journal,
            authors=crossref_authors,
            author_families=crossref_families,
            year=year,
            url=str(url_val) if url_val else None,
            citation_count=citation_count,
        )
    except (KeyError, IndexError, TypeError):
        return None


def _work_titles(work: dict[str, Any]) -> list[str]:
    """A work's titles, each also joined to its subtitle, which Crossref stores apart."""
    titles = [str(title) for title in work.get("title") or []]
    subtitles = work.get("subtitle") or []
    return titles + [f"{title}: {subtitle}" for title in titles for subtitle in subtitles]


def work_title_matches(work: dict[str, Any], title: str) -> bool:
    """True if a Crossref work (search item or works ``message``) has this title."""
    return any(titles_match(title, candidate) for candidate in _work_titles(work))


def _has_author(item: dict[str, Any], family_name: str) -> bool:
    return any(
        isinstance(author, dict) and family_name in (author.get("family") or "").lower()
        for author in item.get("author", [])
    )


def _match_doi(items: list[dict[str, Any]], title: str, author_last_name: str) -> str | None:
    """
    DOI of the item with this title and, if a family name is given, that author.

    An exact title wins. Otherwise the shortened or subtitled matches must agree on one
    DOI, as "Title: part one" and "Title: part two" both extend "Title".
    """
    author_lower = author_last_name.strip().lower()
    candidates = [
        item
        for item in items
        if item.get("DOI") and (not author_lower or _has_author(item, author_lower))
    ]
    wanted = title_key(title)
    for item in candidates:
        if wanted and wanted in map(title_key, _work_titles(item)):
            return item["DOI"]
    matches = {item["DOI"] for item in candidates if work_title_matches(item, title)}
    return matches.pop() if len(matches) == 1 else None


def search_doi_by_title(pub_title: str, author_last_name: str) -> str | None:
    """
    Search Crossref by publication title and author; return the best-matching DOI.

    HTTP requests are cached for 1 month. Uses the Crossref REST API
    /works endpoint with query.title and query.author.

    The result of a successful search is cached, including "no match". A failed
    search returns None without being cached, so a later call retries it.
    """
    if not pub_title or not pub_title.strip():
        return None

    cache = _load_title_cache()
    key = _cache_key(pub_title.strip(), author_last_name or "")
    if key in cache:
        return cache[key]

    try:
        items = _search_items(pub_title.strip(), author_last_name or "")
        doi = _match_doi(items, pub_title.strip(), author_last_name or "")
    except (CrossrefUnavailableError, AttributeError, KeyError, TypeError):
        return None

    cache[key] = doi
    _save_title_cache()
    return doi


def _search_items(title: str, author_last_name: str) -> list[dict[str, Any]]:
    """Works found by a title search. Raises ``CrossrefUnavailableError`` if it fails."""
    try:
        params = {
            "query.title": title,
            "rows": 5,
        }
        if author_last_name.strip():
            params["query.author"] = author_last_name.strip()

        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }
        resp = _crossref_session.get(CROSSREF_WORKS, params=params, headers=headers, timeout=30)
        if not resp.ok:
            raise CrossrefUnavailableError(f"HTTP {resp.status_code}")

        items = resp.json()["message"]["items"]
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise ValueError("no item list in response")
        return items
    except (
        CrossrefUnavailableError,
        requests.RequestException,
        ValueError,
        AttributeError,
        KeyError,
        TypeError,
    ) as e:
        if "crossref_title_search" not in _logged_failures:
            print_warn(f"Crossref title search failed for '{title[:50]}...': {e}")
            _logged_failures.add("crossref_title_search")
        raise CrossrefUnavailableError(str(e)) from e


def _details_key(title: str, author_last_name: str, context: str) -> str:
    """Kept apart from DOI searches, whose matching is looser."""
    return _cache_key(title, f"{author_last_name}|details|{context}")


def is_recent_miss(title: str, author_last_name: str, context: str) -> bool:
    """True if ``find_work_by_title`` recently found nothing for these arguments."""
    entry = _load_title_cache().get(_details_key(title, author_last_name, context))
    try:
        return datetime.now() - datetime.fromisoformat(entry["missed"]) < _DETAILS_MISS_AGE
    except (TypeError, KeyError, ValueError):
        return False


def find_work_by_title(
    title: str,
    author_last_name: str,
    context: str,
    choose: Callable[[list[dict[str, Any]]], dict[str, Any] | None],
) -> dict[str, Any] | None:
    """
    Search by title and return the whole work that ``choose`` accepts, or ``None``.

    ``context`` is whatever else ``choose`` depends on, so that a miss is remembered only
    for the same question. Raises ``CrossrefUnavailableError`` if the search fails.
    """
    work = choose(_search_items(title, author_last_name))
    if work is None:
        key = _details_key(title, author_last_name, context)
        _load_title_cache()[key] = {"missed": datetime.now().isoformat()}
        _save_title_cache()
    return work


def fetch_crossref_details(doi: str, force_refresh: bool = False) -> CrossrefResponse | None:
    """
    Fetch publication metadata and citation count from Crossref API.
    Uses HTTP cache (30 days). For code that shares the 1-week file cache with the
    /crossref endpoint, use get_crossref_metadata_cached() in scholar_citations instead.
    force_refresh is for dev only (e.g. ?refresh=1).
    """
    try:
        raw = get_crossref_works_response(doi, force_refresh=force_refresh)
    except CrossrefUnavailableError:
        return None
    if not raw:
        return None
    message = raw.get("message")
    if not message:
        logger.warning("Crossref API returned no message for DOI %s", doi)
        return None
    return crossref_response_from_message(message)


def get_crossref_works_response(
    doi: str, force_refresh: bool = False, budget: TimeBudget | None = None
) -> dict | None:
    """
    Fetch the raw Crossref works API response for a DOI.
    Returns the full JSON body (status, message-type, message), or None if Crossref
    does not have the DOI. Raises CrossrefUnavailableError on any other failure.
    HTTP responses are cached by the session (30 days); force_refresh sends a real request
    and replaces the cached response.
    """
    doi = normalize_doi(doi)
    try:
        encoded_doi = quote(doi, safe="")
        url = f"{CROSSREF_WORKS}/{encoded_doi}"
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }
        # Not requests.get: src.cache_config patches it to serve cached responses.
        resp = get_within(
            budget,
            _crossref_session,
            url,
            headers=headers,
            timeout=crossref_timeout(budget),
            force_refresh=force_refresh,
        )
        if not resp.ok:
            logger.warning(
                "Crossref works API failed for DOI %s: HTTP %s %s",
                doi,
                resp.status_code,
                resp.reason or "",
            )
            if resp.status_code in _NOT_FOUND_STATUSES:
                return None
            raise CrossrefUnavailableError(f"HTTP {resp.status_code}")
        body = resp.json()
        if not isinstance(body, dict):
            raise ValueError("response is not a JSON object")
        return body
    except (requests.RequestException, ValueError) as e:
        if doi not in _logged_failures:
            logger.warning("Failed to fetch Crossref works for DOI %s: %s", doi, e)
            _logged_failures.add(doi)
        raise CrossrefUnavailableError(str(e)) from e
